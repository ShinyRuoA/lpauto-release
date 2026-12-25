"""服务编排层（无 FastAPI 框架强耦合依赖，便于直接运行完整行为单元测试）。"""

from __future__ import annotations

import hashlib
import hmac
import ipaddress
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from db import TrackerDatabase
from leap_client import LeapClient, LeapSession
from ota_updater import OtaUpdateManager
from poller import BackgroundTrackPoller, PollerConfigValidationError

TRACKER_SERVICE_VERSION = "6.4.11"
TRACKER_SERVICE_VERSION_CODE = 6_004_011
WEB_AUTH_COOKIE_NAME = "lp_tracker_session"
WEB_AUTH_COOKIE_MAX_AGE_SEC = 30 * 24 * 3600

_WEAK_SECRET_BLACKLIST = {
    "12345678",
    "123456789",
    "1234567890",
    "87654321",
    "0987654321",
    "abcdefgh",
    "password",
    "password123",
    "admin123",
    "admin888",
    "changeme",
    "changeme123",
    "api_secret",
    "leapauto",
    "please_change_to_a_strong_secret_16chars",
}


def validate_api_secret_strength(secret: str) -> Optional[str]:
    """校验 API_SECRET 复杂度：拒绝过短、全重复字符或常见默认弱口令（返回 None 表示通过，否则返回拒绝原因）。"""
    cleaned = (secret or "").strip()
    if len(cleaned) < 8:
        return "环境变量 API_SECRET 未设置或长度不足 8 位"
    lower = cleaned.lower()
    if lower in _WEAK_SECRET_BLACKLIST:
        return "环境变量 API_SECRET 过于简单（命中常见弱口令黑名单），请更换为 12~16 位以上字母+数字强密码"
    if len(set(lower)) <= 2:
        return "环境变量 API_SECRET 字符过于单一（如全重复数字/字母），请更换为复杂强密码"
    return None


def verify_api_secret(provided: str, expected: str) -> bool:
    if not expected or len(expected.strip()) < 8:
        return False
    if not provided:
        return False
    return hmac.compare_digest(provided.strip(), expected.strip())


def derive_web_session_token(api_secret: str) -> str:
    """从 API_SECRET 单向派生 Web 会话签名令牌（Cookie 不落明文密钥，修改 API_SECRET 自动全局失效）。"""
    cleaned = (api_secret or "").strip()
    if len(cleaned) < 8:
        return ""
    return hmac.new(
        cleaned.encode("utf-8"),
        b"leapauto-web-cookie-session-v1",
        hashlib.sha256,
    ).hexdigest()


_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("::1/128"),
    ipaddress.ip_network("fc00::/7"),
    ipaddress.ip_network("fe80::/10"),
)


def _is_trusted_proxy_peer(peer_host: Optional[str]) -> bool:
    """仅当直连 TCP 对端严格属于本机回环、RFC1918 容器网桥/内网反代或 CGNAT 网关网段时，才信任其追加的 X-Forwarded-For 头。"""
    raw = (peer_host or "").strip()
    if not raw or raw.lower() in ("unknown", "testclient", "localhost"):
        return True
    try:
        ip_obj = ipaddress.ip_address(raw.split("%")[0])
        return any(ip_obj in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def _is_public_ip_literal(raw: Optional[str]) -> bool:
    txt = (raw or "").strip()
    if not txt:
        return False
    try:
        ip_obj = ipaddress.ip_address(txt.split("%")[0])
        return not any(ip_obj in net for net in _TRUSTED_PROXY_NETS)
    except ValueError:
        return False


def extract_client_ip(
    xff_header: Optional[str],
    fallback_host: Optional[str] = "unknown",
    x_real_ip: Optional[str] = None,
) -> str:
    """提取真实来源 IP：
    1. 公网裸露端口直连（对端非受信任反代网段）：忽略任何伪造的 X-Forwarded-For / X-Real-IP，强制取真实 TCP 对端 IP；
    2. 受信任反代后：从右向左遍历 X-Forwarded-For 自动跳过多级内网反代跳点，提取最右侧首个公网客户端 IP（无公网 IP 时回退 X-Real-IP 或内网局域网客户端 IP）。
    """
    clean_host = (fallback_host or "").strip()
    if not _is_trusted_proxy_peer(clean_host):
        return (clean_host or "unknown")[:64]

    if xff_header:
        parts = [p.strip() for p in xff_header.split(",") if p.strip()]
        for candidate in reversed(parts):
            if _is_public_ip_literal(candidate):
                return candidate[:64]
        if x_real_ip and _is_public_ip_literal(x_real_ip):
            return x_real_ip.strip()[:64]
        if parts:
            return parts[-1][:64]

    if x_real_ip and x_real_ip.strip():
        return x_real_ip.strip()[:64]
    return (clean_host or "unknown")[:64]


class AuthRateLimiter:
    """内存滑动窗口 + 阶梯指数退避防爆破限流器（初犯锁 5 分钟 -> 再犯锁 30 分钟 -> 累犯锁 6 小时；未透传真实 IP 的本地隧道共享地址封顶 60s 防误锁车主）。"""

    MAX_TRACKED_KEYS = 512
    SHARED_PROXY_PEER_MAX_LOCKOUT_SEC = 60.0

    def __init__(
        self,
        max_failures: int = 5,
        window_sec: float = 60.0,
        lockout_sec: float = 300.0,
        max_lockout_sec: float = 21600.0,
    ):
        self.max_failures = max(2, int(max_failures))
        self.window_sec = max(5.0, float(window_sec))
        self.lockout_sec = max(5.0, float(lockout_sec))
        self.max_lockout_sec = max(self.lockout_sec, float(max_lockout_sec))
        self._lock = threading.Lock()
        self._failures: Dict[str, List[float]] = {}
        self._locked_until: Dict[str, float] = {}
        self._strikes: Dict[str, int] = {}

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
        while len(self._failures) >= self.MAX_TRACKED_KEYS:
            oldest_key = next(iter(self._failures))
            self._failures.pop(oldest_key, None)
        while len(self._locked_until) >= self.MAX_TRACKED_KEYS:
            oldest_locked = next(iter(self._locked_until))
            self._locked_until.pop(oldest_locked, None)
            self._strikes.pop(oldest_locked, None)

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
                strike = self._strikes.get(key, 0) + 1
                self._strikes[key] = strike
                multiplier = 1.0 if strike == 1 else (6.0 if strike == 2 else 72.0)
                penalty_sec = min(self.max_lockout_sec, self.lockout_sec * multiplier)
                if _is_trusted_proxy_peer(key):
                    penalty_sec = min(penalty_sec, self.SHARED_PROXY_PEER_MAX_LOCKOUT_SEC)
                lock_until = cur + penalty_sec
                self._locked_until[key] = lock_until
                self._failures.pop(key, None)
                return True, max(1, int(math.ceil(penalty_sec)))
            self._failures[key] = recent
            return False, 0

    def record_success(self, client_key: str) -> None:
        key = (client_key or "unknown").strip() or "unknown"
        with self._lock:
            self._failures.pop(key, None)
            self._strikes.pop(key, None)


class TrackerService:
    """聚合数据库与采集器的单服务编排容器。"""

    def __init__(
        self,
        db: TrackerDatabase,
        poller: BackgroundTrackPoller,
        api_secret: str,
        client_factory: Optional[Callable[[LeapSession], LeapClient]] = None,
        rate_limiter: Optional[AuthRateLimiter] = None,
        ota_manager: Optional[OtaUpdateManager] = None,
    ):
        self.db = db
        self.poller = poller
        self.api_secret = api_secret.strip()
        self._client_factory = client_factory
        self.rate_limiter = rate_limiter or AuthRateLimiter()
        self.ota_manager = ota_manager
        self._inherit_checked_keys: set[Tuple[int, str]] = set()

    def _build_client(self, session: LeapSession) -> LeapClient:
        if self._client_factory is not None:
            return self._client_factory(session)
        return LeapClient(session=session, on_session_updated=self.db.save_session)

    def check_secret(self, provided: Optional[str]) -> bool:
        return verify_api_secret(provided or "", self.api_secret)

    def issue_web_session_token(self) -> str:
        return derive_web_session_token(self.api_secret)

    def check_web_session_token(self, token: Optional[str]) -> bool:
        expected = self.issue_web_session_token()
        if not expected or not token:
            return False
        return hmac.compare_digest(token.strip(), expected)

    def get_ota_status(self) -> Dict[str, Any]:
        if self.ota_manager is not None:
            return self.ota_manager.status_snapshot()
        return {
            "enabled": False,
            "supervised": False,
            "active_source": "builtin",
            "current_version": TRACKER_SERVICE_VERSION,
            "current_version_code": TRACKER_SERVICE_VERSION_CODE,
            "builtin_version": TRACKER_SERVICE_VERSION,
            "builtin_version_code": TRACKER_SERVICE_VERSION_CODE,
            "github_repo": "stephenwang1011/lpauto-release",
            "github_branch": "main",
            "check_interval_sec": 1800,
            "state": "disabled",
            "message": "当前运行环境未挂载后台热更新器",
            "last_check_ms": 0,
            "last_error": "",
            "remote_version": TRACKER_SERVICE_VERSION,
            "remote_version_code": TRACKER_SERVICE_VERSION_CODE,
            "remote_summary": "",
            "pending_restart_version": "",
            "last_updated_version": "",
            "last_updated_ts_ms": 0,
            "last_rollback_reason": "",
            "last_rollback_ts_ms": 0,
        }

    def trigger_ota_check(self, force_restart: bool = False) -> Dict[str, Any]:
        if self.ota_manager is None:
            return {**self.get_ota_status(), "ok": False, "action": "disabled", "error": "当前实例未启用热更新器"}
        return self.ota_manager.check_and_apply(manual=True, force_restart=force_restart)

    def update_ota_config(self, enabled: bool) -> Dict[str, Any]:
        if self.ota_manager is None:
            return {**self.get_ota_status(), "ok": False, "error": "当前实例未启用热更新器"}
        return {"ok": True, **self.ota_manager.set_auto_update_enabled(enabled)}

    def get_poller_config(self) -> Dict[str, Any]:
        return {"ok": True, "config": self.poller.get_config_snapshot()}

    def update_poller_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        if isinstance(payload, dict) and payload.get("reset_default") is True:
            cfg = self.poller.reset_dynamic_config()
            return {"ok": True, "reset": True, "config": cfg}
        cfg = self.poller.update_dynamic_config(payload)
        return {"ok": True, "reset": False, "config": cfg}

    def get_status(self) -> Dict[str, Any]:
        session = self.db.load_session()
        vin = session.selected_vin if session else None
        return {
            "server_version": TRACKER_SERVICE_VERSION,
            "server_version_code": TRACKER_SERVICE_VERSION_CODE,
            "session": session.masked_summary() if session else LeapSession().masked_summary(),
            "poller": self.poller.status_snapshot(),
            "live_vehicle": self.poller.live_vehicle_snapshot(vin),
            "storage": self.db.get_stats(vin=vin),
            "ota": self.get_ota_status(),
        }

    def import_session(self, raw_auth: str, phone: str = "", vin: str = "") -> Dict[str, Any]:
        with self.poller.operation_lock:
            existing = self.db.load_session() or LeapSession()
            client = self._build_client(existing)
            updated = client.import_raw_auth(raw_text=raw_auth, phone=phone, target_vin=vin)
            self.db.save_session(updated)
            self.poller.consecutive_errors = 0
            self.poller.consecutive_waf_blocks = 0
            self.poller.last_error = ""
            self.poller.wake()
            return {"ok": True, "session": updated.masked_summary()}

    def clear_session(self) -> Dict[str, Any]:
        with self.poller.operation_lock:
            self.db.clear_session()
            self.poller.clear_live_cache()
            self._inherit_checked_keys.clear()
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
        if before_start_ms is None and trips:
            needs_inherit = False
            pending_keys: List[Tuple[int, str]] = []
            for row in trips:
                tid = int(row.get("id") or 0)
                st = str(row.get("status") or "")
                miss_s = (not str(row.get("start_location") or "").strip()) and row.get("start_lat") is not None and row.get("start_lon") is not None
                miss_e = (st == "completed") and (not str(row.get("end_location") or "").strip()) and row.get("end_lat") is not None and row.get("end_lon") is not None
                if tid > 0 and (miss_s or miss_e):
                    key = (tid, f"{st}:{int(miss_s)}:{int(miss_e)}")
                    if key not in self._inherit_checked_keys:
                        needs_inherit = True
                        pending_keys.append(key)
            if needs_inherit:
                if len(self._inherit_checked_keys) > 512:
                    self._inherit_checked_keys.clear()
                self._inherit_checked_keys.update(pending_keys)
                try:
                    if self.db.auto_inherit_known_trip_locations(vin=effective_vin or None) > 0:
                        trips = self.db.list_trips(vin=effective_vin or None, limit=limit, before_start_ms=before_start_ms)
                except Exception:
                    pass
        return {
            "trips": trips,
            "count": len(trips),
            "live_vehicle": self.poller.live_vehicle_snapshot(effective_vin or None),
        }

    def get_sync_bootstrap(
        self,
        vin: Optional[str] = None,
        limit: int = 100,
    ) -> Dict[str, Any]:
        effective_vin = (vin or "").strip()
        if not effective_vin:
            session = self.db.load_session()
            effective_vin = session.selected_vin if session else ""
        bundle = self.db.fetch_sync_bootstrap(vin=effective_vin or None, limit=limit)
        trips = bundle["trips"]
        if trips:
            needs_inherit = False
            pending_keys: List[Tuple[int, str]] = []
            for row in trips:
                tid = int(row.get("id") or 0)
                st = str(row.get("status") or "")
                miss_s = (not str(row.get("start_location") or "").strip()) and row.get("start_lat") is not None and row.get("start_lon") is not None
                miss_e = (st == "completed") and (not str(row.get("end_location") or "").strip()) and row.get("end_lat") is not None and row.get("end_lon") is not None
                if tid > 0 and (miss_s or miss_e):
                    key = (tid, f"{st}:{int(miss_s)}:{int(miss_e)}")
                    if key not in self._inherit_checked_keys:
                        needs_inherit = True
                        pending_keys.append(key)
            if needs_inherit:
                if len(self._inherit_checked_keys) > 512:
                    self._inherit_checked_keys.clear()
                self._inherit_checked_keys.update(pending_keys)
                try:
                    if self.db.auto_inherit_known_trip_locations(vin=effective_vin or None) > 0:
                        trips = self.db.list_trips(vin=effective_vin or None, limit=limit)
                except Exception:
                    pass
        return {
            "ok": True,
            "vin": effective_vin,
            "trips": trips,
            "count": len(trips),
            "parked_drains": bundle["parked_drains"],
            "vehicle_profile": bundle["vehicle_profile"],
            "live_vehicle": self.poller.live_vehicle_snapshot(effective_vin or None),
        }

    def query_tracks_batch(
        self,
        trip_ids: List[int],
        max_points_per_trip: int = 5000,
    ) -> Dict[str, Any]:
        tracks_map = self.db.query_tracks_batch(trip_ids=trip_ids, max_points_per_trip=max_points_per_trip)
        return {
            "ok": True,
            "count": len(tracks_map),
            "tracks": tracks_map,
        }

    def delete_trip(self, trip_id: int) -> Dict[str, Any]:
        deleted = self.db.delete_trip(trip_id)
        return {"ok": True, "deleted": deleted, "trip_id": trip_id}

    def import_trips_archive(
        self,
        trips: List[Dict[str, Any]],
        health_snapshots: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        stats = self.db.import_trips_archive(trips, health_snapshots=health_snapshots)
        return {"ok": True, **stats}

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
        if updated > 0:
            self._inherit_checked_keys.clear()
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

    def query_energy_composition(
        self,
        begin_time: int,
        end_time: int,
        vin: Optional[str] = None,
    ) -> Dict[str, Any]:
        with self.poller.operation_lock:
            session = self.db.load_session()
            if not session or not session.old_auth:
                raise ValueError("服务端尚未导入有效零跑凭据")
            client = self._build_client(session)
            return client.query_energy_composition(begin_time=begin_time, end_time=end_time, vin=vin)

    def backfill_trip_energy_composition(
        self,
        vin: Optional[str] = None,
        limit: int = 20,
    ) -> Dict[str, Any]:
        from poller import backfill_pending_trip_energy

        with self.poller.operation_lock:
            session = self.db.load_session()
            if not session or not session.old_auth:
                return {"ok": True, "checked": 0, "settled": 0}
            target_vin = (vin or session.selected_vin or "").strip()
            if not target_vin:
                return {"ok": True, "checked": 0, "settled": 0}
            client = self._build_client(session)
            stats = backfill_pending_trip_energy(
                client=client,
                db=self.db,
                vin=target_vin,
                max_items=max(1, min(int(limit), 40)),
                min_retry_gap_ms=None,
            )
            return {"ok": True, **stats}

    def update_trip_energy_breakdowns(
        self,
        vin: Optional[str] = None,
        items: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        effective_vin = self._resolve_vin(vin)
        updated = self.db.update_trip_energy_breakdowns(vin=effective_vin, items=items or [])
        return {"ok": True, "updated": updated}

    @staticmethod
    def _mask_vin_for_diag(raw_vin: Optional[str]) -> str:
        v = (raw_vin or "").strip()
        if not v or v == "SYSTEM":
            return v or "--"
        if len(v) <= 7:
            return v[:2] + "***"
        return f"{v[:3]}***{v[-4:]}"

    def clear_diag_logs(self, vin: Optional[str] = None) -> Dict[str, Any]:
        mem_cleared = self.poller.clear_diag_memory()
        db_cleared = self.db.clear_diag_logs(vin=vin)
        return {
            "ok": True,
            "memory_cleared": mem_cleared,
            "db_cleared": db_cleared,
            "total_cleared": mem_cleared + db_cleared,
        }

    def query_diag_logs(
        self,
        trip_id: Optional[int] = None,
        vin: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        hours: float = 6.0,
        abnormal_only: bool = False,
        limit: int = 800,
    ) -> Dict[str, Any]:
        from datetime import datetime, timedelta, timezone
        from leap_client import now_ms

        sh_tz = timezone(timedelta(hours=8))

        def _fmt_bj(ms: Optional[int]) -> str:
            if not ms or int(ms) <= 0:
                return "--"
            return datetime.fromtimestamp(int(ms) / 1000.0, tz=sh_tz).strftime("%Y-%m-%d %H:%M:%S")

        cur_now = now_ms()
        trip_meta: Optional[Dict[str, Any]] = None
        eff_vin = self._resolve_vin(vin)

        if trip_id is not None and int(trip_id) > 0:
            t_row = self.db.get_trip_by_id(int(trip_id))
            if t_row is not None:
                t_vin = str(t_row.get("vin") or "")
                if not eff_vin and t_vin:
                    eff_vin = t_vin
                t_s = int(t_row.get("start_time_ms") or 0)
                t_e_raw = int(t_row.get("end_time_ms") or t_s)
                t_e = cur_now if str(t_row.get("status") or "") == "active" else max(t_s, t_e_raw)
                if start_ms is None and t_s > 0:
                    start_ms = max(1, t_s - 15 * 60_000)
                if end_ms is None and t_e > 0:
                    end_ms = t_e + 5 * 60_000
                trip_meta = {
                    "id": int(t_row["id"]),
                    "status": str(t_row.get("status") or ""),
                    "start_time_ms": t_s,
                    "end_time_ms": t_e_raw,
                    "start_time_bj": _fmt_bj(t_s),
                    "end_time_bj": _fmt_bj(t_e_raw),
                    "distance_km": t_row.get("distance_km"),
                    "point_count": t_row.get("point_count"),
                }

        if start_ms is None and end_ms is None:
            safe_hours = max(0.25, min(float(hours or 6.0), 72.0))
            end_ms = cur_now + 60_000
            start_ms = max(1, int(cur_now - safe_hours * 3_600_000))

        safe_limit = max(1, min(int(limit or 800), 2000))
        raw_rows = self.poller.query_merged_diag_logs(
            vin=eff_vin or None,
            start_ms=start_ms,
            end_ms=end_ms,
            limit=safe_limit,
        )

        abnormal_reasons = {
            "NO_GPS_COORD",
            "STS_BACKWARD",
            "JUMP_MAX_DIST",
            "JUMP_HIGH_SPEED",
            "API_ERROR",
            "WAF_CIRCUIT_BREAKER",
            "CONTAINER_BOOT",
            "START_NO_GPS",
            "PARK_DRIFT_FILTERED",
        }
        boundary_actions = {"trip_started", "trip_completed", "api_error", "poller_boot", "pre_drive_ready"}

        enriched: List[Dict[str, Any]] = []
        appended_cnt = 0
        rejected_cnt = 0
        api_err_cnt = 0
        max_gap_sec = 0.0

        for r in raw_rows:
            p_ts = int(r.get("poll_ts_ms") or 0)
            s_ts = int(r["sts_ts_ms"]) if r.get("sts_ts_ms") is not None else None
            sts_lag_sec = round((p_ts - s_ts) / 1000.0, 1) if (s_ts is not None and s_ts > 0) else None
            gap_val = float(r["gap_prev_sec"]) if r.get("gap_prev_sec") is not None else None
            if gap_val is not None and gap_val > max_gap_sec:
                max_gap_sec = gap_val

            act = str(r.get("action") or "")
            rc = str(r.get("reason_code") or "NONE")
            if act in ("trip_started", "point_recorded") or rc in ("OK_APPENDED", "SEED_AND_START", "START_DIRECT", "FIRST_GPS_PT", "HEARTBEAT_60S", "FINAL_PARK_STOP"):
                if bool(r.get("has_gps")):
                    appended_cnt += 1
            if rc in ("NO_GPS_COORD", "STS_BACKWARD", "JUMP_MAX_DIST", "JUMP_HIGH_SPEED", "START_NO_GPS"):
                rejected_cnt += 1
            if act == "api_error" or rc in ("API_ERROR", "WAF_CIRCUIT_BREAKER"):
                api_err_cnt += 1

            is_sleep_idle = act == "parked_idle"
            is_abnormal = (
                rc in abnormal_reasons
                or act in boundary_actions
                or (not is_sleep_idle and gap_val is not None and gap_val > 240.0)
                or (not is_sleep_idle and sts_lag_sec is not None and abs(sts_lag_sec) > 180.0)
            )
            if abnormal_only and not is_abnormal:
                continue

            item = {
                "poll_ts_ms": p_ts,
                "poll_time_bj": _fmt_bj(p_ts),
                "sts_ts_ms": s_ts,
                "sts_lag_sec": sts_lag_sec,
                "gap_prev_sec": gap_val,
                "vin_masked": self._mask_vin_for_diag(str(r.get("vin") or "")),
                "trip_id": r.get("trip_id"),
                "action": act,
                "reason_code": rc,
                "gear": r.get("gear") or "",
                "speed_kmh": r.get("speed_kmh"),
                "vehicle_state": r.get("vehicle_state"),
                "locked": r.get("locked"),
                "ac_on": r.get("ac_on"),
                "charge_state": r.get("charge_state"),
                "mileage_km": r.get("mileage_km"),
                "soc": r.get("soc"),
                "fuel_soc": r.get("fuel_soc"),
                "has_gps": bool(r.get("has_gps")),
                "dist_prev_m": r.get("dist_prev_m"),
                "next_wait_sec": r.get("next_wait_sec"),
                "note": r.get("note") or "",
                "is_abnormal": is_abnormal,
            }
            enriched.append(item)

        poller_cfg = self.poller.status_snapshot().get("config") or {}
        header_lines = [
            f"=== 离谱汽车 · 云端采集诊断日志 v{TRACKER_SERVICE_VERSION} (已自动脱敏：不含原始经纬度与完整VIN) ===",
            f"导出时间(北京): {_fmt_bj(cur_now)} | 车辆: {self._mask_vin_for_diag(eff_vin)}",
            f"查询时间窗: {_fmt_bj(start_ms)} ~ {_fmt_bj(end_ms)} | 仅看异常: {'是' if abnormal_only else '否'}",
            (
                f"调度配置: 行车={poller_cfg.get('driving_interval_sec', 15)}s, "
                f"临战预备={poller_cfg.get('pre_drive_interval_sec', 20)}s, "
                f"待命={poller_cfg.get('standby_interval_sec', 30)}s, "
                f"日间={poller_cfg.get('parked_interval_sec', 90)}s, "
                f"凌晨({poller_cfg.get('night_window_shanghai', '00:30-05:00')})={poller_cfg.get('night_parked_interval_sec', 180)}s, "
                f"P挡未下电缓冲={poller_cfg.get('park_finish_sec', 1800)}s"
            ),
            f"统计摘要: 返回事件={len(enriched)}条 | 有效写点={appended_cnt} | 无GPS/拒点={rejected_cnt} | 接口报错={api_err_cnt} | 最大采样间隔={max_gap_sec:.1f}s",
        ]
        if trip_meta is not None:
            header_lines.insert(
                2,
                f"关联行程 #{trip_meta['id']} ({trip_meta['status']}): {trip_meta['start_time_bj']} -> {trip_meta['end_time_bj']} | 里程={trip_meta['distance_km']}km | 轨迹点={trip_meta['point_count']}个",
            )
        header_lines.append("-" * 116)
        header_lines.append("采样时间(北京)      | 间隔   | sts延迟 | 动作 / 原因码                  | 车况(挡/速/电/锁/AC)   | 里程 / 油电         | GPS / 位移   | 下次 | 备注")
        header_lines.append("-" * 116)

        row_lines: List[str] = []
        for it in enriched:
            gap_s = f"{it['gap_prev_sec']:.0f}s" if it["gap_prev_sec"] is not None else "--"
            lag_s = f"{it['sts_lag_sec']:+.0f}s" if it["sts_lag_sec"] is not None else "--"
            act_rc = f"{it['action']}/{it['reason_code']}"
            g_txt = str(it["gear"] or "-")
            spd_txt = f"{it['speed_kmh']:.0f}" if it["speed_kmh"] is not None else "-"
            vs_txt = str(it["vehicle_state"]) if it["vehicle_state"] is not None else "-"
            lk_txt = ("L" if it["locked"] == 1 else "U") if it["locked"] is not None else "-"
            ac_txt = ("AC1" if it["ac_on"] == 1 else "AC0") if it["ac_on"] is not None else "-"
            veh_col = f"{g_txt}/{spd_txt}kmh/v{vs_txt}/{lk_txt}/{ac_txt}"
            odo_txt = f"{it['mileage_km']:.1f}" if it["mileage_km"] is not None else "--"
            soc_txt = f"{it['soc']:.1f}%" if it["soc"] is not None else "--"
            if it["fuel_soc"] is not None:
                soc_txt += f"+油{it['fuel_soc']:.1f}%"
            odo_col = f"{odo_txt}km {soc_txt}"
            gps_txt = "GPS:OK" if it["has_gps"] else "GPS:NO"
            dist_txt = f" {it['dist_prev_m']:.1f}m" if it["dist_prev_m"] is not None else ""
            gps_col = gps_txt + dist_txt
            nxt_txt = f"{it['next_wait_sec']}s" if it["next_wait_sec"] is not None else "--"
            tid_note = f"T#{it['trip_id']} " if it["trip_id"] is not None else ""
            note_txt = (tid_note + str(it["note"] or "")).strip()
            row_lines.append(
                f"{it['poll_time_bj']:<19} | {gap_s:>6} | {lag_s:>7} | {act_rc:<30} | {veh_col:<22} | {odo_col:<19} | {gps_col:<12} | {nxt_txt:>4} | {note_txt}"
            )

        if not row_lines:
            row_lines.append("(当前筛选时间窗内暂无采集日志记录)")

        summary = {
            "total_count": len(enriched),
            "raw_window_count": len(raw_rows),
            "appended_count": appended_cnt,
            "rejected_count": rejected_cnt,
            "api_error_count": api_err_cnt,
            "max_gap_sec": round(max_gap_sec, 1),
            "start_ms": start_ms,
            "end_ms": end_ms,
            "start_time_bj": _fmt_bj(start_ms),
            "end_time_bj": _fmt_bj(end_ms),
        }
        return {
            "ok": True,
            "server_version": TRACKER_SERVICE_VERSION,
            "vin_masked": self._mask_vin_for_diag(eff_vin),
            "trip": trip_meta,
            "summary": summary,
            "logs": enriched,
            "report_text": "\n".join(header_lines + row_lines),
        }
