"""服务编排层（无 FastAPI/Gradio 框架依赖，便于直接运行完整行为单元测试）。"""

from __future__ import annotations

import hmac
import ipaddress
import math
import os
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

import requests

from db import TrackerDatabase
from leap_client import LeapClient, LeapSession, now_ms
from poller import BackgroundTrackPoller

PEER_BROWSER_COMPAT_UA = (
    "Mozilla/5.0 (Linux; Android 15) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36 LeapAutoPeer/1.0"
)
PEER_MASTER_IDLE_PUSH_INTERVAL_MS = 30 * 60 * 1000
PEER_STANDBY_PULL_INTERVAL_MS = 15 * 60 * 1000


def validate_peer_url(raw_url: str, allow_private: bool = False) -> str:
    """校验并清洗对端云服务地址，拦截明文 HTTP、回环地址、内网地址及云厂商元数据 SSRF。"""
    cleaned = (raw_url or "").strip().split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if not cleaned:
        raise ValueError("对端服务地址不能为空")
    parts = urlsplit(cleaned)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").strip().lower()
    if not host:
        raise ValueError("对端服务地址格式错误")

    effective_allow_private = allow_private or os.getenv("ALLOW_PRIVATE_PEER_URL") == "1"
    if scheme != "https":
        if not (effective_allow_private and scheme == "http" and host in ("127.0.0.1", "localhost")):
            raise ValueError("对端服务地址必须使用 HTTPS")

    if not effective_allow_private:
        if host in ("localhost", "0.0.0.0") or host.endswith(".local") or host.endswith(".internal"):
            raise ValueError("禁止将内网或本机地址设为云端对端地址")
        try:
            ip_obj = ipaddress.ip_address(host)
            # 同时拦截 100.100.100.200（阿里云元数据）与 169.254.169.254（AWS 元数据）及所有私有/保留段
            if (
                ip_obj.is_private
                or ip_obj.is_loopback
                or ip_obj.is_link_local
                or ip_obj.is_reserved
                or ip_obj.is_multicast
                or ip_obj.is_unspecified
                or str(ip_obj).startswith("100.100.")
            ):
                raise ValueError("禁止将私有或云元数据 IP 设为对端地址")
        except ValueError as exc:
            if "禁止" in str(exc):
                raise
            if "." not in host:
                raise ValueError("对端服务域名格式无效") from exc

    return f"{scheme}://{parts.netloc}{parts.path}".rstrip("/")


def is_modelscope_public_show_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return host.endswith(".ms.show") or host.endswith(".ms.fun")


def is_modelscope_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return (
        host.endswith(".ms.show")
        or host.endswith(".ms.fun")
        or host.endswith(".modelscope.net")
        or host.endswith(".modelscope.cn")
        or host.endswith(".modelscope.ai")
    )


def build_peer_headers(peer_url: str, peer_api_secret: str, peer_gateway_token: str = "") -> Dict[str, str]:
    """按目标平台网关特性构造跨服请求头（魔搭 .ms.show 自动剥离 Authorization 并携带兼容 UA）。"""
    headers: Dict[str, str] = {"X-Tracker-Secret": peer_api_secret.strip()}
    token = (peer_gateway_token or "").strip()
    if token and not is_modelscope_public_show_host(peer_url):
        headers["Authorization"] = f"Bearer {token}"
    if is_modelscope_host(peer_url):
        headers["User-Agent"] = PEER_BROWSER_COMPAT_UA
    return headers


def verify_api_secret(provided: str, expected: str) -> bool:
    if not expected or len(expected.strip()) < 8:
        return False
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


def extract_client_ip(xff_header: Optional[str], fallback_host: Optional[str] = "unknown") -> str:
    """提取反向代理（如 HF Space 网关）追加在 X-Forwarded-For 最右侧的真实来源 IP，防止客户端伪造首部绕过限流。"""
    if xff_header:
        parts = [p.strip() for p in xff_header.split(",") if p.strip()]
        if parts:
            return parts[-1][:64]
    clean_host = (fallback_host or "").strip()
    return (clean_host or "unknown")[:64]


class AuthRateLimiter:
    """轻量内存滑动窗口鉴权防爆破限流器（连续失败达阈值触发临时锁定，正确密钥零延迟放行）。"""

    MAX_TRACKED_KEYS = 512

    def __init__(
        self,
        max_failures: int = 5,
        window_sec: float = 60.0,
        lockout_sec: float = 60.0,
    ):
        self.max_failures = max(2, int(max_failures))
        self.window_sec = max(5.0, float(window_sec))
        self.lockout_sec = max(5.0, float(lockout_sec))
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}

    def _prune(self, now_sec: float) -> None:
        if len(self._failures) + len(self._locked_until) < self.MAX_TRACKED_KEYS:
            return
        cutoff = now_sec - self.window_sec
        for k in list(self._locked_until.keys()):
            if self._locked_until[k] <= now_sec:
                self._locked_until.pop(k, None)
        for k in list(self._failures.keys()):
            recent = [t for t in self._failures[k] if t > cutoff]
            if recent:
                self._failures[k] = recent
            else:
                self._failures.pop(k, None)
        # 按 FIFO 仅淘汰最老单键，严禁整表 clear() 被海量随机键冲掉活跃失败计数
        while len(self._failures) >= self.MAX_TRACKED_KEYS:
            oldest_key = next(iter(self._failures))
            self._failures.pop(oldest_key, None)
        while len(self._locked_until) >= self.MAX_TRACKED_KEYS:
            oldest_locked = next(iter(self._locked_until))
            self._locked_until.pop(oldest_locked, None)

    def is_locked(self, client_key: str, now_sec: Optional[float] = None) -> Tuple[bool, int]:
        key = (client_key or "unknown").strip() or "unknown"
        cur = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            if until > cur:
                return True, max(1, int(math.ceil(until - cur)))
            if until > 0.0:
                self._locked_until.pop(key, None)
            return False, 0

    def record_failure(self, client_key: str, now_sec: Optional[float] = None) -> Tuple[bool, int]:
        key = (client_key or "unknown").strip() or "unknown"
        cur = time.monotonic() if now_sec is None else float(now_sec)
        with self._lock:
            self._prune(cur)
            until = self._locked_until.get(key, 0.0)
            if until > cur:
                return True, max(1, int(math.ceil(until - cur)))
            cutoff = cur - self.window_sec
            recent = [t for t in self._failures.get(key, []) if t > cutoff]
            recent.append(cur)
            if len(recent) >= self.max_failures:
                lock_until = cur + self.lockout_sec
                self._locked_until[key] = lock_until
                self._failures.pop(key, None)
                return True, max(1, int(math.ceil(self.lockout_sec)))
            self._failures[key] = recent
            return False, 0

    def record_success(self, client_key: str) -> None:
        key = (client_key or "unknown").strip() or "unknown"
        with self._lock:
            self._failures.pop(key, None)


class TrackerService:
    """聚合数据库与采集器的核心服务容器，同时被 FastAPI 与 Gradio 复用。"""

    def __init__(
        self,
        db: TrackerDatabase,
        poller: BackgroundTrackPoller,
        api_secret: str,
        client_factory: Optional[Callable[[LeapSession], LeapClient]] = None,
        rate_limiter: Optional[AuthRateLimiter] = None,
        peer_http_session: Optional[requests.Session] = None,
    ):
        self.db = db
        self.poller = poller
        self.api_secret = api_secret.strip()
        self._client_factory = client_factory
        self.rate_limiter = rate_limiter or AuthRateLimiter()
        self._peer_http = peer_http_session or requests.Session()
        self._peer_lock = threading.Lock()
        self._peer_bg_in_flight = False
        self._peer_cfg_loaded = False
        self._peer_cfg: Optional[Dict[str, Any]] = None
        self._peer_last_bg_ms = 0
        self._peer_status: Dict[str, Any] = {
            "last_sync_ms": 0,
            "last_sync_ok": False,
            "pulled_trips": 0,
            "pushed_trips": 0,
            "last_error": "",
        }
        self.poller.set_peer_sync_hook(self.on_background_peer_tick)

    def _build_client(self, session: LeapSession) -> LeapClient:
        if self._client_factory is not None:
            return self._client_factory(session)
        return LeapClient(session=session, on_session_updated=self.db.save_session)

    def check_secret(self, provided: Optional[str]) -> bool:
        return verify_api_secret(provided or "", self.api_secret)

    def get_status(self) -> Dict[str, Any]:
        session = self.db.load_session()
        vin = session.selected_vin if session else None
        return {
            "session": session.masked_summary() if session else LeapSession().masked_summary(),
            "poller": self.poller.status_snapshot(),
            "storage": self.db.get_stats(vin=vin),
            "peer": self.get_peer_status(),
        }

    def import_session(self, raw_auth: str, phone: str = "", vin: str = "") -> Dict[str, Any]:
        with self.poller.operation_lock:
            existing = self.db.load_session() or LeapSession()
            client = self._build_client(existing)
            updated = client.import_raw_auth(raw_text=raw_auth, phone=phone, target_vin=vin)
            self.db.save_session(updated)
            self.poller.consecutive_errors = 0
            self.poller.wake()
            return {"ok": True, "session": updated.masked_summary()}

    def clear_session(self) -> Dict[str, Any]:
        with self.poller.operation_lock:
            self.db.clear_session()
            return {"ok": True, "message": "已清空云端零跑会话凭据"}

    def list_trips(
        self,
        vin: Optional[str] = None,
        limit: int = 50,
        before_start_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        effective_vin = (vin or "").strip()
        if not effective_vin:
            session = self.db.load_session()
            effective_vin = session.selected_vin if session else ""
        trips = self.db.list_trips(vin=effective_vin or None, limit=limit, before_start_ms=before_start_ms)
        return {"trips": trips, "count": len(trips)}

    def delete_trip(self, trip_id: int) -> Dict[str, Any]:
        deleted = self.db.delete_trip(trip_id)
        if deleted and self.is_peer_enabled():
            self.trigger_async_peer_sync(direction="push", full=False)
        return {"ok": True, "deleted": deleted, "trip_id": trip_id}

    def query_tracks(
        self,
        trip_id: Optional[int] = None,
        vin: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        pad_ms: int = 60_000,
        after_ts_ms: Optional[int] = None,
    ) -> Dict[str, Any]:
        effective_vin = (vin or "").strip()
        if trip_id is None and not effective_vin:
            session = self.db.load_session()
            effective_vin = session.selected_vin if session else ""
        points = self.db.query_tracks(
            trip_id=trip_id,
            vin=effective_vin or None,
            start_ms=start_ms,
            end_ms=end_ms,
            pad_ms=pad_ms,
            after_ts_ms=after_ts_ms,
        )
        return {
            "points": points,
            "count": len(points),
            "coord_system": points[0]["coord_system"] if points else "GCJ02",
        }

    def _resolve_vin(self, vin: Optional[str]) -> str:
        effective_vin = (vin or "").strip()
        if not effective_vin:
            session = self.db.load_session()
            effective_vin = session.selected_vin if session else ""
        return effective_vin

    def get_charge_ledger(self, vin: Optional[str] = None, limit: int = 2000) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            return {"vin": "", "anchor": None, "cycles": [], "pricing": None}
        return self.db.get_charge_ledger(vin=effective_vin, max_cycles=limit)

    def sync_charge_ledger(
        self,
        vin: Optional[str] = None,
        anchor: Optional[Dict[str, Any]] = None,
        cycles: Optional[List[Dict[str, Any]]] = None,
        pricing: Optional[Dict[str, Any]] = None,
        limit: int = 2000,
    ) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            raise ValueError("缺少车辆 VIN，且服务端尚未绑定默认车辆")
        return self.db.sync_charge_ledger(
            vin=effective_vin,
            anchor=anchor,
            cycles=cycles,
            pricing=pricing,
            max_cycles=limit,
        )

    def update_trip_locations(self, vin: Optional[str] = None, items: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        updated = self.db.update_trip_locations(vin=effective_vin, items=items or [])
        return {"ok": True, "updated": updated}

    def get_vehicle_profile(self, vin: Optional[str] = None) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            return {"vin": "", "profile": None}
        return {"vin": effective_vin, "profile": self.db.get_vehicle_profile(vin=effective_vin)}

    def sync_vehicle_profile(
        self,
        vin: Optional[str] = None,
        profile: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            raise ValueError("缺少车辆 VIN，且服务端尚未绑定默认车辆")
        return self.db.sync_vehicle_profile(vin=effective_vin, profile=profile)

    def list_parked_drains(self, vin: Optional[str] = None, limit: int = 100) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            return {"vin": "", "items": [], "count": 0}
        items = self.db.list_parked_drains(vin=effective_vin, limit=limit)
        return {"vin": effective_vin, "items": items, "count": len(items)}

    def list_health_snapshots(self, vin: Optional[str] = None, limit: int = 90) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        if not effective_vin:
            return {"vin": "", "items": [], "count": 0}
        items = self.db.list_health_snapshots(vin=effective_vin, limit=limit)
        return {"vin": effective_vin, "items": items, "count": len(items)}

    # ------------------------------------------------------------ 双服务异地热备配置与点对点同步（单服务模式 0 开销）

    def _load_peer_config(self) -> Optional[Dict[str, Any]]:
        if self._peer_cfg_loaded:
            return self._peer_cfg
        cipher_text = self.db.get_meta("peer_config_cipher", "")
        if not cipher_text:
            self._peer_cfg = None
            self._peer_cfg_loaded = True
            return None
        try:
            decoded = self.db.cipher.decrypt_json(cipher_text)
            self._peer_cfg = decoded if isinstance(decoded, dict) else None
        except Exception:
            self._peer_cfg = None
        self._peer_cfg_loaded = True
        return self._peer_cfg

    def is_peer_enabled(self) -> bool:
        cfg = self._load_peer_config()
        return bool(cfg and cfg.get("enabled") and cfg.get("peer_url") and len(str(cfg.get("peer_api_secret") or "")) >= 8)

    def get_peer_status(self) -> Dict[str, Any]:
        cfg = self._load_peer_config()
        enabled = self.is_peer_enabled()
        peer_host = ""
        if cfg and cfg.get("peer_url"):
            parts = urlsplit(str(cfg["peer_url"]))
            peer_host = f"{parts.scheme}://{parts.netloc}" if parts.scheme and parts.netloc else ""
        return {
            "enabled": enabled,
            "peer_host": peer_host,
            **self._peer_status,
        }

    def configure_peer(
        self,
        enabled: bool,
        peer_url: str = "",
        peer_api_secret: str = "",
        peer_gateway_token: str = "",
        allow_private: bool = False,
    ) -> Dict[str, Any]:
        """启用或关闭双服务热备配对（仅当用户同时拥有 2 套服务时启用；单服务关闭后 0 开销）。"""
        if not enabled:
            self.db.set_meta("peer_config_cipher", "")
            self._peer_cfg = None
            self._peer_cfg_loaded = True
            return {"ok": True, "enabled": False, "peer_host": ""}

        clean_url = validate_peer_url(peer_url, allow_private=allow_private)
        clean_secret = (peer_api_secret or "").strip()
        if len(clean_secret) < 8:
            raise ValueError("对端 API_SECRET 长度至少需要 8 位")
        clean_token = (peer_gateway_token or "").strip()

        prev = self._load_peer_config()
        url_changed = not prev or str(prev.get("peer_url") or "") != clean_url
        payload = {
            "enabled": True,
            "peer_url": clean_url,
            "peer_api_secret": clean_secret,
            "peer_gateway_token": clean_token,
            "updated_at_ms": now_ms(),
        }
        self.db.set_meta("peer_config_cipher", self.db.cipher.encrypt_json(payload))
        if url_changed:
            self.db.set_meta("peer_last_pull_ms", "0")
            self.db.set_meta("peer_last_push_ms", "0")
        self._peer_cfg = payload
        self._peer_cfg_loaded = True
        return {"ok": True, **self.get_peer_status()}

    def export_peer_bundle(
        self,
        vin: Optional[str] = None,
        since_updated_ms: int = 0,
        before_start_ms: Optional[int] = None,
        limit_trips: int = 50,
        include_aux: bool = True,
    ) -> Dict[str, Any]:
        return self.db.export_peer_bundle(
            vin=vin,
            since_updated_ms=since_updated_ms,
            before_start_ms=before_start_ms,
            limit_trips=limit_trips,
            include_aux=include_aux,
        )

    def import_peer_bundle(self, bundle: Dict[str, Any]) -> Dict[str, Any]:
        stats = self.db.import_peer_bundle(bundle)
        return {"ok": True, **stats}

    def sync_with_peer(
        self,
        direction: str = "both",
        full: bool = False,
        vin: Optional[str] = None,
        max_pages: int = 20,
    ) -> Dict[str, Any]:
        """执行云端对云端增量或全量数据对齐（direction: pull / push / both）。"""
        if not self.is_peer_enabled():
            return {"ok": False, "skipped": True, "reason": "single_service_mode"}

        if not self._peer_lock.acquire(blocking=False):
            return {"ok": False, "skipped": True, "reason": "sync_in_progress"}

        try:
            cfg = self._load_peer_config()
            assert cfg is not None
            peer_url = str(cfg["peer_url"])
            headers = build_peer_headers(
                peer_url=peer_url,
                peer_api_secret=str(cfg["peer_api_secret"]),
                peer_gateway_token=str(cfg.get("peer_gateway_token") or ""),
            )
            mode = (direction or "both").strip().lower()
            if mode not in ("pull", "push", "both"):
                raise ValueError("direction 仅支持 pull / push / both")

            sync_started_ms = now_ms()
            safe_pages = max(1, min(int(max_pages), 40))
            clean_vin = (vin or "").strip()
            pulled_trips = 0
            pulled_points = 0
            pushed_trips = 0
            pushed_points = 0

            if mode in ("pull", "both"):
                since_pull = 0 if full else max(0, int(self.db.get_meta("peer_last_pull_ms", "0") or "0"))
                cursor: Optional[int] = None
                pulled_any_change = False
                for page_idx in range(safe_pages):
                    params: Dict[str, Any] = {
                        "since_updated_ms": since_pull,
                        "limit_trips": 50,
                        "include_aux": 1 if page_idx == 0 else 0,
                    }
                    if clean_vin:
                        params["vin"] = clean_vin
                    if cursor is not None and cursor > 0:
                        params["before_start_ms"] = cursor
                    resp = self._peer_http.get(
                        f"{peer_url}/api/peer/export",
                        headers=headers,
                        params=params,
                        timeout=25,
                    )
                    if resp.status_code >= 400:
                        raise RuntimeError(f"从对端拉取失败 (HTTP {resp.status_code})")
                    bundle = resp.json()
                    has_incoming_payload = bool(
                        bundle.get("trips")
                        or bundle.get("deleted_trips")
                        or bundle.get("leap_session")
                        or bundle.get("charge_ledgers")
                        or bundle.get("vehicle_profiles")
                        or bundle.get("parked_drains")
                        or bundle.get("health_snapshots")
                    )
                    if has_incoming_payload:
                        imp = self.db.import_peer_bundle(bundle)
                        pulled_trips += int(imp.get("trips_inserted", 0)) + int(imp.get("trips_updated", 0))
                        pulled_points += int(imp.get("points_inserted", 0))
                        if (
                            int(imp.get("trips_inserted", 0)) > 0
                            or int(imp.get("trips_updated", 0)) > 0
                            or int(imp.get("trips_deleted", 0)) > 0
                            or int(imp.get("aux_vins_merged", 0)) > 0
                            or int(imp.get("session_updated", 0)) > 0
                        ):
                            pulled_any_change = True
                    next_cur = bundle.get("next_before_start_ms")
                    if not bundle.get("has_more_trips") or not next_cur or (cursor is not None and int(next_cur) >= cursor):
                        break
                    cursor = int(next_cur)
                # 仅在确实有数据变更或全量同步时才写库推进水位，确保无变化时 0 数据库写入、不唤醒 Neon
                if full or pulled_any_change or since_pull == 0:
                    self.db.set_meta("peer_last_pull_ms", str(max(0, sync_started_ms - 60_000)))

            if mode in ("push", "both"):
                since_push = 0 if full else max(0, int(self.db.get_meta("peer_last_push_ms", "0") or "0"))
                cursor = None
                sent_any_push = False
                for page_idx in range(safe_pages):
                    bundle = self.db.export_peer_bundle(
                        vin=clean_vin or None,
                        since_updated_ms=since_push,
                        before_start_ms=cursor,
                        limit_trips=50,
                        include_aux=(page_idx == 0),
                    )
                    has_any_payload = bool(
                        bundle.get("trips")
                        or bundle.get("deleted_trips")
                        or bundle.get("leap_session")
                        or bundle.get("charge_ledgers")
                        or bundle.get("vehicle_profiles")
                        or bundle.get("parked_drains")
                        or bundle.get("health_snapshots")
                    )
                    if page_idx == 0 and not has_any_payload:
                        break
                    if page_idx > 0 and not bundle.get("trips"):
                        break
                    resp = self._peer_http.post(
                        f"{peer_url}/api/peer/import",
                        headers=headers,
                        json=bundle,
                        timeout=25,
                    )
                    if resp.status_code >= 400:
                        raise RuntimeError(f"向对端推送失败 (HTTP {resp.status_code})")
                    sent_any_push = True
                    res_json = resp.json()
                    pushed_trips += int(res_json.get("trips_inserted", 0)) + int(res_json.get("trips_updated", 0))
                    pushed_points += int(res_json.get("points_inserted", 0))
                    next_cur = bundle.get("next_before_start_ms")
                    if not bundle.get("has_more_trips") or not next_cur or (cursor is not None and int(next_cur) >= cursor):
                        break
                    cursor = int(next_cur)
                if full or sent_any_push or since_push == 0:
                    self.db.set_meta("peer_last_push_ms", str(max(0, sync_started_ms - 60_000)))

            done_ms = now_ms()
            self._peer_last_bg_ms = done_ms
            self._peer_status = {
                "last_sync_ms": done_ms,
                "last_sync_ok": True,
                "pulled_trips": pulled_trips,
                "pushed_trips": pushed_trips,
                "last_error": "",
            }
            return {
                "ok": True,
                "direction": mode,
                "full": full,
                "pulled_trips": pulled_trips,
                "pulled_points": pulled_points,
                "pushed_trips": pushed_trips,
                "pushed_points": pushed_points,
                "synced_at_ms": done_ms,
            }
        except Exception as exc:
            err_msg = f"{type(exc).__name__}: {str(exc)[:120]}"
            self._peer_status = {
                **self._peer_status,
                "last_sync_ms": now_ms(),
                "last_sync_ok": False,
                "last_error": err_msg,
            }
            return {"ok": False, "error": err_msg}
        finally:
            self._peer_lock.release()

    def trigger_async_peer_sync(self, direction: str = "push", full: bool = False) -> None:
        """单飞守护线程异步执行跨服热备，0 毫秒返回，绝不阻塞主采集线程或 HTTP 请求。"""
        if not self.is_peer_enabled() or self._peer_bg_in_flight:
            return
        self._peer_bg_in_flight = True

        def _worker() -> None:
            try:
                self.sync_with_peer(direction=direction, full=full)
            except Exception:
                pass
            finally:
                self._peer_bg_in_flight = False

        threading.Thread(target=_worker, name="leap-peer-sync", daemon=True).start()

    def on_background_peer_tick(self, mode: str, reason: str) -> None:
        """后台轮询线程低频回调：单服务模式直接 0 开销返回；双服务模式投递异步线程按主推送 / 备拉取节流执行。"""
        if not self.is_peer_enabled():
            return
        cur_ms = now_ms()
        if mode == "master_push":
            if reason == "trip_completed":
                self.trigger_async_peer_sync(direction="push", full=False)
            elif cur_ms - self._peer_last_bg_ms >= PEER_MASTER_IDLE_PUSH_INTERVAL_MS:
                self._peer_last_bg_ms = cur_ms
                self.trigger_async_peer_sync(direction="push", full=False)
        elif mode == "standby_pull":
            if cur_ms - self._peer_last_bg_ms >= PEER_STANDBY_PULL_INTERVAL_MS:
                self._peer_last_bg_ms = cur_ms
                self.trigger_async_peer_sync(direction="pull", full=False)
