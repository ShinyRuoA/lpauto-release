"""服务编排层（无 FastAPI 框架强耦合依赖，便于直接运行完整行为单元测试）。"""

from __future__ import annotations

import hashlib
import hmac
import math
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

from db import TrackerDatabase
from leap_client import LeapClient, LeapSession
from poller import BackgroundTrackPoller

TRACKER_SERVICE_VERSION = "6.0.4"
TRACKER_SERVICE_VERSION_CODE = 6_000_004
WEB_AUTH_COOKIE_NAME = "lp_tracker_session"
WEB_AUTH_COOKIE_MAX_AGE_SEC = 30 * 24 * 3600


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


def extract_client_ip(xff_header: Optional[str], fallback_host: Optional[str] = "unknown") -> str:
    """提取反向代理网关追加在 X-Forwarded-For 最右侧的真实来源 IP，防止客户端伪造首部绕过限流。"""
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
    """聚合数据库与采集器的单服务编排容器。"""

    def __init__(
        self,
        db: TrackerDatabase,
        poller: BackgroundTrackPoller,
        api_secret: str,
        client_factory: Optional[Callable[[LeapSession], LeapClient]] = None,
        rate_limiter: Optional[AuthRateLimiter] = None,
    ):
        self.db = db
        self.poller = poller
        self.api_secret = api_secret.strip()
        self._client_factory = client_factory
        self.rate_limiter = rate_limiter or AuthRateLimiter()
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

    def delete_trip(self, trip_id: int) -> Dict[str, Any]:
        deleted = self.db.delete_trip(trip_id)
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
