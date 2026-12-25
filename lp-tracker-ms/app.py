"""魔搭创空间 ModelScope Studios (Docker + FastAPI) 一键部署主入口。

架构与安全设计：
1. 固定监听 0.0.0.0:7860（遵循魔搭 Docker 创空间规范，避开平台占用的 8080 端口）；
2. 零外部数据库依赖：未显式设置 DATABASE_URL 时，自动挂载魔搭运行时持久化目录
   `/mnt/workspace/leapauto-tracker.db`（本地 SQLite WAL 模式，0 跨国网络延迟）；
3. 业务鉴权完全通过自定义头 `X-Tracker-Secret`（恒定时间比对 + 防爆破限流），不占用魔搭保留的
   `Authorization` / `X-modelscope-*` / `X-studio-*` 请求头；
4. `/health` 同时支持 GET 与 HEAD，免密仅返回存活状态，完美兼容 UptimeRobot 免费 5 分钟保活。
"""

from __future__ import annotations

from http.cookies import SimpleCookie
import inspect
import json
import logging
import os
from pathlib import Path
import signal
import sys
from typing import Any, Dict, List, Optional, Tuple

os.environ["GRADIO_SSR_MODE"] = "False"
os.environ["GRADIO_ANALYTICS_ENABLED"] = "False"

try:
    import spaces  # type: ignore
except ImportError:
    spaces = None

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from db import TrackerDatabase, normalize_database_url
from leap_client import LeapApiError
from ota_updater import EXIT_CODE_OTA_RESTART, OtaUpdateManager
from poller import BackgroundTrackPoller, PollerConfig, PollerConfigValidationError
from service import (
    TRACKER_SERVICE_VERSION,
    TRACKER_SERVICE_VERSION_CODE,
    WEB_AUTH_COOKIE_MAX_AGE_SEC,
    WEB_AUTH_COOKIE_NAME,
    TrackerService,
    extract_client_ip,
    validate_api_secret_strength,
)
from web_ui import render_dashboard_html, render_deploy_guide_html

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
logger = logging.getLogger("leapauto-tracker-ms")

DEFAULT_MS_WORKSPACE_DIR = "/mnt/workspace"
DEFAULT_MS_DB_FILENAME = "leapauto-tracker.db"


def _zerogpu_noop() -> str:
    return "ok"


if spaces is not None:
    _zerogpu_noop = spaces.GPU(duration=1)(_zerogpu_noop)


def _build_sqlite_file_url(file_path: Path) -> str:
    posix = file_path.resolve().as_posix()
    if posix.startswith("/"):
        return "sqlite:////" + posix.lstrip("/")
    return "sqlite:///" + posix


def resolve_database_url(
    raw_env_url: Optional[str] = None,
    workspace_dir: str = DEFAULT_MS_WORKSPACE_DIR,
    fallback_local_dir: str = "./data",
) -> Tuple[str, bool]:
    """解析魔搭创空间数据库连接串（返回 `(database_url, using_ephemeral_fallback)`）：
    1. 若显式配置了 DATABASE_URL，优先采用用户配置（支持自定义 SQLite 路径或外部 PostgreSQL）；
    2. 若未配置且检测到魔搭持久化卷 `/mnt/workspace` 存在且可写，默认使用 `sqlite:////mnt/workspace/leapauto-tracker.db`；
    3. 本地调试无 `/mnt/workspace` 时回退至 `./data/leapauto-tracker.db`，并返回 `using_ephemeral_fallback=True`。
    """
    explicit = normalize_database_url(raw_env_url or "")
    if explicit:
        return explicit, False

    ws_path = Path(workspace_dir)
    if ws_path.is_dir() and os.access(str(ws_path), os.W_OK):
        return _build_sqlite_file_url(ws_path / DEFAULT_MS_DB_FILENAME), False

    local_dir = Path(fallback_local_dir)
    local_dir.mkdir(parents=True, exist_ok=True)
    return _build_sqlite_file_url(local_dir / DEFAULT_MS_DB_FILENAME), True


class ImportSessionRequest(BaseModel):
    raw_auth: str
    phone: str = ""
    vin: str = ""


class PollerControlRequest(BaseModel):
    paused: bool


class PollerBoostRequest(BaseModel):
    duration_sec: int = 300
    reason: str = "app_open"


class ChargeLedgerSyncRequest(BaseModel):
    vin: str = ""
    anchor: Optional[Dict[str, Any]] = None
    cycles: Optional[List[Dict[str, Any]]] = None
    pricing: Optional[Dict[str, Any]] = None
    limit: int = 2000


class TripLocationsUpdateRequest(BaseModel):
    vin: str = ""
    items: List[Dict[str, Any]] = []


class TripEcBackfillRequest(BaseModel):
    vin: str = ""
    limit: int = 20


class TripEcUpdateRequest(BaseModel):
    vin: str = ""
    items: List[Dict[str, Any]] = []


class VehicleProfileSyncRequest(BaseModel):
    vin: str = ""
    profile: Optional[Dict[str, Any]] = None


class WebAuthLoginRequest(BaseModel):
    remember: bool = True


class OtaConfigRequest(BaseModel):
    enabled: bool


class OtaCheckRequest(BaseModel):
    force_restart: bool = False


def _is_https_request(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    xfp = (request.headers.get("x-forwarded-proto") or "").lower()
    if "https" in xfp:
        return True
    host_only = (request.headers.get("host") or "").lower().split(":")[0]
    if host_only.endswith(".ms.show"):
        return True
    origin = (request.headers.get("origin") or "").lower()
    referer = (request.headers.get("referer") or "").lower()
    return origin.startswith("https://") or referer.startswith("https://")


def _build_web_auth_set_cookie(token: str, remember: bool, is_https: bool) -> str:
    if not token:
        if is_https:
            return f"{WEB_AUTH_COOKIE_NAME}=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; HttpOnly; Secure; SameSite=None; Partitioned"
        return f"{WEB_AUTH_COOKIE_NAME}=; Max-Age=0; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Path=/; HttpOnly; SameSite=Lax"
    age_part = f"Max-Age={WEB_AUTH_COOKIE_MAX_AGE_SEC}; " if remember else ""
    if is_https:
        return f"{WEB_AUTH_COOKIE_NAME}={token}; {age_part}Path=/; HttpOnly; Secure; SameSite=None; Partitioned"
    return f"{WEB_AUTH_COOKIE_NAME}={token}; {age_part}Path=/; HttpOnly; SameSite=Lax"


MAX_DEFAULT_REQUEST_BODY_BYTES = 512 * 1024  # 512 KB
MAX_ARCHIVE_IMPORT_BODY_BYTES = 15 * 1024 * 1024  # 15 MB

SECURITY_RESPONSE_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Robots-Tag": "noindex, nofollow, noarchive",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=()",
}
_SECURITY_HEADER_BYTES: Tuple[Tuple[bytes, bytes], ...] = tuple(
    (k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in SECURITY_RESPONSE_HEADERS.items()
)


class _RequestBodyTooLargeError(Exception):
    def __init__(self, max_bytes: int):
        super().__init__(f"body exceeds {max_bytes}")
        self.max_bytes = max_bytes


class _SecurityAndBodyLimitMiddleware:
    """纯 ASGI 流式请求体防洪上限 + /_gradio 挂载口鉴权封堵 + 全站安全响应头中间件。"""

    def __init__(self, app: Any, service: Optional[TrackerService] = None):
        self.app = app
        self.service = service

    @staticmethod
    def _extract_cookie_token(raw_cookie_hdr: str) -> str:
        if not raw_cookie_hdr:
            return ""
        try:
            jar = SimpleCookie()
            jar.load(raw_cookie_hdr)
            morsel = jar.get(WEB_AUTH_COOKIE_NAME)
            if morsel is not None:
                return morsel.value.strip()
        except Exception:
            pass
        for part in raw_cookie_hdr.split(";"):
            kv = part.strip().split("=", 1)
            if len(kv) == 2 and kv[0].strip() == WEB_AUTH_COOKIE_NAME:
                return kv[1].strip()
        return ""

    async def __call__(self, scope: Dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        path = str(scope.get("path") or "")
        max_bytes = (
            MAX_ARCHIVE_IMPORT_BODY_BYTES
            if path.endswith("/api/backup/import-trips")
            else MAX_DEFAULT_REQUEST_BODY_BYTES
        )

        hdr_secret = ""
        raw_cookie = ""
        xff_hdr = ""
        x_real_ip = ""

        for raw_k, raw_v in scope.get("headers") or ():
            kl = raw_k.lower()
            if kl == b"content-length":
                try:
                    cl_val = int(raw_v.decode("latin-1").strip())
                    if cl_val < 0:
                        raise ValueError("negative content-length")
                except ValueError:
                    bad_resp = JSONResponse(
                        status_code=400,
                        content={"detail": "无效的 Content-Length 请求头"},
                        headers=SECURITY_RESPONSE_HEADERS,
                    )
                    await bad_resp(scope, receive, send)
                    return
                if cl_val > max_bytes:
                    too_large = JSONResponse(
                        status_code=413,
                        content={"detail": f"请求体超出安全大小上限（最大允许 {max_bytes // 1024} KB）"},
                        headers=SECURITY_RESPONSE_HEADERS,
                    )
                    await too_large(scope, receive, send)
                    return
            elif kl == b"x-tracker-secret":
                hdr_secret = raw_v.decode("latin-1", errors="ignore").strip()
            elif kl == b"cookie":
                raw_cookie = raw_v.decode("latin-1", errors="ignore")
            elif kl == b"x-forwarded-for":
                xff_hdr = raw_v.decode("latin-1", errors="ignore")
            elif kl == b"x-real-ip":
                x_real_ip = raw_v.decode("latin-1", errors="ignore")

        # 封堵 HF ZeroGPU /_gradio* 子挂载路径的公网免密暴露（防外部白刷 GPU 配额与 Gradio 默认上传口，仅豁免容器本机 127.0.0.1 内部探针）
        if self.service is not None and (path == "/_gradio" or path.startswith("/_gradio/")):
            client_tuple = scope.get("client")
            peer_host = str(client_tuple[0]) if client_tuple else "unknown"
            is_local_internal_probe = (not xff_hdr) and peer_host in ("127.0.0.1", "::1", "localhost")
            if not is_local_internal_probe:
                client_key = extract_client_ip(xff_hdr, peer_host, x_real_ip)
                locked, retry_sec = self.service.rate_limiter.is_locked(client_key)
                if locked:
                    lim_resp = JSONResponse(
                        status_code=429,
                        content={"detail": f"Too many failed authentication attempts, retry after {retry_sec}s"},
                        headers={**SECURITY_RESPONSE_HEADERS, "Retry-After": str(retry_sec)},
                    )
                    await lim_resp(scope, receive, send)
                    return
                cookie_tok = self._extract_cookie_token(raw_cookie)
                authed_hdr = bool(hdr_secret) and self.service.check_secret(hdr_secret)
                authed_ck = (not hdr_secret) and bool(cookie_tok) and self.service.check_web_session_token(cookie_tok)
                if not (authed_hdr or authed_ck):
                    now_locked, wait_sec = self.service.rate_limiter.record_failure(client_key)
                    if now_locked:
                        lim_resp = JSONResponse(
                            status_code=429,
                            content={"detail": f"Too many failed authentication attempts, retry after {wait_sec}s"},
                            headers={**SECURITY_RESPONSE_HEADERS, "Retry-After": str(wait_sec)},
                        )
                        await lim_resp(scope, receive, send)
                        return
                    unauth_resp = JSONResponse(
                        status_code=401,
                        content={"detail": "Invalid or missing X-Tracker-Secret"},
                        headers=SECURITY_RESPONSE_HEADERS,
                    )
                    await unauth_resp(scope, receive, send)
                    return
                self.service.rate_limiter.record_success(client_key)

        seen_bytes = 0
        body_limit_exceeded = False
        response_started = False

        async def guarded_receive() -> Dict[str, Any]:
            nonlocal seen_bytes, body_limit_exceeded
            msg = await receive()
            if msg.get("type") == "http.request":
                chunk = msg.get("body") or b""
                seen_bytes += len(chunk)
                if seen_bytes > max_bytes:
                    body_limit_exceeded = True
                    raise _RequestBodyTooLargeError(max_bytes)
            return msg

        async def guarded_send(msg: Dict[str, Any]) -> None:
            nonlocal response_started
            if body_limit_exceeded:
                # 抑制 FastAPI 内部捕获读取异常后生成的泛化 HTTP 400，交由外层统一返回精准 HTTP 413
                return
            if msg.get("type") == "http.response.start":
                response_started = True
                hdrs = list(msg.get("headers") or [])
                existing = {k.lower() for k, _ in hdrs}
                for hk_b, hv_b in _SECURITY_HEADER_BYTES:
                    if hk_b not in existing:
                        hdrs.append((hk_b, hv_b))
                msg = {**msg, "headers": hdrs}
            await send(msg)

        try:
            await self.app(scope, guarded_receive, guarded_send)
        except _RequestBodyTooLargeError:
            pass

        if body_limit_exceeded and not response_started:
            too_large = JSONResponse(
                status_code=413,
                content={"detail": f"请求体超出安全大小上限（最大允许 {max_bytes // 1024} KB）"},
                headers=SECURITY_RESPONSE_HEADERS,
            )
            await too_large(scope, receive, send)


def build_fastapi_app(service: TrackerService) -> FastAPI:
    app = FastAPI(
        title="LeapAuto Private Cloud Tracker (ModelScope)",
        version="1.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.add_middleware(GZipMiddleware, minimum_size=500)
    app.add_middleware(_SecurityAndBodyLimitMiddleware, service=service)

    def require_secret(
        request: Request,
        x_tracker_secret: Optional[str] = Header(default=None),
    ) -> None:
        client_key = extract_client_ip(
            request.headers.get("x-forwarded-for"),
            request.client.host if request.client else "unknown",
            request.headers.get("x-real-ip"),
        )
        locked, retry_sec = service.rate_limiter.is_locked(client_key)
        if locked:
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed authentication attempts, retry after {retry_sec}s",
                headers={"Retry-After": str(retry_sec)},
            )
        hdr_secret = (x_tracker_secret or "").strip()
        cookie_tok = (request.cookies.get(WEB_AUTH_COOKIE_NAME) or "").strip()
        web_csrf_ok = (request.headers.get("x-tracker-requested-with") or "").strip() == "LeapAutoWeb"

        authed_by_header = bool(hdr_secret) and service.check_secret(hdr_secret)
        authed_by_cookie = (not hdr_secret) and bool(cookie_tok) and web_csrf_ok and service.check_web_session_token(cookie_tok)
        if not (authed_by_header or authed_by_cookie):
            now_locked, wait_sec = service.rate_limiter.record_failure(client_key)
            if now_locked:
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many failed authentication attempts, retry after {wait_sec}s",
                    headers={"Retry-After": str(wait_sec)},
                )
            raise HTTPException(status_code=401, detail="Invalid or missing X-Tracker-Secret")
        service.rate_limiter.record_success(client_key)

    no_cache_html_headers = {"Cache-Control": "no-cache, no-store, must-revalidate"}

    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def web_dashboard(request: Request) -> HTMLResponse:
        cookie_tok = (request.cookies.get(WEB_AUTH_COOKIE_NAME) or "").strip()
        pre_authed = bool(cookie_tok) and service.check_web_session_token(cookie_tok)
        return HTMLResponse(
            content=render_dashboard_html("ModelScope Studio", pre_authenticated=pre_authed),
            headers=no_cache_html_headers,
        )

    @app.post("/api/auth/login", dependencies=[Depends(require_secret)])
    def api_web_auth_login(
        request: Request,
        response: Response,
        req: Optional[WebAuthLoginRequest] = None,
    ) -> Dict[str, Any]:
        remember = True if req is None else bool(req.remember)
        tok = service.issue_web_session_token()
        if tok:
            response.headers.append(
                "set-cookie",
                _build_web_auth_set_cookie(tok, remember=remember, is_https=_is_https_request(request)),
            )
        return {"ok": True, "status": service.get_status()}

    @app.post("/api/auth/logout")
    def api_web_auth_logout(request: Request, response: Response) -> Dict[str, Any]:
        web_csrf_ok = (request.headers.get("x-tracker-requested-with") or "").strip() == "LeapAutoWeb"
        hdr_sec = (request.headers.get("x-tracker-secret") or "").strip()
        if not (web_csrf_ok or (hdr_sec and service.check_secret(hdr_sec))):
            raise HTTPException(status_code=403, detail="Missing X-Tracker-Requested-With header")
        response.headers.append(
            "set-cookie",
            _build_web_auth_set_cookie("", remember=False, is_https=_is_https_request(request)),
        )
        return {"ok": True}

    @app.api_route("/guide", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def web_deploy_guide() -> HTMLResponse:
        return HTMLResponse(
            content=render_deploy_guide_html(),
            headers=no_cache_html_headers,
        )

    @app.api_route("/health", methods=["GET", "HEAD"])
    def health() -> Dict[str, str]:
        return {
            "status": "ok",
            "service": "leapauto-tracker",
            "version": TRACKER_SERVICE_VERSION,
        }

    @app.get("/api/status", dependencies=[Depends(require_secret)])
    def api_status(request: Request, response: Response) -> Dict[str, Any]:
        # 存量已记住密码的浏览器首次刷新 /api/status 时自动平滑升级下发 HttpOnly + Partitioned 会话 Cookie
        if (request.headers.get("x-tracker-requested-with") or "").strip() == "LeapAutoWeb":
            existing_cookie = (request.cookies.get(WEB_AUTH_COOKIE_NAME) or "").strip()
            if not (existing_cookie and service.check_web_session_token(existing_cookie)):
                remember_hdr = (request.headers.get("x-tracker-remember") or "1").strip() != "0"
                tok = service.issue_web_session_token()
                if tok:
                    response.headers.append(
                        "set-cookie",
                        _build_web_auth_set_cookie(tok, remember=remember_hdr, is_https=_is_https_request(request)),
                    )
        return service.get_status()

    @app.get("/api/trips", dependencies=[Depends(require_secret)])
    def api_trips(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=500),
        before_start_ms: Optional[int] = Query(default=None, ge=1),
    ) -> Dict[str, Any]:
        return service.list_trips(vin=vin, limit=limit, before_start_ms=before_start_ms)

    @app.delete("/api/trips/{trip_id}", dependencies=[Depends(require_secret)])
    def api_delete_trip(trip_id: int) -> Dict[str, Any]:
        return service.delete_trip(trip_id)

    @app.post("/api/trips/{trip_id}/delete", dependencies=[Depends(require_secret)])
    def api_delete_trip_post(trip_id: int) -> Dict[str, Any]:
        return service.delete_trip(trip_id)

    @app.get("/api/tracks", dependencies=[Depends(require_secret)])
    def api_tracks(
        trip_id: Optional[int] = Query(default=None),
        vin: Optional[str] = Query(default=None),
        start_ms: Optional[int] = Query(default=None),
        end_ms: Optional[int] = Query(default=None),
        pad_ms: int = Query(default=60_000, ge=0, le=600_000),
        after_ts_ms: Optional[int] = Query(default=None, ge=0),
    ) -> Dict[str, Any]:
        return service.query_tracks(
            trip_id=trip_id,
            vin=vin,
            start_ms=start_ms,
            end_ms=end_ms,
            pad_ms=pad_ms,
            after_ts_ms=after_ts_ms,
        )

    @app.post("/api/session/import", dependencies=[Depends(require_secret)])
    def api_import_session(req: ImportSessionRequest) -> Dict[str, Any]:
        try:
            return service.import_session(req.raw_auth, phone=req.phone, vin=req.vin)
        except (ValueError, LeapApiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/session/clear", dependencies=[Depends(require_secret)])
    def api_clear_session() -> Dict[str, Any]:
        return service.clear_session()

    @app.post("/api/poll/once", dependencies=[Depends(require_secret)])
    def api_poll_once() -> Dict[str, Any]:
        return service.poller.poll_once()

    @app.post("/api/poller/control", dependencies=[Depends(require_secret)])
    def api_poller_control(req: PollerControlRequest) -> Dict[str, Any]:
        service.poller.set_paused(req.paused)
        return {"ok": True, "paused": service.poller.is_paused()}

    @app.get("/api/poller/config", dependencies=[Depends(require_secret)])
    def api_get_poller_config() -> Dict[str, Any]:
        return service.get_poller_config()

    @app.post("/api/poller/config", dependencies=[Depends(require_secret)])
    def api_update_poller_config(payload: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return service.update_poller_config(payload)
        except PollerConfigValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/poller/boost", dependencies=[Depends(require_secret)])
    def api_poller_boost(req: PollerBoostRequest) -> Dict[str, Any]:
        return service.poller.activate_boost(duration_sec=req.duration_sec, reason=req.reason)

    @app.get("/api/charge-ledger", dependencies=[Depends(require_secret)])
    def api_get_charge_ledger(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=2000, ge=1, le=2000),
    ) -> Dict[str, Any]:
        return service.get_charge_ledger(vin=vin, limit=limit)

    @app.post("/api/charge-ledger/sync", dependencies=[Depends(require_secret)])
    def api_sync_charge_ledger(req: ChargeLedgerSyncRequest) -> Dict[str, Any]:
        try:
            return service.sync_charge_ledger(
                vin=req.vin,
                anchor=req.anchor,
                cycles=req.cycles,
                pricing=req.pricing,
                limit=req.limit,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/trips/locations", dependencies=[Depends(require_secret)])
    def api_update_trip_locations(req: TripLocationsUpdateRequest) -> Dict[str, Any]:
        return service.update_trip_locations(vin=req.vin, items=req.items)

    @app.get("/api/vehicle-profile", dependencies=[Depends(require_secret)])
    def api_get_vehicle_profile(vin: Optional[str] = Query(default=None)) -> Dict[str, Any]:
        return service.get_vehicle_profile(vin=vin)

    @app.post("/api/vehicle-profile/sync", dependencies=[Depends(require_secret)])
    def api_sync_vehicle_profile(req: VehicleProfileSyncRequest) -> Dict[str, Any]:
        try:
            return service.sync_vehicle_profile(vin=req.vin, profile=req.profile)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/parked-drains", dependencies=[Depends(require_secret)])
    def api_list_parked_drains(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=200),
    ) -> Dict[str, Any]:
        return service.list_parked_drains(vin=vin, limit=limit)

    @app.get("/api/health-snapshots", dependencies=[Depends(require_secret)])
    def api_list_health_snapshots(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=90, ge=1, le=120),
    ) -> Dict[str, Any]:
        return service.list_health_snapshots(vin=vin, limit=limit)

    @app.get("/api/energy-composition", dependencies=[Depends(require_secret)])
    def api_query_energy_composition(
        begin_time: int = Query(..., ge=1),
        end_time: int = Query(..., ge=1),
        vin: Optional[str] = Query(default=None),
    ) -> Dict[str, Any]:
        try:
            return service.query_energy_composition(begin_time=begin_time, end_time=end_time, vin=vin)
        except (ValueError, LeapApiError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/trips/backfill-ec", dependencies=[Depends(require_secret)])
    def api_backfill_trip_ec(req: TripEcBackfillRequest) -> Dict[str, Any]:
        return service.backfill_trip_energy_composition(vin=req.vin or None, limit=req.limit)

    @app.post("/api/trips/update-ec", dependencies=[Depends(require_secret)])
    def api_update_trip_ec(req: TripEcUpdateRequest) -> Dict[str, Any]:
        return service.update_trip_energy_breakdowns(vin=req.vin, items=req.items)

    @app.get("/api/diag/logs", dependencies=[Depends(require_secret)])
    def api_query_diag_logs(
        trip_id: Optional[int] = Query(default=None, ge=1),
        vin: Optional[str] = Query(default=None),
        start_ms: Optional[int] = Query(default=None, ge=1),
        end_ms: Optional[int] = Query(default=None, ge=1),
        hours: float = Query(default=6.0, ge=0.25, le=72.0),
        abnormal_only: bool = Query(default=False),
        limit: int = Query(default=800, ge=1, le=2000),
    ) -> Dict[str, Any]:
        return service.query_diag_logs(
            trip_id=trip_id,
            vin=vin,
            start_ms=start_ms,
            end_ms=end_ms,
            hours=hours,
            abnormal_only=abnormal_only,
            limit=limit,
        )

    @app.post("/api/diag/clear", dependencies=[Depends(require_secret)])
    def api_clear_diag_logs(payload: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        raw_vin = str(payload.get("vin") or "").strip() if isinstance(payload, dict) else ""
        return service.clear_diag_logs(vin=raw_vin or None)

    @app.get("/api/ota/status", dependencies=[Depends(require_secret)])
    def api_get_ota_status() -> Dict[str, Any]:
        return {"ok": True, "ota": service.get_ota_status()}

    @app.post("/api/ota/check", dependencies=[Depends(require_secret)])
    def api_trigger_ota_check(req: Optional[OtaCheckRequest] = None) -> Dict[str, Any]:
        force = bool(req.force_restart) if req is not None else False
        return service.trigger_ota_check(force_restart=force)

    @app.post("/api/ota/config", dependencies=[Depends(require_secret)])
    def api_update_ota_config(req: OtaConfigRequest) -> Dict[str, Any]:
        return service.update_ota_config(enabled=req.enabled)

    @app.post("/api/diag/gateway-probe", dependencies=[Depends(require_secret)])
    def api_gateway_probe() -> Dict[str, Any]:
        from leap_client import LeapClient

        return LeapClient.probe_gateway_reachability()

    @app.post("/api/backup/import-trips", dependencies=[Depends(require_secret)])
    def api_import_trips_archive(payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_trips = payload.get("trips") if isinstance(payload, dict) else None
        raw_health = payload.get("health_snapshots") if isinstance(payload, dict) else None
        if not isinstance(raw_trips, list):
            raise HTTPException(status_code=400, detail="trips 必须为数组")
        return service.import_trips_archive(
            trips=raw_trips,
            health_snapshots=raw_health if isinstance(raw_health, list) else None,
        )

    @app.get("/api/sync/bootstrap", dependencies=[Depends(require_secret)])
    def api_get_sync_bootstrap(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=100, ge=1, le=250),
    ) -> Dict[str, Any]:
        return service.get_sync_bootstrap(vin=vin, limit=limit)

    @app.post("/api/tracks/batch", dependencies=[Depends(require_secret)])
    def api_query_tracks_batch(payload: Dict[str, Any]) -> Dict[str, Any]:
        raw_ids = payload.get("trip_ids") if isinstance(payload, dict) else None
        if not isinstance(raw_ids, list):
            raise HTTPException(status_code=400, detail="trip_ids 必须为数组")
        raw_max = payload.get("max_points_per_trip") if isinstance(payload, dict) else None
        if raw_max is None:
            max_pts = 5000
        elif isinstance(raw_max, bool):
            raise HTTPException(status_code=400, detail="max_points_per_trip 必须为正整数")
        else:
            try:
                max_pts = int(raw_max)
            except (TypeError, ValueError) as exc:
                raise HTTPException(status_code=400, detail="max_points_per_trip 必须为正整数") from exc
            if max_pts <= 0:
                raise HTTPException(status_code=400, detail="max_points_per_trip 必须为正整数")
        return service.query_tracks_batch(trip_ids=raw_ids, max_points_per_trip=max_pts)

    app.state.tracker_service = service
    return app


def create_runtime() -> Tuple[FastAPI, BackgroundTrackPoller]:
    api_secret = os.getenv("API_SECRET", "").strip()
    weak_reason = validate_api_secret_strength(api_secret)
    if weak_reason:
        raise RuntimeError(f"{weak_reason}（请在容器环境变量或平台密文变量 Secrets 中修改后重启服务）")

    database_url, is_fallback = resolve_database_url(os.getenv("DATABASE_URL", ""))
    if is_fallback:
        logger.warning(
            "未检测到 /mnt/workspace 持久化挂载目录，已使用本地 ./data/leapauto-tracker.db（若在无持久盘的容器云运行，请配置 DATABASE_URL=postgresql://...）"
        )
    else:
        db_kind = "SQLite (/mnt/workspace)" if database_url.startswith("sqlite://") else "PostgreSQL"
        logger.info("Using persistent tracker database backend: %s", db_kind)

    logger.info("Initializing LeapAuto tracker database schema...")
    db = TrackerDatabase(database_url=database_url, api_secret=api_secret)
    db.init_schema()
    poller = BackgroundTrackPoller(db=db, config=PollerConfig.from_env())
    ota_manager = OtaUpdateManager(
        current_version=TRACKER_SERVICE_VERSION,
        current_version_code=TRACKER_SERVICE_VERSION_CODE,
        is_busy_fn=poller.is_busy_for_ota_restart,
        on_diag_event=poller.record_system_diag_event,
    )
    service = TrackerService(db=db, poller=poller, api_secret=api_secret, ota_manager=ota_manager)

    fastapi_app = build_fastapi_app(service)
    mounted_app = fastapi_app
    if spaces is not None:
        try:
            import gradio as gr  # type: ignore

            with gr.Blocks() as gpu_shim:
                hidden_gpu_btn = gr.Button("noop", visible=False)
                hidden_gpu_out = gr.Textbox(visible=False)
                hidden_gpu_btn.click(_zerogpu_noop, inputs=[], outputs=[hidden_gpu_out])
            mounted_app = gr.mount_gradio_app(fastapi_app, gpu_shim, path="/_gradio", ssr_mode=False)
            if mounted_app is not fastapi_app:
                mounted_app.add_middleware(_SecurityAndBodyLimitMiddleware, service=service)
            mounted_app.state.tracker_service = service
        except Exception:
            mounted_app = fastapi_app

    logger.info(
        "LeapAuto ModelScope tracker v%s runtime ready (OTA source=%s, auto_ota=%s).",
        TRACKER_SERVICE_VERSION,
        ota_manager.active_source,
        ota_manager.status_snapshot().get("enabled"),
    )
    return mounted_app, poller


def main() -> None:
    import uvicorn

    app, poller = create_runtime()
    service: TrackerService = app.state.tracker_service
    poller.start()
    if service.ota_manager is not None:
        service.ota_manager.start()

    port = int(os.getenv("PORT") or os.getenv("GRADIO_SERVER_PORT") or "7860")
    uv_config = uvicorn.Config(
        app,
        host="0.0.0.0",
        port=port,
        proxy_headers=False,
    )
    uv_server = uvicorn.Server(uv_config)
    ota_restart_flag = {"requested": False}

    def _request_ota_hot_restart() -> None:
        ota_restart_flag["requested"] = True
        uv_server.should_exit = True

    if service.ota_manager is not None:
        service.ota_manager.set_restart_callback(_request_ota_hot_restart)

    logger.info("Starting uvicorn on 0.0.0.0:%s", port)
    try:
        uv_server.run()
    finally:
        if service.ota_manager is not None:
            service.ota_manager.stop()
        poller.stop()
        poller.db.close()

    if ota_restart_flag["requested"]:
        logger.info("Exiting cleanly (code=%d) for supervisor OTA hot-reload...", EXIT_CODE_OTA_RESTART)
        sys.exit(EXIT_CODE_OTA_RESTART)


if __name__ == "__main__":
    main()
