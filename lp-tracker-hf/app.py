"""Hugging Face Spaces (Gradio + FastAPI) 主入口。

安全设计：
1. /health 仅返回服务存活状态，不泄露任何车辆或账号信息；
2. 所有 /api/* 业务接口强校验请求头 X-Tracker-Secret（恒定时间比对），与 HF Private Space
   的 Authorization: Bearer hf_xxx 网关鉴权头完全隔离、互不冲突；
3. 内置 Gradio 管理页面默认不显示任何数据，必须输入正确的 API_SECRET 才能解锁操作。
"""

from __future__ import annotations

import json
import logging
import os
import signal
import sys
from typing import Any, Dict, List, Optional

# 禁用 Gradio 在 HF Spaces 上默认开启的 Node SSR 进程，避免其在 ASGI startup 期间抢占 7860 端口
os.environ["GRADIO_SSR_MODE"] = "False"

# HF ZeroGPU 硬件启动时会检测进程是否导入 spaces 并注册至少一个 @spaces.GPU 函数；
# 本地开发/非 ZeroGPU 环境若未安装 spaces 则平滑降级。
try:
    import spaces  # type: ignore
except ImportError:
    spaces = None

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import HTMLResponse
from pydantic import BaseModel

from db import TrackerDatabase
from leap_client import LeapApiError
from poller import BackgroundTrackPoller, PollerConfig
from service import TrackerService, extract_client_ip
from web_ui import render_dashboard_html, render_deploy_guide_html

logging.basicConfig(level=logging.INFO, format="[%(asctime)s] %(levelname)s %(message)s")
logger = logging.getLogger("leapauto-tracker")


def _zerogpu_noop() -> str:
    return "ok"


if spaces is not None:
    _zerogpu_noop = spaces.GPU(duration=1)(_zerogpu_noop)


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


class VehicleProfileSyncRequest(BaseModel):
    vin: str = ""
    profile: Optional[Dict[str, Any]] = None


class PeerConfigRequest(BaseModel):
    enabled: bool = True
    peer_url: str = ""
    peer_api_secret: str = ""
    peer_gateway_token: str = ""


class PeerSyncRequest(BaseModel):
    direction: str = "both"
    full: bool = False
    vin: str = ""


def build_fastapi_app(service: TrackerService) -> FastAPI:
    app = FastAPI(
        title="LeapAuto Trajectory Tracker API",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    def _extract_client_key(request: Request) -> str:
        xff = request.headers.get("x-forwarded-for", "")
        host = request.client.host if request.client and request.client.host else "unknown"
        return extract_client_ip(xff, host)

    def require_secret(
        request: Request,
        x_tracker_secret: Optional[str] = Header(default=None, alias="X-Tracker-Secret"),
    ) -> None:
        client_key = _extract_client_key(request)
        locked, retry_sec = service.rate_limiter.is_locked(client_key)
        if locked:
            raise HTTPException(
                status_code=429,
                detail=f"Too many failed authentication attempts, retry after {retry_sec}s",
                headers={"Retry-After": str(retry_sec)},
            )
        if not service.check_secret(x_tracker_secret):
            now_locked, wait_sec = service.rate_limiter.record_failure(client_key)
            if now_locked:
                raise HTTPException(
                    status_code=429,
                    detail=f"Too many failed authentication attempts, retry after {wait_sec}s",
                    headers={"Retry-After": str(wait_sec)},
                )
            raise HTTPException(status_code=401, detail="Invalid or missing X-Tracker-Secret")
        service.rate_limiter.record_success(client_key)

    @app.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def web_dashboard() -> HTMLResponse:
        return HTMLResponse(content=render_dashboard_html("Hugging Face Space"))

    @app.api_route("/guide", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def web_deploy_guide() -> HTMLResponse:
        return HTMLResponse(content=render_deploy_guide_html())

    @app.api_route("/health", methods=["GET", "HEAD"])
    def health() -> Dict[str, str]:
        return {"status": "ok", "service": "leapauto-tracker"}

    @app.get("/api/status", dependencies=[Depends(require_secret)])
    def api_status() -> Dict[str, Any]:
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

    @app.post("/api/peer/config", dependencies=[Depends(require_secret)])
    def api_configure_peer(req: PeerConfigRequest) -> Dict[str, Any]:
        try:
            return service.configure_peer(
                enabled=req.enabled,
                peer_url=req.peer_url,
                peer_api_secret=req.peer_api_secret,
                peer_gateway_token=req.peer_gateway_token,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/api/peer/export", dependencies=[Depends(require_secret)])
    def api_peer_export(
        vin: Optional[str] = Query(default=None),
        since_updated_ms: int = Query(default=0, ge=0),
        before_start_ms: Optional[int] = Query(default=None, ge=1),
        limit_trips: int = Query(default=50, ge=1, le=100),
        include_aux: int = Query(default=1),
    ) -> Dict[str, Any]:
        return service.export_peer_bundle(
            vin=vin,
            since_updated_ms=since_updated_ms,
            before_start_ms=before_start_ms,
            limit_trips=limit_trips,
            include_aux=(include_aux != 0),
        )

    @app.post("/api/peer/import", dependencies=[Depends(require_secret)])
    def api_peer_import(bundle: Dict[str, Any]) -> Dict[str, Any]:
        try:
            return service.import_peer_bundle(bundle)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/peer/sync", dependencies=[Depends(require_secret)])
    def api_peer_sync(req: PeerSyncRequest) -> Dict[str, Any]:
        try:
            return service.sync_with_peer(direction=req.direction, full=req.full, vin=req.vin or None)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    return app


def create_runtime() -> tuple[FastAPI, BackgroundTrackPoller]:
    database_url = os.getenv("DATABASE_URL", "").strip()
    api_secret = os.getenv("API_SECRET", "").strip()

    if not database_url:
        raise RuntimeError("环境变量 DATABASE_URL 未设置，请在 HF Space Settings → Secrets 中配置")
    if len(api_secret) < 8:
        raise RuntimeError("环境变量 API_SECRET 未设置或长度不足 8 位，请在 HF Space Settings → Secrets 中配置")

    logger.info("Initializing LeapAuto tracker database schema...")
    db = TrackerDatabase(database_url=database_url, api_secret=api_secret)
    db.init_schema()
    poller = BackgroundTrackPoller(db=db, config=PollerConfig.from_env())
    service = TrackerService(db=db, poller=poller, api_secret=api_secret)

    fastapi_app = build_fastapi_app(service)
    # 首页 "/" 已直出自包含 Web 智能座舱行程轨迹与充电工作台；
    # 若运行在 HF ZeroGPU 环境（预装 gradio + spaces），仅将不可见 GPU 探针块挂载于子路径 /_gradio 以兼容平台启动扫描
    try:
        import gradio as gr

        with gr.Blocks() as gpu_shim:
            hidden_gpu_btn = gr.Button("noop", visible=False)
            hidden_gpu_out = gr.Textbox(visible=False)
            hidden_gpu_btn.click(_zerogpu_noop, inputs=[], outputs=[hidden_gpu_out])
        mounted_app = gr.mount_gradio_app(fastapi_app, gpu_shim, path="/_gradio", ssr_mode=False)
    except Exception:
        mounted_app = fastapi_app
    logger.info("LeapAuto tracker runtime ready.")
    return mounted_app, poller


def main() -> None:
    import uvicorn

    app, poller = create_runtime()
    poller.start()

    def _handle_shutdown(_signum, _frame):
        poller.stop()
        poller.db.close()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_shutdown)
    signal.signal(signal.SIGINT, _handle_shutdown)

    port = int(os.getenv("GRADIO_SERVER_PORT") or os.getenv("PORT") or "7860")
    logger.info("Starting uvicorn on 0.0.0.0:%s (SSR disabled)", port)
    uvicorn.run(
        app,
        host="0.0.0.0",
        port=port,
        proxy_headers=True,
        forwarded_allow_ips="*",
    )


if __name__ == "__main__":
    main()
