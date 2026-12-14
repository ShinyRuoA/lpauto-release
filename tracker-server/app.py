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
from pydantic import BaseModel

from db import TrackerDatabase
from leap_client import LeapApiError
from poller import BackgroundTrackPoller, PollerConfig
from service import TrackerService, extract_client_ip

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

    @app.get("/health")
    def health() -> Dict[str, str]:
        return {"status": "ok", "service": "leapauto-tracker"}

    @app.get("/api/status", dependencies=[Depends(require_secret)])
    def api_status() -> Dict[str, Any]:
        return service.get_status()

    @app.get("/api/trips", dependencies=[Depends(require_secret)])
    def api_trips(
        vin: Optional[str] = Query(default=None),
        limit: int = Query(default=50, ge=1, le=200),
    ) -> Dict[str, Any]:
        return service.list_trips(vin=vin, limit=limit)

    @app.delete("/api/trips/{trip_id}", dependencies=[Depends(require_secret)])
    def api_delete_trip(trip_id: int) -> Dict[str, Any]:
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

    return app


def build_gradio_blocks(service: TrackerService):
    import gradio as gr

    def _guard(secret: str) -> Optional[str]:
        locked, retry_sec = service.rate_limiter.is_locked("gradio_ui")
        if locked:
            return f"❌ 密码连续错误次数过多，请等待 {retry_sec} 秒后再试"
        if not service.check_secret(secret):
            now_locked, wait_sec = service.rate_limiter.record_failure("gradio_ui")
            if now_locked:
                return f"❌ 密码连续错误次数过多，已临时锁定 {wait_sec} 秒"
            return "❌ 管理密码（API_SECRET）不正确，拒绝访问"
        service.rate_limiter.record_success("gradio_ui")
        return None

    def ui_status(secret: str) -> str:
        err = _guard(secret)
        if err:
            return err
        return json.dumps(service.get_status(), ensure_ascii=False, indent=2)

    def ui_import(secret: str, raw_auth: str, phone: str, vin: str) -> str:
        err = _guard(secret)
        if err:
            return err
        try:
            res = service.import_session(raw_auth, phone=phone, vin=vin)
            return "✅ 凭据导入并验证成功：\n" + json.dumps(res, ensure_ascii=False, indent=2)
        except Exception as exc:
            return f"❌ 导入失败：{exc}"

    def ui_poll_once(secret: str) -> str:
        err = _guard(secret)
        if err:
            return err
        res = service.poller.poll_once()
        return json.dumps(res, ensure_ascii=False, indent=2)

    def ui_toggle_pause(secret: str, pause: bool) -> str:
        err = _guard(secret)
        if err:
            return err
        service.poller.set_paused(pause)
        return "✅ 已暂停自动采集" if pause else "✅ 已恢复自动采集"

    def ui_clear(secret: str) -> str:
        err = _guard(secret)
        if err:
            return err
        res = service.clear_session()
        return "✅ " + res["message"]

    with gr.Blocks() as demo:
        gr.Markdown(
            "## 🚗 零跑智控 · 私有云端轨迹服务\n"
            "所有数据操作与查询均受 `API_SECRET` 保护；原始凭据经加密存储在独立 Neon 数据库中。"
        )
        secret_input = gr.Textbox(
            label="管理密码 (API_SECRET)",
            type="password",
            placeholder="请输入你在 HF Secrets 中配置的 API_SECRET",
        )

        with gr.Row():
            btn_status = gr.Button("查看运行状态", variant="primary")
            btn_poll = gr.Button("立即采样一次")
            btn_pause = gr.Button("暂停采集")
            btn_resume = gr.Button("恢复采集")
            btn_clear = gr.Button("清空凭据", variant="stop")

        output_box = gr.Textbox(label="执行结果（已脱敏）", lines=10, interactive=False)

        with gr.Accordion("初始化 / 更新零跑登录凭据（推荐导入共享副账号）", open=False):
            raw_auth_input = gr.Textbox(
                label="零跑登录凭据（JSON 或 accountId,token,refreshToken）",
                lines=1,
                type="password",
                placeholder='{"accountId":"...","token":"...","refreshToken":"...","deviceId":"..."}',
            )
            with gr.Row():
                phone_input = gr.Textbox(label="手机号（可选，用于旧 Token 兜底续期）", type="password")
                vin_input = gr.Textbox(label="指定 VIN（可选，默认首辆车）")
            btn_import = gr.Button("导入并验证凭据", variant="primary")

        btn_status.click(ui_status, inputs=[secret_input], outputs=[output_box])
        btn_poll.click(ui_poll_once, inputs=[secret_input], outputs=[output_box])
        btn_pause.click(lambda s: ui_toggle_pause(s, True), inputs=[secret_input], outputs=[output_box])
        btn_resume.click(lambda s: ui_toggle_pause(s, False), inputs=[secret_input], outputs=[output_box])
        btn_clear.click(ui_clear, inputs=[secret_input], outputs=[output_box])
        btn_import.click(
            ui_import,
            inputs=[secret_input, raw_auth_input, phone_input, vin_input],
            outputs=[output_box],
        )

        # 满足 HF ZeroGPU 启动事件扫描，按钮不可见且不消耗任何 GPU 配额
        hidden_gpu_btn = gr.Button("noop", visible=False)
        hidden_gpu_out = gr.Textbox(visible=False)
        hidden_gpu_btn.click(_zerogpu_noop, inputs=[], outputs=[hidden_gpu_out])

    return demo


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
    import gradio as gr

    demo = build_gradio_blocks(service)
    mounted_app = gr.mount_gradio_app(fastapi_app, demo, path="/", ssr_mode=False)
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
