"""智能变速行车轨迹采集器与行程切分状态机。

采集策略：
1. 行车态（挂 D/R 档或车速 > 0 或里程推进）：每 POLL_DRIVING_SEC（默认 15s）采样一次；
2. 临战预备态（检测到车辆解锁、车门/尾门开启、或远程/预约空调开启前 25 分钟）：每 POLL_PRE_DRIVE_SEC（默认 20s）采样一次，零延迟捕捉起步；
3. 上电待命、停车结单缓冲期、或 App/蓝牙唤醒预备（5 分钟）：每 POLL_STANDBY_SEC（默认 30s）采样一次；
4. 日间停车休眠态（05:00~00:30 北京时间）：每 POLL_PARKED_SEC（默认 90s）并叠加 ±15% 随机抖动（约 76~104s），覆盖早 5 点出行与午夜晚归；
5. 凌晨静默休眠态（00:30~05:00 北京时间）：降频至 POLL_NIGHT_PARKED_SEC（默认 180s / 3 分钟）叠加随机抖动，兼顾低请求量与凌晨突发出行前段轨迹完整性；
6. 过滤 GPS 异常跳变与原地重复噪点；回 P 档未下电且未充电静止满 PARK_FINISH_SEC（默认 1800s / 30 分钟）自动结单，锁车下电或插枪充电立即结单。
"""

from __future__ import annotations

from collections import deque
import json
import os
import random
import re
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

from db import TrackerDatabase
from leap_client import (
    DRIVING_GEARS,
    LeapApiError,
    LeapClient,
    LeapSession,
    TelemetrySample,
    estimate_battery_capacity_kwh,
    haversine_km,
    now_ms,
)

SHANGHAI_TZ = timezone(timedelta(hours=8))
CHARGE_SLICE_BUCKET_MS = 5 * 60_000  # 5 分钟对齐时间轴切片（兼容所有 15/30/60 分钟分时电价节点）
MAX_CHARGE_STEP_INTEGRATION_MS = 30 * 60_000
MIN_ACTIVE_CHARGING_POWER_KW = 0.30


def distribute_energy_into_5m_buckets(
    buckets: Dict[int, List[float]],
    start_ms: int,
    end_ms: int,
    delta_kwh: float,
) -> None:
    """将时间区间 [start_ms, end_ms] 内充入的电量按重叠毫秒比例切入 5 分钟分桶，并保留桶内真实有效起止边界。"""
    if delta_kwh <= 0.0 or end_ms <= start_ms or start_ms <= 0:
        return
    total_ms = end_ms - start_ms
    cursor = start_ms
    while cursor < end_ms:
        b_start = (cursor // CHARGE_SLICE_BUCKET_MS) * CHARGE_SLICE_BUCKET_MS
        b_end = min(end_ms, b_start + CHARGE_SLICE_BUCKET_MS)
        step = max(1, b_end - cursor)
        part_kwh = delta_kwh * (float(step) / float(total_ms))
        existing = buckets.get(b_start)
        if existing is None:
            buckets[b_start] = [float(cursor), float(b_end), part_kwh]
        else:
            existing[0] = min(existing[0], float(cursor))
            existing[1] = max(existing[1], float(b_end))
            existing[2] = existing[2] + part_kwh
        cursor = b_end


def export_energy_slices(buckets: Dict[int, List[float]], max_buckets: int = 288) -> List[Dict[str, Any]]:
    """导出按时间升序排列的紧凑 5 分钟电量切片数组（首尾半桶保留精确有效起止毫秒，避免窗口二次裁剪打折）。"""
    if not buckets:
        return []
    out: List[Dict[str, Any]] = []
    for b_start in sorted(buckets.keys()):
        entry = buckets[b_start]
        s_ms = int(entry[0])
        e_ms = max(s_ms + 1_000, int(entry[1]))
        val = round(float(entry[2]), 4)
        if val >= 0.0005:
            out.append({"s": s_ms, "e": e_ms, "kwh": val})
    if len(out) > max_buckets:
        out = out[-max_buckets:]
    return out


POLLER_DYNAMIC_CONFIG_META_KEY = "poller_dynamic_config_json"
MAX_SAFE_DAILY_IDLE_REQUESTS = 1200

POLLER_SAFETY_LIMITS: Dict[str, Any] = {
    "driving_interval_sec": {"min": 10, "max": 120, "default": 15},
    "pre_drive_interval_sec": {"min": 15, "max": 180, "default": 20},
    "standby_interval_sec": {"min": 20, "max": 300, "default": 30},
    "charging_interval_sec": {"min": 60, "max": 600, "default": 90},
    "parked_interval_sec": {"min": 60, "max": 1800, "default": 90},
    "night_parked_interval_sec": {"min": 120, "max": 3600, "default": 180},
    "night_span_minutes": {"min": 180, "max": 720, "default_start": "00:30", "default_end": "05:00"},
    "parked_jitter_pct": {"min": 10, "max": 35, "default": 15},
    "park_finish_min": {"min": 2, "max": 60, "default": 30},
    "max_daily_idle_requests": MAX_SAFE_DAILY_IDLE_REQUESTS,
}


class PollerConfigValidationError(ValueError):
    """当用户提交的采集频率或静默时段低于防封控安全底线时抛出（前后端双层硬拒绝）。"""


def format_minute_to_hhmm(minute_of_day: int) -> str:
    safe_min = max(0, min(1439, int(minute_of_day)))
    return f"{safe_min // 60:02d}:{safe_min % 60:02d}"


def parse_hhmm_to_minute(raw: Any, field_label: str) -> int:
    if not isinstance(raw, str):
        raise PollerConfigValidationError(f"{field_label} 格式无效，请使用 HH:MM（如 00:30）")
    m = re.match(r"^(\d{1,2}):(\d{2})$", raw.strip())
    if not m:
        raise PollerConfigValidationError(f"{field_label} 格式无效，请使用 HH:MM（如 00:30）")
    hh = int(m.group(1))
    mm = int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise PollerConfigValidationError(f"{field_label} 超出有效时间范围（00:00 ~ 23:59）")
    return hh * 60 + mm


def compute_night_span_minutes(start_min: int, end_min: int) -> int:
    if start_min == end_min:
        return 0
    if end_min > start_min:
        return end_min - start_min
    return (1440 - start_min) + end_min


def estimate_daily_idle_requests(
    parked_interval_sec: int,
    night_parked_interval_sec: int,
    night_span_min: int,
) -> int:
    safe_parked = max(1, int(parked_interval_sec))
    safe_night = max(1, int(night_parked_interval_sec))
    safe_span = max(0, min(1440, int(night_span_min)))
    night_sec = safe_span * 60.0
    day_sec = (1440 - safe_span) * 60.0
    return int(round((day_sec / safe_parked) + (night_sec / safe_night)))


@dataclass
class PollerConfig:
    driving_interval_sec: int = 15
    pre_drive_interval_sec: int = 20
    standby_interval_sec: int = 30
    charging_interval_sec: int = 90
    parked_interval_sec: int = 90
    night_parked_interval_sec: int = 180
    night_start_minute: int = 30  # 00:30 Asia/Shanghai
    night_end_minute: int = 5 * 60  # 05:00 Asia/Shanghai
    parked_jitter_ratio: float = 0.15
    boost_duration_sec: int = 300
    park_finish_sec: int = 1800
    ac_pre_drive_max_ms: int = 25 * 60 * 1000
    min_move_meters: float = 5.0
    stationary_heartbeat_ms: int = 60_000
    max_jump_km: float = 500.0
    max_jump_window_ms: int = 5 * 60 * 1000
    max_plausible_speed_kmh: float = 320.0
    start_point_max_age_ms: int = 15 * 60 * 1000
    start_ts_max_gap_ms: int = 3 * 60 * 1000

    @classmethod
    def from_env(cls) -> "PollerConfig":
        def _env_int(name: str, default: int, low: int, high: int) -> int:
            raw = os.getenv(name, "").strip()
            try:
                val = int(raw) if raw else default
            except ValueError:
                val = default
            return max(low, min(high, val))

        def _env_float(name: str, default: float, low: float, high: float) -> float:
            raw = os.getenv(name, "").strip()
            try:
                val = float(raw) if raw else default
            except ValueError:
                val = default
            return max(low, min(high, val))

        driving = _env_int("POLL_DRIVING_SEC", 15, 10, 120)
        pre_drive = max(driving, _env_int("POLL_PRE_DRIVE_SEC", 20, 15, 180))
        standby = max(pre_drive, _env_int("POLL_STANDBY_SEC", 30, 20, 300))
        charging = _env_int("POLL_CHARGING_SEC", 90, 60, 600)
        parked = _env_int("POLL_PARKED_SEC", 90, 60, 1800)
        night_parked = max(parked, _env_int("POLL_NIGHT_PARKED_SEC", 180, 120, 3600))
        return cls(
            driving_interval_sec=driving,
            pre_drive_interval_sec=pre_drive,
            standby_interval_sec=standby,
            charging_interval_sec=charging,
            parked_interval_sec=parked,
            night_parked_interval_sec=night_parked,
            parked_jitter_ratio=_env_float("POLL_JITTER_RATIO", 0.15, 0.10, 0.35),
            boost_duration_sec=_env_int("POLL_BOOST_DURATION_SEC", 300, 60, 600),
            park_finish_sec=_env_int("PARK_FINISH_SEC", 1800, 120, 3600),
        )

    def to_admin_dict(self, source: str = "default") -> Dict[str, Any]:
        night_start = format_minute_to_hhmm(self.night_start_minute)
        night_end = format_minute_to_hhmm(self.night_end_minute)
        night_span = compute_night_span_minutes(self.night_start_minute, self.night_end_minute)
        est_daily = estimate_daily_idle_requests(
            self.parked_interval_sec,
            self.night_parked_interval_sec,
            night_span,
        )
        return {
            "driving_interval_sec": self.driving_interval_sec,
            "pre_drive_interval_sec": self.pre_drive_interval_sec,
            "standby_interval_sec": self.standby_interval_sec,
            "charging_interval_sec": self.charging_interval_sec,
            "parked_interval_sec": self.parked_interval_sec,
            "night_parked_interval_sec": self.night_parked_interval_sec,
            "night_start_hhmm": night_start,
            "night_end_hhmm": night_end,
            "night_window_shanghai": f"{night_start}-{night_end}",
            "night_span_minutes": night_span,
            "parked_jitter_ratio": round(self.parked_jitter_ratio, 2),
            "parked_jitter_pct": int(round(self.parked_jitter_ratio * 100)),
            "boost_duration_sec": self.boost_duration_sec,
            "park_finish_sec": self.park_finish_sec,
            "park_finish_min": int(round(self.park_finish_sec / 60.0)),
            "estimated_daily_idle_requests": est_daily,
            "max_daily_idle_requests": MAX_SAFE_DAILY_IDLE_REQUESTS,
            "config_source": source,
            "limits": POLLER_SAFETY_LIMITS,
        }


def validate_and_build_dynamic_poller_config(
    payload: Dict[str, Any],
    base: Optional[PollerConfig] = None,
) -> PollerConfig:
    """严格校验动态采集频率与时段参数：任何低于防封安全底线的取值直接抛出 PollerConfigValidationError，绝不静默截断或落库。"""
    if not isinstance(payload, dict):
        raise PollerConfigValidationError("无效的配置载荷，必须为 JSON 对象")
    seed = base or PollerConfig.from_env()

    def _req_int(key: str, label: str, lo: int, hi: int, fallback: int, unit: str = "秒") -> int:
        raw = payload.get(key, fallback)
        if isinstance(raw, bool) or raw is None or str(raw).strip() == "":
            raise PollerConfigValidationError(f"{label} 不能为空，安全范围为 {lo} ~ {hi} {unit}")
        try:
            if isinstance(raw, float) and not raw.is_integer():
                raise ValueError("non-integer float")
            val = int(str(raw).strip())
        except ValueError as exc:
            raise PollerConfigValidationError(f"{label} 必须为整数（安全范围 {lo} ~ {hi} {unit}）") from exc
        if val < lo:
            raise PollerConfigValidationError(f"{label} 不能低于安全下限 {lo} {unit}（当前输入 {val} {unit}，过低易触发零跑风控封禁）")
        if val > hi:
            raise PollerConfigValidationError(f"{label} 不能超过上限 {hi} {unit}（当前输入 {val} {unit}）")
        return val

    driving = _req_int("driving_interval_sec", "行车中采集间隔", 10, 120, seed.driving_interval_sec)
    pre_drive = _req_int("pre_drive_interval_sec", "解锁/开门/开空调预备间隔", 15, 180, seed.pre_drive_interval_sec)
    standby = _req_int("standby_interval_sec", "上电待命/停稳缓冲间隔", 20, 300, seed.standby_interval_sec)
    charging = _req_int("charging_interval_sec", "充电中采样间隔", 60, 600, seed.charging_interval_sec)
    parked = _req_int("parked_interval_sec", "日间停车休眠间隔", 60, 1800, seed.parked_interval_sec)
    night_parked = _req_int("night_parked_interval_sec", "夜间静默休眠间隔", 120, 3600, seed.night_parked_interval_sec)

    if pre_drive < driving:
        raise PollerConfigValidationError(
            f"预备快采间隔（{pre_drive} 秒）不能小于行车中采集间隔（{driving} 秒）"
        )
    if standby < pre_drive:
        raise PollerConfigValidationError(
            f"上电待命间隔（{standby} 秒）不能小于预备快采间隔（{pre_drive} 秒）"
        )
    if night_parked < parked:
        raise PollerConfigValidationError(
            f"夜间静默间隔（{night_parked} 秒）不能小于日间停车休眠间隔（{parked} 秒）"
        )

    start_hhmm = payload.get("night_start_hhmm", format_minute_to_hhmm(seed.night_start_minute))
    end_hhmm = payload.get("night_end_hhmm", format_minute_to_hhmm(seed.night_end_minute))
    night_start_min = parse_hhmm_to_minute(start_hhmm, "夜间静默开始时间")
    night_end_min = parse_hhmm_to_minute(end_hhmm, "夜间静默结束时间")
    night_span = compute_night_span_minutes(night_start_min, night_end_min)
    if night_span < 180:
        raise PollerConfigValidationError(
            f"夜间静默时段跨度至少需要 3 小时（180 分钟，当前仅 {night_span} 分钟），禁止关闭夜间防风控降频保护"
        )
    if night_span > 720:
        raise PollerConfigValidationError(
            f"夜间静默时段跨度不能超过 12 小时（当前 {night_span} 分钟）"
        )

    if "parked_jitter_pct" in payload:
        jitter_pct = _req_int("parked_jitter_pct", "驻车随机抖动比例", 10, 35, int(round(seed.parked_jitter_ratio * 100)), unit="%")
        jitter_ratio = round(jitter_pct / 100.0, 2)
    elif "parked_jitter_ratio" in payload:
        raw_jr = payload.get("parked_jitter_ratio")
        if isinstance(raw_jr, bool) or raw_jr is None:
            raise PollerConfigValidationError("驻车随机抖动比例无效（安全范围 10% ~ 35%）")
        try:
            jr_f = float(raw_jr)
        except (TypeError, ValueError) as exc:
            raise PollerConfigValidationError("驻车随机抖动比例必须为数值（安全范围 10% ~ 35%）") from exc
        if jr_f < 0.0999:
            raise PollerConfigValidationError("驻车随机抖动比例不能低于安全下限 10%（禁止设为 0 关闭随机抖动）")
        if jr_f > 0.3501:
            raise PollerConfigValidationError("驻车随机抖动比例不能超过 35%")
        jitter_ratio = round(jr_f, 2)
    else:
        jitter_ratio = max(0.10, min(0.35, round(seed.parked_jitter_ratio, 2)))

    if "park_finish_min" in payload and "park_finish_sec" not in payload:
        finish_min = _req_int("park_finish_min", "挂 P 挡未锁车结单缓冲时长", 2, 60, max(2, min(60, int(round(seed.park_finish_sec / 60.0)))), unit="分钟")
        park_finish_sec = finish_min * 60
    else:
        park_finish_sec = _req_int("park_finish_sec", "挂 P 挡未锁车结单缓冲时长", 120, 3600, max(120, min(3600, seed.park_finish_sec)), unit="秒")

    est_daily = estimate_daily_idle_requests(parked, night_parked, night_span)
    if est_daily > MAX_SAFE_DAILY_IDLE_REQUESTS:
        raise PollerConfigValidationError(
            f"当前参数组合预估全天静置请求达 {est_daily} 次/天，超过防封安全上限 {MAX_SAFE_DAILY_IDLE_REQUESTS} 次/天，请调大日间/夜间停车间隔或延长夜间时段"
        )

    return PollerConfig(
        driving_interval_sec=driving,
        pre_drive_interval_sec=pre_drive,
        standby_interval_sec=standby,
        charging_interval_sec=charging,
        parked_interval_sec=parked,
        night_parked_interval_sec=night_parked,
        night_start_minute=night_start_min,
        night_end_minute=night_end_min,
        parked_jitter_ratio=jitter_ratio,
        boost_duration_sec=seed.boost_duration_sec,
        park_finish_sec=park_finish_sec,
        ac_pre_drive_max_ms=seed.ac_pre_drive_max_ms,
        min_move_meters=seed.min_move_meters,
        stationary_heartbeat_ms=seed.stationary_heartbeat_ms,
        max_jump_km=seed.max_jump_km,
        max_jump_window_ms=seed.max_jump_window_ms,
        max_plausible_speed_kmh=seed.max_plausible_speed_kmh,
        start_point_max_age_ms=seed.start_point_max_age_ms,
        start_ts_max_gap_ms=seed.start_ts_max_gap_ms,
    )


def is_night_quiet_window(ts_ms: int, config: PollerConfig) -> bool:
    """判断给定时间戳（按北京时间 UTC+8）是否处于深夜低频巡检窗口。"""
    start = config.night_start_minute
    end = config.night_end_minute
    if start == end or config.night_parked_interval_sec <= 0:
        return False
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=SHANGHAI_TZ)
    minute_of_day = dt.hour * 60 + dt.minute
    if start > end:
        return minute_of_day >= start or minute_of_day < end
    return start <= minute_of_day < end


def resolve_parked_interval_sec(ts_ms: int, config: PollerConfig) -> int:
    """根据北京时间昼夜时段返回停车休眠巡检基准间隔（秒）。"""
    if is_night_quiet_window(ts_ms, config):
        return config.night_parked_interval_sec
    return config.parked_interval_sec


def apply_poll_jitter(
    base_sec: int,
    jitter_ratio: float,
    rand_fn: Optional[Callable[[], float]] = None,
) -> int:
    """为停车巡检间隔注入对称随机抖动，打破固定等间隔机械特征。"""
    if base_sec <= 0 or jitter_ratio <= 0.0:
        return base_sec
    r = rand_fn() if rand_fn is not None else random.random()
    r = max(0.0, min(1.0, float(r)))
    factor = 1.0 + (r * 2.0 - 1.0) * jitter_ratio
    return max(10, int(round(base_sec * factor)))


def is_location_jump(
    prev_lat: float,
    prev_lon: float,
    prev_ts_ms: int,
    lat: float,
    lon: float,
    ts_ms: int,
    config: PollerConfig,
) -> bool:
    dist_km = haversine_km(prev_lat, prev_lon, lat, lon)
    elapsed_ms = ts_ms - prev_ts_ms
    if 0 <= elapsed_ms <= config.max_jump_window_ms and dist_km > config.max_jump_km:
        return True
    if elapsed_ms >= 1000:
        implied_speed = dist_km / (elapsed_ms / 3_600_000.0)
        if implied_speed > config.max_plausible_speed_kmh and dist_km > 0.3:
            return True
    return False


DEEP_SLEEP_THRESHOLD_MS = 60 * 60 * 1000  # 锁车下电且车机 sts 连续冻结满 1 小时进入一级深度休眠
ULTRA_DEEP_SLEEP_THRESHOLD_MS = 6 * 60 * 60 * 1000  # 锁车下电且车机 sts 连续冻结满 6 小时进入二级超深休眠
DEEP_SLEEP_DAY_SEC = 300  # 日间一级深度休眠：5 分钟
DEEP_SLEEP_NIGHT_SEC = 600  # 夜间一级深度休眠：10 分钟
ULTRA_DEEP_SLEEP_DAY_SEC = 420  # 日间二级超深休眠：7 分钟
ULTRA_DEEP_SLEEP_NIGHT_SEC = 900  # 夜间二级超深休眠：15 分钟


class TripSegmentProcessor:
    """无网络依赖的纯轨迹切分与写库处理器（便于独立单元测试）。"""

    def __init__(self, db: TrackerDatabase, config: Optional[PollerConfig] = None):
        self.db = db
        self.config = config or PollerConfig()
        self._last_sample_by_vin: Dict[str, TelemetrySample] = {}
        self._parked_since_by_vin: Dict[str, int] = {}
        self._parked_end_ts_by_vin: Dict[str, int] = {}
        self._parked_end_soc_by_vin: Dict[str, Optional[float]] = {}
        self._parked_end_fuel_soc_by_vin: Dict[str, Optional[float]] = {}
        self._gps_dist_by_trip_id: Dict[int, float] = {}
        self._charge_watch_by_vin: Dict[str, Dict[str, Any]] = {}
        self._parked_watch_by_vin: Dict[str, Dict[str, Any]] = {}
        self._last_health_snap_by_vin: Dict[str, Tuple[str, bool, Optional[float]]] = {}
        self._resumed_vins: set[str] = set()
        self._checked_cooldown_meta_vins: set[str] = set()
        self._pre_drive_until_ms_by_vin: Dict[str, int] = {}
        self._ac_on_since_ms_by_vin: Dict[str, int] = {}
        self._frozen_sts_by_vin: Dict[str, Tuple[int, int]] = {}
        self._boost_until_ms: int = 0

    def latest_sample(self, vin: Optional[str] = None) -> Optional[TelemetrySample]:
        clean = (vin or "").strip()
        if clean:
            return self._last_sample_by_vin.get(clean)
        if len(self._last_sample_by_vin) == 1:
            return next(iter(self._last_sample_by_vin.values()))
        if self._last_sample_by_vin:
            return max(self._last_sample_by_vin.values(), key=lambda s: s.received_at_ms or s.ts_ms)
        return None

    def clear_samples(self) -> None:
        self._last_sample_by_vin.clear()
        self._pre_drive_until_ms_by_vin.clear()
        self._ac_on_since_ms_by_vin.clear()
        self._frozen_sts_by_vin.clear()
        self._boost_until_ms = 0

    def _resolve_parked_idle_schedule(
        self,
        sample: TelemetrySample,
    ) -> Tuple[int, str, str]:
        """根据车机 T-Box 时间戳 (sts) 是否长期冻结判定深度休眠态，阶梯降频减少 ~70% 无效空刷以防云机房出口触发零跑 WAF 风控。"""
        vin = sample.vin
        is_night = is_night_quiet_window(sample.received_at_ms, self.config)
        base_sec = resolve_parked_interval_sec(sample.received_at_ms, self.config)
        base_reason = "NIGHT_QUIET_180S" if is_night else "DAY_IDLE_90S"

        eligible = (
            bool(vin)
            and sample.locked is not False
            and sample.vehicle_state != 1
            and sample.charge_state != 1
            and sample.ac_on is not True
            and not sample.open_doors
            and sample.ts_ms > 0
            and sample.received_at_ms > 0
        )
        if not eligible:
            self._frozen_sts_by_vin.pop(vin, None)
            return base_sec, base_reason, ""

        rec_frozen = self._frozen_sts_by_vin.get(vin)
        if rec_frozen is not None and rec_frozen[0] == sample.ts_ms:
            observed_frozen_ms = max(0, sample.received_at_ms - rec_frozen[1])
            sts_lag_ms = max(0, sample.received_at_ms - sample.ts_ms)
            # 已连续至少两拍确认车机 sts 真实冻结未刷新，取实测冻结时长与 sts 滞后时长较大值（重启后第 2 拍即可恢复深睡阶梯）
            asleep_ms = max(observed_frozen_ms, sts_lag_ms)
        else:
            self._frozen_sts_by_vin[vin] = (sample.ts_ms, sample.received_at_ms)
            asleep_ms = 0

        if asleep_ms >= ULTRA_DEEP_SLEEP_THRESHOLD_MS:
            target = max(base_sec, ULTRA_DEEP_SLEEP_NIGHT_SEC if is_night else ULTRA_DEEP_SLEEP_DAY_SEC)
            rc = "NIGHT_DEEP_SLEEP_900S" if is_night else "DEEP_SLEEP_420S"
            return target, rc, f"sts_frozen={int(asleep_ms // 60_000)}m"
        if asleep_ms >= DEEP_SLEEP_THRESHOLD_MS:
            target = max(base_sec, DEEP_SLEEP_NIGHT_SEC if is_night else DEEP_SLEEP_DAY_SEC)
            rc = "NIGHT_DEEP_SLEEP_600S" if is_night else "DEEP_SLEEP_300S"
            return target, rc, f"sts_frozen={int(asleep_ms // 60_000)}m"
        return base_sec, base_reason, ""

    def _clear_parked_cooldown_snapshot(self, vin: str) -> None:
        self._parked_since_by_vin.pop(vin, None)
        self._parked_end_ts_by_vin.pop(vin, None)
        self._parked_end_soc_by_vin.pop(vin, None)
        self._parked_end_fuel_soc_by_vin.pop(vin, None)
        if vin and vin not in self._checked_cooldown_meta_vins:
            self._checked_cooldown_meta_vins.add(vin)
            try:
                if self.db.get_meta(f"runtime_park_cooldown_{vin}", ""):
                    self.db.set_meta(f"runtime_park_cooldown_{vin}", "")
            except Exception:
                pass

    def _ensure_park_cooldown_resumed(
        self,
        vin: str,
        trip_id: int,
        active_trip: Dict[str, Any],
        last_pt: Optional[Dict[str, Any]],
        sample: TelemetrySample,
        prev_sample: Optional[TelemetrySample],
    ) -> None:
        if not vin or vin in self._parked_since_by_vin:
            return
        max_window_ms = max(2 * 3_600_000, self.config.park_finish_sec * 2000)
        if vin not in self._checked_cooldown_meta_vins:
            self._checked_cooldown_meta_vins.add(vin)
            raw_cd = ""
            try:
                raw_cd = self.db.get_meta(f"runtime_park_cooldown_{vin}", "")
                if raw_cd:
                    self.db.set_meta(f"runtime_park_cooldown_{vin}", "")
            except Exception:
                raw_cd = ""
            if raw_cd:
                try:
                    cd = json.loads(raw_cd)
                    saved_tid = int(cd.get("trip_id") or 0)
                    since_ms = int(cd.get("since_ms") or 0)
                    end_ts_ms = int(cd.get("end_ts_ms") or since_ms)
                    saved_odo = float(cd["mileage_km"]) if cd.get("mileage_km") is not None else None
                    same_spot = (
                        saved_odo is None
                        or sample.mileage_km is None
                        or abs(sample.mileage_km - saved_odo) < 0.2
                    )
                    if (
                        (saved_tid <= 0 or saved_tid == trip_id)
                        and same_spot
                        and since_ms > 0
                        and 0 <= (sample.received_at_ms - since_ms) <= max_window_ms
                    ):
                        self._parked_since_by_vin[vin] = since_ms
                        self._parked_end_ts_by_vin[vin] = end_ts_ms if end_ts_ms > 0 else since_ms
                        self._parked_end_soc_by_vin[vin] = (
                            float(cd["end_soc"]) if cd.get("end_soc") is not None else None
                        )
                        self._parked_end_fuel_soc_by_vin[vin] = (
                            float(cd["end_fuel_soc"]) if cd.get("end_fuel_soc") is not None else None
                        )
                        return
                except Exception:
                    pass

        # 硬崩溃（SIGKILL 未执行 flush_runtime_watches）兜底：
        # 仅当行程至少已产生 >=2 个轨迹点（排除 point_count==1 刚借用发车前 P 挡起点种子点尚未移动 5 米的场景）、
        # 同车位里程一致，且最后已存轨迹点已是明确的 P 挡 0 km/h 停稳点时，自动从该点反推原始停稳快照
        if prev_sample is None and last_pt is not None and int(active_trip.get("point_count") or 0) >= 2:
            pt_gear = str(last_pt.get("gear") or "").strip().upper()
            pt_speed = float(last_pt["speed_kmh"]) if last_pt.get("speed_kmh") is not None else 0.0
            pt_ts = int(last_pt.get("ts_ms") or 0)
            trip_end_odo = float(active_trip["end_mileage"]) if active_trip.get("end_mileage") is not None else None
            same_odo = (
                trip_end_odo is None
                or sample.mileage_km is None
                or abs(sample.mileage_km - trip_end_odo) < 0.2
            )
            if same_odo and pt_gear in {"P", "PARK", "P挡", "0"} and pt_speed <= 0.0 and pt_ts > 0:
                if 0 <= (sample.received_at_ms - pt_ts) <= max_window_ms:
                    self._parked_since_by_vin[vin] = pt_ts
                    self._parked_end_ts_by_vin[vin] = pt_ts
                    self._parked_end_soc_by_vin[vin] = (
                        float(last_pt["soc"])
                        if last_pt.get("soc") is not None
                        else (float(active_trip["end_soc"]) if active_trip.get("end_soc") is not None else None)
                    )
                    self._parked_end_fuel_soc_by_vin[vin] = (
                        float(last_pt["fuel_soc"])
                        if last_pt.get("fuel_soc") is not None
                        else (float(active_trip["end_fuel_soc"]) if active_trip.get("end_fuel_soc") is not None else None)
                    )

    def _ensure_runtime_watches_resumed(
        self,
        vin: str,
        event_ts: int,
        cur_mileage: Optional[float],
        cur_charge_state: Optional[int],
    ) -> None:
        """进程冷启动/重部署后首次收到该 VIN 采样时，一次性恢复停机前暂存或未完结的充电切片与驻车掉电监控（日常轮询 0 额外查库）。"""
        if not vin or vin in self._resumed_vins:
            return
        db_access_ok = True

        # 1. 恢复活跃充电监控（优先从优雅停机快照恢复，硬崩溃时兜底从库内 is_in_progress 充电周期恢复）
        if vin not in self._charge_watch_by_vin:
            restored_cw: Optional[Dict[str, Any]] = None
            raw_cw = ""
            try:
                raw_cw = self.db.get_meta(f"runtime_charge_watch_{vin}", "")
                if raw_cw:
                    self.db.set_meta(f"runtime_charge_watch_{vin}", "")
            except Exception:
                db_access_ok = False
                raw_cw = ""

            if raw_cw:
                try:
                    cw = json.loads(raw_cw)
                    last_ts = int(cw.get("last_sample_ts_ms") or 0)
                    odo = float(cw.get("anchor_mileage_km") or 0.0)
                    if (
                        odo > 0.0
                        and 0 <= (event_ts - last_ts) <= 24 * 3_600_000
                        and (cur_mileage is None or cur_mileage <= 0.0 or abs(cur_mileage - odo) <= 0.8)
                    ):
                        raw_b = cw.get("slice_buckets") or {}
                        buckets: Dict[int, List[float]] = {}
                        for k_str, v_arr in raw_b.items():
                            if isinstance(v_arr, list) and len(v_arr) == 3:
                                buckets[int(k_str)] = [float(v_arr[0]), float(v_arr[1]), float(v_arr[2])]
                        cw["slice_buckets"] = buckets
                        restored_cw = cw
                except Exception:
                    restored_cw = None

            if restored_cw is None:
                try:
                    ledger = self.db.get_charge_ledger(vin, max_cycles=1)
                    anchor = ledger.get("anchor")
                    cycles = ledger.get("cycles") or []
                    top_c = cycles[0] if cycles else None
                    if top_c and (top_c.get("is_in_progress") or (anchor and anchor.get("is_in_progress"))):
                        c_end = int(top_c.get("end_time_ms") or 0)
                        odo_val = top_c.get("anchor_odometer_km") or (anchor.get("anchor_mileage_km") if anchor else None)
                        if (
                            odo_val is not None
                            and float(odo_val) > 0.0
                            and 0 <= (event_ts - c_end) <= 18 * 3_600_000
                            and (cur_mileage is None or cur_mileage <= 0.0 or abs(cur_mileage - float(odo_val)) <= 0.8)
                        ):
                            buckets = {}
                            for sl in top_c.get("energy_slices") or []:
                                s_ms, e_ms, kwh = int(sl["s"]), int(sl["e"]), float(sl["kwh"])
                                b_key = (s_ms // CHARGE_SLICE_BUCKET_MS) * CHARGE_SLICE_BUCKET_MS
                                prev_b = buckets.get(b_key)
                                if prev_b is None:
                                    buckets[b_key] = [float(s_ms), float(e_ms), kwh]
                                else:
                                    prev_b[0] = min(prev_b[0], float(s_ms))
                                    prev_b[1] = max(prev_b[1], float(e_ms))
                                    prev_b[2] += kwh
                            s_soc = float(top_c["start_soc"]) if top_c.get("start_soc") is not None else float(top_c.get("end_soc") or 0.0)
                            e_soc = float(top_c["end_soc"]) if top_c.get("end_soc") is not None else s_soc
                            restored_cw = {
                                "anchor_mileage_km": float(odo_val),
                                "start_ts_ms": int(top_c["start_time_ms"]),
                                "last_end_ts_ms": c_end,
                                "start_soc": s_soc,
                                "max_soc": e_soc,
                                "is_fast_charge": bool(top_c.get("is_fast_charge")),
                                "in_progress": True,
                                "last_persisted_soc": e_soc,
                                "last_persisted_state": 1,
                                "last_sample_ts_ms": c_end,
                                "last_sample_state": 1,
                                "last_sample_power_kw": None,
                                "last_sample_soc": e_soc,
                                "slice_buckets": buckets,
                            }
                except Exception:
                    db_access_ok = False
                    restored_cw = None

            if restored_cw is not None:
                self._charge_watch_by_vin[vin] = restored_cw

        # 2. 恢复长时锁车驻车掉电与哨兵监控快照
        if vin not in self._parked_watch_by_vin:
            raw_pw = ""
            try:
                raw_pw = self.db.get_meta(f"runtime_parked_watch_{vin}", "")
                if raw_pw:
                    self.db.set_meta(f"runtime_parked_watch_{vin}", "")
            except Exception:
                db_access_ok = False
                raw_pw = ""

            if raw_pw:
                try:
                    pw = json.loads(raw_pw)
                    last_ts = int(pw.get("last_ts_ms") or 0)
                    odo_prev = pw.get("odometer_km")
                    if (
                        last_ts > 0
                        and 0 <= (event_ts - last_ts) <= 72 * 3_600_000
                        and (
                            odo_prev is None
                            or cur_mileage is None
                            or cur_mileage <= 0.0
                            or abs(cur_mileage - float(odo_prev)) <= 0.8
                        )
                    ):
                        self._parked_watch_by_vin[vin] = pw
                except Exception:
                    pass
            elif cur_charge_state not in (1, 2, 4, 6):
                # 蓝绿热部署或硬崩溃重启兜底：旧容器尚未停机刷盘时，自动从上一趟已完结行程终点（或最近停充终点）无缝恢复驻车起点
                try:
                    fallback_pw = self.db.get_latest_parked_baseline_from_trips(
                        vin=vin,
                        event_ts_ms=event_ts,
                        cur_mileage=cur_mileage,
                    )
                    if fallback_pw is not None:
                        self._parked_watch_by_vin[vin] = fallback_pw
                except Exception:
                    db_access_ok = False

        if db_access_ok:
            self._resumed_vins.add(vin)

    def flush_runtime_watches(self) -> None:
        """收到 SIGTERM / 停机重启前，将内存中尚未刷盘的充电切片与驻车掉电状态无损持久化，防止容器重部署丢失半途数据。"""
        for vin, watch in list(self._charge_watch_by_vin.items()):
            try:
                serializable = dict(watch)
                raw_b = watch.get("slice_buckets") or {}
                serializable["slice_buckets"] = {str(k): list(v) for k, v in raw_b.items()}
                self.db.set_meta(f"runtime_charge_watch_{vin}", json.dumps(serializable, separators=(",", ":")))

                slices_out = export_energy_slices(raw_b)
                measured_sum = round(sum(float(x["kwh"]) for x in slices_out), 2)
                soc_gain = max(0.0, float(watch.get("max_soc") or 0.0) - float(watch.get("start_soc") or 0.0))
                prev_s = self._last_sample_by_vin.get(vin)
                custom_cap = self.db.get_cached_battery_capacity_kwh(vin)
                cap = (
                    custom_cap
                    if (custom_cap is not None and 10.0 <= custom_cap <= 200.0)
                    else estimate_battery_capacity_kwh(
                        prev_s.car_type if prev_s else "",
                        has_fuel=(prev_s.fuel_soc is not None if prev_s else False),
                    )
                )
                eff = 0.94 if bool(watch.get("is_fast_charge")) else 0.92
                est_kwh = round(((soc_gain / 100.0) * cap) / eff, 2) if soc_gain > 0.0 else 0.0
                if est_kwh <= 0.0 and measured_sum >= 0.5:
                    est_kwh = measured_sum
                already_persisted = float(watch.get("last_persisted_soc") or -1.0) >= 0.0
                if already_persisted or est_kwh >= 1.5:
                    in_prog = bool(watch.get("in_progress"))
                    s_soc = float(watch["start_soc"]) if soc_gain >= 0.5 else None
                    e_soc = float(watch["max_soc"])
                    anchor_payload = {
                        "anchor_mileage_km": float(watch["anchor_mileage_km"]),
                        "charge_start_ms": int(watch["start_ts_ms"]),
                        "charge_end_ms": int(watch["last_end_ts_ms"]),
                        "start_soc": s_soc,
                        "charged_to_soc": e_soc,
                        "charged_energy_kwh": max(est_kwh, measured_sum) if max(est_kwh, measured_sum) >= 1.5 else None,
                        "is_approximate": False,
                        "is_in_progress": in_prog,
                    }
                    cycle_item: Dict[str, Any] = {
                        "start_time_ms": int(watch["start_ts_ms"]),
                        "end_time_ms": int(watch["last_end_ts_ms"]),
                        "is_fast_charge": bool(watch["is_fast_charge"]),
                        "energy_kwh": max(est_kwh, measured_sum, 0.1),
                        "energy_estimated": True,
                        "start_soc": s_soc,
                        "end_soc": e_soc,
                        "soc_estimated": in_prog,
                        "anchor_odometer_km": float(watch["anchor_mileage_km"]),
                        "is_in_progress": in_prog,
                    }
                    if slices_out:
                        cycle_item["energy_slices"] = slices_out
                    self.db.sync_charge_ledger(
                        vin=vin,
                        anchor=anchor_payload,
                        cycles=[cycle_item] if max(est_kwh, measured_sum) >= 1.5 else None,
                    )
            except Exception:
                pass

        for vin, pwatch in list(self._parked_watch_by_vin.items()):
            try:
                self.db.set_meta(f"runtime_parked_watch_{vin}", json.dumps(pwatch, separators=(",", ":")))
            except Exception:
                pass

        for vin, p_since in list(self._parked_since_by_vin.items()):
            try:
                active = self.db.get_active_trip(vin)
                cd_payload = {
                    "trip_id": int(active["id"]) if active else 0,
                    "since_ms": int(p_since),
                    "end_ts_ms": int(self._parked_end_ts_by_vin.get(vin) or p_since),
                    "end_soc": self._parked_end_soc_by_vin.get(vin),
                    "end_fuel_soc": self._parked_end_fuel_soc_by_vin.get(vin),
                    "mileage_km": active.get("end_mileage") if active else None,
                }
                self.db.set_meta(f"runtime_park_cooldown_{vin}", json.dumps(cd_payload, separators=(",", ":")))
            except Exception:
                pass

    def activate_boost(self, duration_sec: Optional[int] = None, now_epoch_ms: Optional[int] = None) -> int:
        dur = self.config.boost_duration_sec if duration_sec is None else max(60, min(600, int(duration_sec)))
        cur_ms = now_ms() if now_epoch_ms is None else int(now_epoch_ms)
        target = cur_ms + dur * 1000
        if target > self._boost_until_ms:
            self._boost_until_ms = target
        return self._boost_until_ms

    def is_boost_active(self, now_epoch_ms: Optional[int] = None) -> bool:
        cur_ms = now_ms() if now_epoch_ms is None else int(now_epoch_ms)
        return self._boost_until_ms > cur_ms

    def boost_remaining_sec(self, now_epoch_ms: Optional[int] = None) -> int:
        cur_ms = now_ms() if now_epoch_ms is None else int(now_epoch_ms)
        remain_ms = self._boost_until_ms - cur_ms
        return max(0, int(round(remain_ms / 1000.0))) if remain_ms > 0 else 0

    def _compute_distance_km(
        self,
        trip: Dict[str, Any],
        last_pt: Optional[Dict[str, Any]],
        sample: TelemetrySample,
        record_gps_step: bool = True,
    ) -> float:
        tid = int(trip.get("id") or 0)
        if tid > 0 and tid not in self._gps_dist_by_trip_id:
            self._gps_dist_by_trip_id[tid] = self.db.compute_gps_track_distance_km(
                tid, max_jump_km=self.config.max_jump_km
            )
        gps_dist = self._gps_dist_by_trip_id.get(tid, float(trip.get("distance_km") or 0.0))
        if record_gps_step and last_pt and sample.lat is not None and sample.lon is not None:
            step = haversine_km(
                float(last_pt["lat"]),
                float(last_pt["lon"]),
                sample.lat,
                sample.lon,
            )
            if 0.0 <= step <= self.config.max_jump_km:
                gps_dist = round(gps_dist + step, 4)
                if tid > 0:
                    self._gps_dist_by_trip_id[tid] = gps_dist

        start_mileage = trip.get("start_mileage")
        if start_mileage is not None and sample.mileage_km is not None:
            delta = sample.mileage_km - float(start_mileage)
            if 0.0 <= delta <= 3000.0:
                # 零跑 1318 总里程表为 1km 整数精度：当未跨过整数进位点（delta == 0）且存在合理 GPS 轨迹位移时，采用 GPS 实测距离防吞单
                if delta < 0.05 and 0.05 <= gps_dist <= 1.35:
                    return round(gps_dist, 3)
                return round(delta, 3)

        return round(gps_dist, 3)

    def _valid_for_trip_detailed(
        self,
        last_pt: Optional[Dict[str, Any]],
        sample: TelemetrySample,
    ) -> Tuple[bool, float, str, str]:
        """校验新点是否可追加到当前行程，返回 (是否有效, 距上一点位移米, 诊断原因码, 诊断备注)。"""
        if sample.lat is None or sample.lon is None:
            return False, 0.0, "NO_GPS_COORD", "lat_lon_missing_or_zero"
        if last_pt is None:
            return True, 0.0, "FIRST_PT", ""
        prev_lat = float(last_pt["lat"])
        prev_lon = float(last_pt["lon"])
        prev_ts = int(last_pt["ts_ms"])
        if sample.ts_ms < prev_ts:
            return False, 0.0, "STS_BACKWARD", f"sts_back={(prev_ts - sample.ts_ms) // 1000}s"
        dist_km = haversine_km(prev_lat, prev_lon, sample.lat, sample.lon)
        elapsed_ms = sample.ts_ms - prev_ts
        if 0 <= elapsed_ms <= self.config.max_jump_window_ms and dist_km > self.config.max_jump_km:
            return False, 0.0, "JUMP_MAX_DIST", f"jump={dist_km:.1f}km"
        if elapsed_ms >= 1000:
            implied_speed = dist_km / (elapsed_ms / 3_600_000.0)
            if implied_speed > self.config.max_plausible_speed_kmh and dist_km > 0.3:
                return False, 0.0, "JUMP_HIGH_SPEED", f"implied={implied_speed:.0f}km/h,dist={dist_km:.2f}km"
        return True, dist_km * 1000.0, "VALID", ""

    def _valid_for_trip(
        self,
        last_pt: Optional[Dict[str, Any]],
        sample: TelemetrySample,
    ) -> Tuple[bool, float]:
        """校验新点是否可追加到当前行程，返回 (是否有效, 距上一点位移米)。"""
        valid, dist_m, _, _ = self._valid_for_trip_detailed(last_pt, sample)
        return valid, dist_m

    def process_sample(self, sample: TelemetrySample) -> Dict[str, Any]:
        """处理单次车况样本，返回本次处理结果与建议下次轮询间隔（秒）。"""
        vin = sample.vin
        prev_sample = self._last_sample_by_vin.get(vin)
        active_trip = self.db.get_active_trip(vin)
        event_res_ts = sample.received_at_ms if sample.received_at_ms > 0 else sample.ts_ms

        mileage_moved = (
            prev_sample is not None
            and prev_sample.mileage_km is not None
            and sample.mileage_km is not None
            and (sample.mileage_km - prev_sample.mileage_km) >= 0.1
        )
        explicitly_parked = (not sample.is_driving) and (sample.gear in {"P", "PARK", "P挡", "0"})
        effective_driving = sample.is_driving or (mileage_moved and not explicitly_parked)

        point_recorded = False
        trip_id: Optional[int] = int(active_trip["id"]) if active_trip else None
        action = "parked_idle"
        reason_code = "DAY_IDLE_90S"
        diag_dist_m: Optional[float] = None
        diag_note = ""

        if effective_driving:
            self._clear_parked_cooldown_snapshot(vin)
            self._pre_drive_until_ms_by_vin.pop(vin, None)
            self._ac_on_since_ms_by_vin.pop(vin, None)
            self._boost_until_ms = 0

            if active_trip is None:
                # 优先借用紧邻的上一驻车有效点作为行程起跑点（保留精准车位坐标、起点里程与电量），
                # 兼容夜间超深休眠（900s ± 抖动）或用户自定义长夜间间隔下的刷卡盲开起步，
                # 若车辆此前长时休眠导致 prev_sample.ts_ms（车机 sts）远早于本次起步时刻，
                # 则将起跑点时间戳校准至本次起步附近，严禁把昨晚休眠时间当成本趟出发时刻。
                effective_seed_max_age_ms = max(
                    self.config.start_point_max_age_ms,
                    int(max(self.config.night_parked_interval_sec, ULTRA_DEEP_SLEEP_NIGHT_SEC) * 1.45 * 1000),
                )
                seed_sample: Optional[TelemetrySample] = None
                if (
                    prev_sample is not None
                    and prev_sample.lat is not None
                    and prev_sample.lon is not None
                ):
                    prev_age_ms = sample.received_at_ms - prev_sample.received_at_ms
                    same_parked_mileage = (
                        prev_sample.mileage_km is None
                        or sample.mileage_km is None
                        or 0.0 <= (sample.mileage_km - prev_sample.mileage_km) <= 2.0
                    )
                    within_seed_window = (
                        0 <= prev_age_ms <= self.config.start_point_max_age_ms
                        or (0 <= prev_age_ms <= effective_seed_max_age_ms and same_parked_mileage)
                    )
                    if within_seed_window and (
                        sample.lat is None
                        or sample.lon is None
                        or not is_location_jump(
                            prev_sample.lat,
                            prev_sample.lon,
                            prev_sample.received_at_ms,
                            sample.lat,
                            sample.lon,
                            sample.received_at_ms,
                            self.config,
                        )
                    ):
                        ts_gap = sample.ts_ms - prev_sample.ts_ms
                        if 0 <= ts_gap <= self.config.start_ts_max_gap_ms:
                            seed_sample = prev_sample
                        else:
                            poll_gap_ms = max(
                                1_000,
                                min(
                                    sample.received_at_ms - prev_sample.received_at_ms,
                                    self.config.start_ts_max_gap_ms,
                                ),
                            )
                            moved_km = (
                                haversine_km(prev_sample.lat, prev_sample.lon, sample.lat, sample.lon)
                                if (sample.lat is not None and sample.lon is not None)
                                else 0.0
                            )
                            if moved_km > 0.05:
                                est_drive_ms = int((moved_km / 25.0) * 3_600_000)
                                offset_ms = max(5_000, min(est_drive_ms, poll_gap_ms))
                            else:
                                offset_ms = 1_000
                            seed_sample = replace(prev_sample, ts_ms=max(0, sample.ts_ms - offset_ms))

                start_ref = seed_sample or sample
                eff_start_mileage = start_ref.mileage_km
                eff_start_soc = start_ref.soc
                eff_start_fuel_soc = start_ref.fuel_soc
                # 地库无 GPS（prev_sample.lat is None）或早晨首次出车距上次夜间巡检略超 15 分钟时，
                # 只要上一驻车样本在合理休眠周期内、里程连续且期间未补能，仍继承驻车基线的真实起点里程与起点电量，
                # 避免把驶出地库爬坡后的已掉电读数错当成 start_soc 导致 1km 级短途耗电归零。
                effective_baseline_max_age_ms = max(30 * 60 * 1000, effective_seed_max_age_ms)
                if (
                    seed_sample is None
                    and prev_sample is not None
                    and not prev_sample.is_driving
                    and 0 <= (sample.received_at_ms - prev_sample.received_at_ms) <= effective_baseline_max_age_ms
                    and prev_sample.mileage_km is not None
                    and (
                        sample.mileage_km is None
                        or 0.0 <= (sample.mileage_km - prev_sample.mileage_km) <= 2.0
                    )
                ):
                    eff_start_mileage = prev_sample.mileage_km
                    if prev_sample.soc is not None and (
                        sample.soc is None or 0.0 <= (prev_sample.soc - sample.soc) <= 3.0
                    ):
                        eff_start_soc = prev_sample.soc
                    if prev_sample.fuel_soc is not None and (
                        sample.fuel_soc is None or 0.0 <= (prev_sample.fuel_soc - sample.fuel_soc) <= 3.0
                    ):
                        eff_start_fuel_soc = prev_sample.fuel_soc

                trip_id = self.db.create_trip(
                    vin=vin,
                    start_time_ms=start_ref.ts_ms,
                    start_lat=start_ref.lat,
                    start_lon=start_ref.lon,
                    start_mileage=eff_start_mileage,
                    start_soc=eff_start_soc,
                    initial_point=start_ref if (start_ref.lat is not None and start_ref.lon is not None) else None,
                    start_fuel_soc=eff_start_fuel_soc,
                )
                active_trip = self.db.get_active_trip(vin)
                point_recorded = start_ref.lat is not None and start_ref.lon is not None
                action = "trip_started"
                reason_code = "SEED_AND_START" if seed_sample is not None else (
                    "START_NO_GPS" if not point_recorded else "START_DIRECT"
                )

                if seed_sample is None and active_trip is not None:
                    init_dist = self._compute_distance_km(active_trip, None, sample, record_gps_step=False)
                    self.db.update_active_trip_telemetry(
                        trip_id=trip_id,
                        vin=vin,
                        end_mileage=sample.mileage_km,
                        end_soc=sample.soc,
                        distance_km=init_dist if init_dist > 0.0 else None,
                        end_fuel_soc=sample.fuel_soc,
                    )

                # 如果起跑点来自 prev_sample，则继续尝试写入本次 sample
                if seed_sample is not None and active_trip is not None:
                    last_pt = self.db.get_last_point(trip_id)
                    valid, dist_m, inv_code, inv_note = self._valid_for_trip_detailed(last_pt, sample)
                    diag_dist_m = dist_m
                    if not valid and inv_note:
                        diag_note = f"cur_pt={inv_code}({inv_note})"
                    if valid and (last_pt is None or dist_m >= self.config.min_move_meters):
                        dist_km = self._compute_distance_km(active_trip, last_pt, sample)
                        self.db.append_point(trip_id, sample, distance_km=dist_km)
                        point_recorded = True

                if point_recorded:
                    try:
                        self.db.auto_inherit_known_trip_locations(vin=vin)
                    except Exception:
                        pass
            else:
                assert trip_id is not None
                last_pt = self.db.get_last_point(trip_id)
                was_first_gps_point = last_pt is None
                valid, dist_m, inv_code, inv_note = self._valid_for_trip_detailed(last_pt, sample)
                diag_dist_m = dist_m
                if valid:
                    should_append = False
                    append_reason = "OK_APPENDED"
                    if last_pt is None:
                        should_append = True
                        append_reason = "FIRST_GPS_PT"
                    elif dist_m >= self.config.min_move_meters:
                        should_append = True
                        append_reason = "OK_APPENDED"
                    elif sample.ts_ms - int(last_pt["ts_ms"]) >= self.config.stationary_heartbeat_ms:
                        should_append = True
                        append_reason = "HEARTBEAT_60S"

                    if should_append:
                        dist_km = self._compute_distance_km(active_trip, last_pt, sample)
                        self.db.append_point(trip_id, sample, distance_km=dist_km)
                        point_recorded = True
                        action = "point_recorded"
                        reason_code = append_reason
                        if was_first_gps_point:
                            try:
                                self.db.auto_inherit_known_trip_locations(vin=vin)
                            except Exception:
                                pass
                    else:
                        action = "driving_dedup"
                        reason_code = "DEDUP_LT_5M"
                else:
                    action = "driving_invalid_coord"
                    reason_code = inv_code
                    diag_note = inv_note

            next_interval = self.config.driving_interval_sec
        else:
            # 非行车态：维护解锁、车门与远程空调预热状态
            just_unlocked = (
                prev_sample is not None
                and prev_sample.locked is True
                and sample.locked is False
            )
            if just_unlocked:
                self._pre_drive_until_ms_by_vin[vin] = max(
                    self._pre_drive_until_ms_by_vin.get(vin, 0),
                    event_res_ts + self.config.boost_duration_sec * 1000,
                )
            elif sample.locked is True:
                self._pre_drive_until_ms_by_vin.pop(vin, None)

            if sample.ac_on is True and sample.charge_state != 1:
                ac_since_ms = self._ac_on_since_ms_by_vin.setdefault(vin, event_res_ts)
            else:
                self._ac_on_since_ms_by_vin.pop(vin, None)
                ac_since_ms = 0

            if active_trip is not None:
                assert trip_id is not None
                last_pt = self.db.get_last_point(trip_id)
                valid, dist_m, _, _ = self._valid_for_trip_detailed(last_pt, sample)
                diag_dist_m = dist_m
                self._ensure_park_cooldown_resumed(vin, trip_id, active_trip, last_pt, sample, prev_sample)
                parked_since = self._parked_since_by_vin.get(vin)
                is_stopped_speed = sample.speed_kmh is None or sample.speed_kmh <= 0.0
                last_activity_ts = (
                    int(last_pt["ts_ms"])
                    if last_pt is not None
                    else int(active_trip.get("start_time_ms") or 0)
                )
                # 服务重启兜底：重启后内存无前序样本（prev_sample is None），若遗留 active 行程已无明显新位移且距离最后轨迹点超时，直接按原最后活动时刻结单
                stale_after_restart = (
                    prev_sample is None
                    and parked_since is None
                    and dist_m < self.config.min_move_meters
                    and last_activity_ts > 0
                    and (sample.received_at_ms - last_activity_ts) >= self.config.park_finish_sec * 1000
                )
                # 首次挂入 P 挡停稳收尾补点：倒车入库最后 1~2 米停稳时位移可能不足 5 米，
                # 只要非重启过期补单、上一已存点仍处于运动态（车速 > 0 或在 D/R 行车挡）且当前已明确挂 P 挡静止，豁免 5 米门槛补写 1 个 0 km/h 终点驻车点；
                # 补写该点后 last_pt 即变为 P 挡 0 km/h，后续冷却期静止轮询自动保持去重不再重复写点。
                last_pt_was_moving = (
                    last_pt is not None
                    and (
                        (last_pt.get("speed_kmh") is not None and float(last_pt["speed_kmh"]) > 0.0)
                        or str(last_pt.get("gear") or "").strip().upper() in DRIVING_GEARS
                    )
                )
                is_final_park_stop_point = (
                    not stale_after_restart
                    and explicitly_parked
                    and is_stopped_speed
                    and last_pt_was_moving
                    and last_pt is not None
                    and sample.ts_ms > int(last_pt["ts_ms"])
                )
                charging_started_parked = (
                    is_stopped_speed
                    and sample.charge_state in (1, 2, 4, 5, 6)
                )
                prior_trip_end_soc: Optional[float] = (
                    float(active_trip["end_soc"])
                    if active_trip.get("end_soc") is not None
                    else (
                        float(last_pt["soc"])
                        if (last_pt is not None and last_pt.get("soc") is not None)
                        else None
                    )
                )
                prior_trip_end_fuel_soc: Optional[float] = (
                    float(active_trip["end_fuel_soc"])
                    if active_trip.get("end_fuel_soc") is not None
                    else None
                )
                updated_dist: Optional[float] = None
                # 严防 30 分钟 P 挡静止等待期间 GPS 静态多径漂移（>= 5m）穿透写点：
                # 一旦明确挂入 P 挡且车速为 0，仅允许写入无前序点的首点或首次停稳收尾点（is_final_park_stop_point），后续静止漂移严格丢弃
                allow_non_driving_point = (
                    (last_pt is None or is_final_park_stop_point)
                    if (explicitly_parked and is_stopped_speed)
                    else (last_pt is None or dist_m >= self.config.min_move_meters)
                )
                if valid and allow_non_driving_point:
                    updated_dist = self._compute_distance_km(active_trip, last_pt, sample)
                    point_sample = sample
                    if (
                        charging_started_parked
                        and prior_trip_end_soc is not None
                        and sample.soc is not None
                        and sample.soc > prior_trip_end_soc
                    ):
                        point_sample = replace(sample, soc=prior_trip_end_soc)
                    self.db.append_point(trip_id, point_sample, distance_km=updated_dist)
                    point_recorded = True

                # 结单安全锁：
                # 1. 挂 P 挡 + 车速为 0 + 整车已下电（1944 == 0）直接判定停稳结单（15s 内秒出轨迹）；
                # 2. 车速为 0 + 已进入插枪/充电态（charge_state in 1,2,4,5,6）直接按插枪前电量结单，防止快充倒灌；
                # 3. 挂 P 挡但整车仍通电且未插枪（如离车供电去洗手间/服务区简餐/接人），保留 1800s（30 分钟）防拆单缓冲期，
                #    同时在首次挂 P 挡停稳第 0 秒记录到达快照（时间 + 电量 + 油量），若超时或后续下电未续驶，按第 0 秒快照干净结单。
                powered_off_parked = (
                    explicitly_parked
                    and is_stopped_speed
                    and sample.vehicle_state == 0
                )
                cooldown_elapsed = (
                    parked_since is not None
                    and (sample.received_at_ms - parked_since) >= self.config.park_finish_sec * 1000
                )
                if powered_off_parked or charging_started_parked or cooldown_elapsed or stale_after_restart:
                    final_dist = (
                        updated_dist
                        if updated_dist is not None
                        else self._compute_distance_km(active_trip, last_pt, sample, record_gps_step=False)
                    )
                    if point_recorded and parked_since is None:
                        parked_end_ts = sample.ts_ms
                    elif self._parked_end_ts_by_vin.get(vin):
                        parked_end_ts = self._parked_end_ts_by_vin[vin]
                    elif stale_after_restart and last_activity_ts > 0:
                        parked_end_ts = last_activity_ts
                    else:
                        parked_end_ts = sample.ts_ms

                    snap_soc = self._parked_end_soc_by_vin.get(vin)
                    if snap_soc is not None:
                        settled_end_soc: Optional[float] = snap_soc
                    elif charging_started_parked and prior_trip_end_soc is not None:
                        settled_end_soc = (
                            min(prior_trip_end_soc, float(sample.soc))
                            if sample.soc is not None
                            else prior_trip_end_soc
                        )
                    elif stale_after_restart and prior_trip_end_soc is not None:
                        settled_end_soc = prior_trip_end_soc
                    else:
                        settled_end_soc = sample.soc

                    snap_fuel_soc = self._parked_end_fuel_soc_by_vin.get(vin)
                    stationary_refueled = (
                        not stale_after_restart
                        and sample.fuel_soc is not None
                        and snap_fuel_soc is not None
                        and (sample.fuel_soc - snap_fuel_soc) >= 3.0
                    )
                    if stationary_refueled:
                        settled_end_fuel_soc: Optional[float] = sample.fuel_soc
                    elif snap_fuel_soc is not None:
                        settled_end_fuel_soc = snap_fuel_soc
                    elif stale_after_restart and prior_trip_end_fuel_soc is not None:
                        settled_end_fuel_soc = prior_trip_end_fuel_soc
                    else:
                        settled_end_fuel_soc = sample.fuel_soc

                    self.db.complete_trip(
                        trip_id=trip_id,
                        end_time_ms=parked_end_ts,
                        end_mileage=sample.mileage_km,
                        end_soc=settled_end_soc,
                        distance_km=final_dist,
                        end_fuel_soc=settled_end_fuel_soc,
                    )
                    try:
                        self.db.auto_inherit_known_trip_locations(vin=vin)
                    except Exception:
                        pass
                    # 若在 30 分钟通电驻车等待期内未续驶且产生了原地空调掉电，将这段高压驻车耗电无缝衔接到驻车监控基线（标记 powered_on_load 免受 4 小时静置门槛误丢弃）
                    if (
                        parked_since is not None
                        and not charging_started_parked
                        and sample.charge_state not in (1, 2, 4, 5, 6)
                        and settled_end_soc is not None
                        and sample.soc is not None
                        and settled_end_soc > sample.soc
                    ):
                        self._parked_watch_by_vin[vin] = {
                            "start_ts_ms": parked_since,
                            "last_ts_ms": parked_since,
                            "last_flushed_ms": parked_since,
                            "start_soc": settled_end_soc,
                            "last_soc": settled_end_soc,
                            "odometer_km": sample.mileage_km,
                            "sentry_on_ms": 0,
                            "sentry_total_ms": 0,
                            "last_sentry_state": sample.sentry_mode,
                            "last_sentry_ts_ms": parked_since if sample.sentry_mode is not None else 0,
                            "sentry_samples_total": 1 if sample.sentry_mode is not None else 0,
                            "sentry_samples_on": 1 if sample.sentry_mode is True else 0,
                            "min_temp_c": sample.min_battery_temp_c,
                            "powered_on_load": True,
                        }
                    self._gps_dist_by_trip_id.pop(trip_id, None)
                    self._clear_parked_cooldown_snapshot(vin)
                    action = "trip_completed"
                    reason_code = (
                        "FINISH_CHARGING"
                        if charging_started_parked
                        else (
                            "FINISH_POWER_OFF"
                            if powered_off_parked
                            else ("FINISH_RESTART_STALE" if stale_after_restart else "FINISH_TIMEOUT_30M")
                        )
                    )
                    next_interval = (
                        self.config.charging_interval_sec
                        if sample.charge_state == 1
                        else (
                            self.config.standby_interval_sec
                            if sample.vehicle_state == 1
                            else resolve_parked_interval_sec(sample.received_at_ms, self.config)
                        )
                    )
                else:
                    if parked_since is None:
                        self._parked_since_by_vin[vin] = sample.received_at_ms
                        self._parked_end_ts_by_vin[vin] = sample.ts_ms
                        self._parked_end_soc_by_vin[vin] = sample.soc
                        self._parked_end_fuel_soc_by_vin[vin] = sample.fuel_soc
                    snap_soc_cur = self._parked_end_soc_by_vin.get(vin)
                    snap_fuel_cur = self._parked_end_fuel_soc_by_vin.get(vin)
                    effective_cool_soc = snap_soc_cur if snap_soc_cur is not None else sample.soc
                    effective_cool_fuel = (
                        sample.fuel_soc
                        if (
                            sample.fuel_soc is not None
                            and snap_fuel_cur is not None
                            and (sample.fuel_soc - snap_fuel_cur) >= 3.0
                        )
                        else (snap_fuel_cur if snap_fuel_cur is not None else sample.fuel_soc)
                    )
                    if not point_recorded:
                        cooldown_dist = self._compute_distance_km(active_trip, last_pt, sample, record_gps_step=False)
                        self.db.update_active_trip_telemetry(
                            trip_id=trip_id,
                            vin=vin,
                            end_mileage=sample.mileage_km,
                            end_soc=effective_cool_soc,
                            distance_km=cooldown_dist,
                            end_fuel_soc=effective_cool_fuel,
                        )
                    action = "park_cooldown"
                    if point_recorded and is_final_park_stop_point:
                        reason_code = "FINAL_PARK_STOP"
                    elif valid and explicitly_parked and is_stopped_speed and dist_m >= self.config.min_move_meters:
                        reason_code = "PARK_DRIFT_FILTERED"
                        diag_note = f"drift={dist_m:.1f}m"
                    else:
                        reason_code = "COOLDOWN_WAIT"
                    next_interval = self.config.standby_interval_sec
            else:
                self._clear_parked_cooldown_snapshot(vin)
                doors_open = bool(sample.open_doors)
                unlock_latch_active = self._pre_drive_until_ms_by_vin.get(vin, 0) > event_res_ts
                ac_preheat_active = (
                    sample.ac_on is True
                    and sample.charge_state != 1
                    and ac_since_ms > 0
                    and 0 <= (event_res_ts - ac_since_ms) <= self.config.ac_pre_drive_max_ms
                )
                if just_unlocked or doors_open or ac_preheat_active or unlock_latch_active:
                    action = "pre_drive_ready"
                    next_interval = self.config.pre_drive_interval_sec
                    if doors_open:
                        reason_code = "PRE_DRIVE_DOOR_OPEN"
                        diag_note = "doors=" + ",".join(sample.open_doors[:4])
                    elif ac_preheat_active:
                        reason_code = "PRE_DRIVE_AC_ON"
                        if sample.ac_target_temp_c is not None:
                            diag_note = f"ac_target={sample.ac_target_temp_c:.1f}C"
                    else:
                        reason_code = "PRE_DRIVE_UNLOCK"
                elif self.is_boost_active(sample.received_at_ms):
                    action = "parked_boost"
                    reason_code = "BOOST_ACTIVE"
                    next_interval = self.config.standby_interval_sec
                elif sample.charge_state == 1:
                    action = "charging_active"
                    reason_code = "CHARGING_90S"
                    next_interval = self.config.charging_interval_sec
                elif sample.vehicle_state == 1:
                    action = "standby_ready"
                    reason_code = "HV_STANDBY_30S"
                    next_interval = self.config.standby_interval_sec
                else:
                    action = "parked_idle"
                    next_interval, reason_code, sleep_note = self._resolve_parked_idle_schedule(sample)
                    if sleep_note and not diag_note:
                        diag_note = sleep_note

        if action != "parked_idle":
            self._frozen_sts_by_vin.pop(vin, None)

        self._ensure_runtime_watches_resumed(vin, event_res_ts, sample.mileage_km, sample.charge_state)
        self._observe_charge_sample(sample, prev_sample, effective_driving)
        self._observe_parked_drain(sample, effective_driving, active_trip_present=(action in ("trip_started", "point_recorded", "driving_dedup", "driving_invalid_coord", "park_cooldown")))
        self._observe_daily_health_snapshot(sample, effective_driving)
        self._last_sample_by_vin[vin] = sample
        return {
            "action": action,
            "reason_code": reason_code,
            "dist_prev_m": round(diag_dist_m, 1) if diag_dist_m is not None else None,
            "diag_note": diag_note,
            "trip_id": trip_id,
            "point_recorded": point_recorded,
            "is_driving": effective_driving,
            "has_location": sample.lat is not None and sample.lon is not None,
            "gear": sample.gear,
            "speed_kmh": sample.speed_kmh,
            "soc": sample.soc,
            "ts_ms": sample.ts_ms,
            "boost_active": self.is_boost_active(sample.received_at_ms),
            "next_interval_sec": next_interval,
        }

    def _observe_charge_sample(
        self,
        sample: TelemetrySample,
        prev_sample: Optional[TelemetrySample],
        effective_driving: bool,
    ) -> None:
        """在现有轮询中顺带捕获充电总里程锚点与起止 SOC（普通驻车休眠 0 数据库访问，零坐标落库）。"""
        if sample.soc is None or not (0.0 <= sample.soc <= 100.0):
            return

        vin = sample.vin
        watch = self._charge_watch_by_vin.get(vin)
        eff_mileage: Optional[float] = (
            sample.mileage_km
            if (sample.mileage_km is not None and sample.mileage_km > 0.0)
            else (
                float(watch["anchor_mileage_km"])
                if watch is not None
                else (
                    prev_sample.mileage_km
                    if (
                        prev_sample is not None
                        and not prev_sample.is_driving
                        and prev_sample.mileage_km is not None
                        and prev_sample.mileage_km > 0.0
                    )
                    else None
                )
            )
        )
        if eff_mileage is None or eff_mileage <= 0.0:
            return

        event_ts = sample.received_at_ms if sample.received_at_ms > 0 else sample.ts_ms
        is_charging_or_completed = (not effective_driving) and (sample.charge_state in (1, 2))

        def _resolve_battery_cap() -> float:
            custom_cap = self.db.get_cached_battery_capacity_kwh(vin)
            if custom_cap is not None and 10.0 <= custom_cap <= 200.0:
                return custom_cap
            return estimate_battery_capacity_kwh(sample.car_type, has_fuel=(sample.fuel_soc is not None))

        def _estimate_kwh(soc_gain: float, is_fast: bool) -> float:
            if soc_gain <= 0.0:
                return 0.0
            cap = _resolve_battery_cap()
            eff = 0.94 if is_fast else 0.92
            return round(((soc_gain / 100.0) * cap) / eff, 2)

        def _valid_power(val: Optional[float]) -> Optional[float]:
            if val is not None and val >= MIN_ACTIVE_CHARGING_POWER_KW:
                return float(val)
            return None

        def _integrate_step(w: Dict[str, Any], cur_ts: int, cur_state: Optional[int], cur_power_raw: Optional[float], cur_soc: float) -> None:
            prev_ts = int(w.get("last_sample_ts_ms") or 0)
            prev_state = w.get("last_sample_state")
            prev_power = _valid_power(w.get("last_sample_power_kw"))
            prev_soc = float(w.get("last_sample_soc") if w.get("last_sample_soc") is not None else cur_soc)
            cur_power = _valid_power(cur_power_raw)
            is_fast = bool(w.get("is_fast_charge"))
            buckets: Dict[int, List[float]] = w.setdefault("slice_buckets", {})

            raw_dt = cur_ts - prev_ts
            if prev_ts > 0 and raw_dt > 0:
                dt_ms = min(raw_dt, MAX_CHARGE_STEP_INTEGRATION_MS)
                soc_delta = max(0.0, cur_soc - prev_soc)
                if prev_state == 1 and cur_state == 1:
                    span_start = cur_ts - dt_ms
                    if prev_power is not None and cur_power is not None:
                        step_kwh = ((prev_power + cur_power) * 0.5) * (dt_ms / 3_600_000.0)
                    elif prev_power is not None or cur_power is not None:
                        p = prev_power if prev_power is not None else cur_power
                        assert p is not None
                        step_kwh = p * (dt_ms / 3_600_000.0)
                    elif soc_delta > 0.0:
                        step_kwh = _estimate_kwh(soc_delta, is_fast)
                    else:
                        step_kwh = 0.0
                    distribute_energy_into_5m_buckets(buckets, span_start, cur_ts, step_kwh)
                elif prev_state == 1 and cur_state != 1:
                    # 从正在充电切换至已充满(2)或拔枪停止：仅对实际停充前的有效尾巴积分，充满未拔枪阶段 0 积分
                    if prev_power is not None:
                        if soc_delta > 0.0:
                            est_tail_kwh = _estimate_kwh(soc_delta, is_fast)
                            tail_ms = max(1_000, min(dt_ms, int(round((est_tail_kwh / prev_power) * 3_600_000.0))))
                            step_kwh = prev_power * (tail_ms / 3_600_000.0)
                        else:
                            tail_ms = max(1_000, min(dt_ms // 2, 60_000))
                            step_kwh = (prev_power * 0.5) * (tail_ms / 3_600_000.0)
                        distribute_energy_into_5m_buckets(buckets, prev_ts, min(cur_ts, prev_ts + tail_ms), step_kwh)
                    elif soc_delta > 0.0:
                        step_kwh = _estimate_kwh(soc_delta, is_fast)
                        distribute_energy_into_5m_buckets(buckets, cur_ts - dt_ms, cur_ts, step_kwh)
                elif prev_state != 1 and cur_state == 1:
                    # 从预约等待/暂停进入正式通电：反推真实启动偏移，绝不把预约空等时长摊入前一时段
                    if cur_power is not None and soc_delta > 0.0:
                        est_lead_kwh = _estimate_kwh(soc_delta, is_fast)
                        lead_ms = max(1_000, min(dt_ms, int(round((est_lead_kwh / cur_power) * 3_600_000.0))))
                        step_kwh = cur_power * (lead_ms / 3_600_000.0)
                        distribute_energy_into_5m_buckets(buckets, cur_ts - lead_ms, cur_ts, step_kwh)
                    elif cur_power is not None:
                        lead_ms = max(1_000, min(dt_ms // 2, 60_000))
                        step_kwh = cur_power * (lead_ms / 3_600_000.0)
                        distribute_energy_into_5m_buckets(buckets, cur_ts - lead_ms, cur_ts, step_kwh)
                    elif soc_delta > 0.0:
                        step_kwh = _estimate_kwh(soc_delta, is_fast)
                        distribute_energy_into_5m_buckets(buckets, cur_ts - dt_ms, cur_ts, step_kwh)

            w["last_sample_ts_ms"] = max(prev_ts, cur_ts)
            w["last_sample_state"] = cur_state
            w["last_sample_power_kw"] = cur_power_raw
            w["last_sample_soc"] = cur_soc

        if is_charging_or_completed:
            if watch is None or abs(eff_mileage - float(watch["anchor_mileage_km"])) > 0.5:
                base_soc = sample.soc
                base_start_ts = event_ts
                init_buckets: Dict[int, List[float]] = {}
                is_fast_init = bool(sample.is_fast_charge is True)
                if (
                    prev_sample is not None
                    and not prev_sample.is_driving
                    and prev_sample.mileage_km is not None
                    and abs(eff_mileage - prev_sample.mileage_km) <= 0.5
                    and prev_sample.soc is not None
                    and 0.0 <= prev_sample.soc <= sample.soc
                ):
                    base_soc = prev_sample.soc
                    prev_ev_ts = prev_sample.received_at_ms if prev_sample.received_at_ms > 0 else prev_sample.ts_ms
                    gap_ms = event_ts - prev_ev_ts
                    if sample.charge_state == 1 and 0 < gap_ms <= MAX_CHARGE_STEP_INTEGRATION_MS:
                        cur_p = _valid_power(sample.charging_power_kw)
                        soc_lead = max(0.0, sample.soc - base_soc)
                        if cur_p is not None and soc_lead > 0.0:
                            est_lead_kwh = _estimate_kwh(soc_lead, is_fast_init)
                            lead_ms = max(1_000, min(gap_ms, int(round((est_lead_kwh / cur_p) * 3_600_000.0))))
                            base_start_ts = event_ts - lead_ms
                            distribute_energy_into_5m_buckets(
                                init_buckets, base_start_ts, event_ts, cur_p * (lead_ms / 3_600_000.0)
                            )
                        elif soc_lead > 0.0:
                            lead_ms = min(gap_ms, 15 * 60_000)
                            base_start_ts = event_ts - lead_ms
                            distribute_energy_into_5m_buckets(
                                init_buckets, base_start_ts, event_ts, _estimate_kwh(soc_lead, is_fast_init)
                            )
                watch = {
                    "anchor_mileage_km": eff_mileage,
                    "start_ts_ms": base_start_ts,
                    "last_end_ts_ms": event_ts,
                    "start_soc": base_soc,
                    "max_soc": sample.soc,
                    "is_fast_charge": is_fast_init,
                    "in_progress": sample.charge_state == 1,
                    "last_persisted_soc": -1.0,
                    "last_persisted_state": None,
                    "last_sample_ts_ms": event_ts,
                    "last_sample_state": sample.charge_state,
                    "last_sample_power_kw": sample.charging_power_kw,
                    "last_sample_soc": sample.soc,
                    "slice_buckets": init_buckets,
                }
                self._charge_watch_by_vin[vin] = watch
            else:
                if sample.is_fast_charge is True:
                    watch["is_fast_charge"] = True
                prev_state_before = watch.get("last_sample_state")
                _integrate_step(watch, event_ts, sample.charge_state, sample.charging_power_kw, sample.soc)
                watch["anchor_mileage_km"] = max(float(watch["anchor_mileage_km"]), eff_mileage)
                # 仅在真正充电中、刚完成停充跳变或电量实质上升(>=1.0%)时推进结束时间；过滤清晨回温 0.1~0.3% BMS 温漂
                significant_soc_advance = (sample.soc - float(watch["max_soc"])) >= 1.0
                if sample.charge_state == 1 or prev_state_before == 1 or significant_soc_advance:
                    watch["last_end_ts_ms"] = max(int(watch["last_end_ts_ms"]), event_ts)
                watch["max_soc"] = max(float(watch["max_soc"]), sample.soc)
                watch["start_soc"] = min(float(watch["start_soc"]), sample.soc)
                watch["in_progress"] = sample.charge_state == 1

            soc_gain = float(watch["max_soc"]) - float(watch["start_soc"])
            slices_out = export_energy_slices(watch.get("slice_buckets") or {})
            measured_sum = round(sum(float(x["kwh"]) for x in slices_out), 2)
            est_kwh = _estimate_kwh(soc_gain, bool(watch["is_fast_charge"]))
            if est_kwh <= 0.0 and measured_sum >= 0.5:
                est_kwh = measured_sum
            already_persisted = float(watch["last_persisted_soc"]) >= 0.0
            should_persist = (
                (not already_persisted and (soc_gain >= 2.0 or (sample.charge_state == 2 and est_kwh >= 1.5)))
                or (sample.charge_state == 2 and watch["last_persisted_state"] != 2 and (already_persisted or est_kwh >= 1.5))
                or (already_persisted and (float(watch["max_soc"]) - float(watch["last_persisted_soc"])) >= 3.0)
            )
            if should_persist:
                in_prog = bool(watch["in_progress"])
                s_soc = float(watch["start_soc"]) if soc_gain >= 0.5 else None
                e_soc = float(watch["max_soc"])
                anchor_payload = {
                    "anchor_mileage_km": float(watch["anchor_mileage_km"]),
                    "charge_start_ms": int(watch["start_ts_ms"]),
                    "charge_end_ms": int(watch["last_end_ts_ms"]),
                    "start_soc": s_soc,
                    "charged_to_soc": e_soc,
                    "charged_energy_kwh": est_kwh if est_kwh >= 1.5 else None,
                    "is_approximate": False,
                    "is_in_progress": in_prog,
                }
                cycle_item: Dict[str, Any] = {
                    "start_time_ms": int(watch["start_ts_ms"]),
                    "end_time_ms": int(watch["last_end_ts_ms"]),
                    "is_fast_charge": bool(watch["is_fast_charge"]),
                    "energy_kwh": est_kwh,
                    "energy_estimated": True,
                    "start_soc": s_soc,
                    "end_soc": e_soc,
                    "soc_estimated": in_prog,
                    "anchor_odometer_km": float(watch["anchor_mileage_km"]),
                    "is_in_progress": in_prog,
                }
                if slices_out:
                    cycle_item["energy_slices"] = slices_out
                cycle_list = [cycle_item] if est_kwh >= 1.5 else None
                self.db.sync_charge_ledger(vin=vin, anchor=anchor_payload, cycles=cycle_list)
                watch["last_persisted_soc"] = e_soc
                watch["last_persisted_state"] = sample.charge_state
            return

        # 当前未处于充电态：若上一轮仍在充电中则收尾封口，否则仅检查离线驻车大幅补能跃升
        if watch is not None:
            if not effective_driving and abs(eff_mileage - float(watch["anchor_mileage_km"])) <= 0.5:
                prev_state_before = watch.get("last_sample_state")
                _integrate_step(watch, event_ts, sample.charge_state, sample.charging_power_kw, sample.soc)
                significant_soc_advance = (sample.soc - float(watch["max_soc"])) >= 1.0
                if prev_state_before == 1 or significant_soc_advance:
                    watch["last_end_ts_ms"] = max(int(watch["last_end_ts_ms"]), event_ts)
                watch["max_soc"] = max(float(watch["max_soc"]), sample.soc)
                watch["anchor_mileage_km"] = max(float(watch["anchor_mileage_km"]), eff_mileage)
            soc_gain = float(watch["max_soc"]) - float(watch["start_soc"])
            slices_out = export_energy_slices(watch.get("slice_buckets") or {})
            measured_sum = round(sum(float(x["kwh"]) for x in slices_out), 2)
            est_kwh = _estimate_kwh(soc_gain, bool(watch["is_fast_charge"]))
            if est_kwh <= 0.0 and measured_sum >= 0.5:
                est_kwh = measured_sum
            already_persisted = float(watch["last_persisted_soc"]) >= 0.0
            if already_persisted or soc_gain >= 2.0 or est_kwh >= 1.5:
                s_soc = float(watch["start_soc"]) if soc_gain >= 0.5 else None
                e_soc = float(watch["max_soc"])
                anchor_payload = {
                    "anchor_mileage_km": float(watch["anchor_mileage_km"]),
                    "charge_start_ms": int(watch["start_ts_ms"]),
                    "charge_end_ms": int(watch["last_end_ts_ms"]),
                    "start_soc": s_soc,
                    "charged_to_soc": e_soc,
                    "charged_energy_kwh": est_kwh if est_kwh >= 1.5 else None,
                    "is_approximate": False,
                    "is_in_progress": False,
                }
                cycle_item = {
                    "start_time_ms": int(watch["start_ts_ms"]),
                    "end_time_ms": int(watch["last_end_ts_ms"]),
                    "is_fast_charge": bool(watch["is_fast_charge"]),
                    "energy_kwh": est_kwh,
                    "energy_estimated": True,
                    "start_soc": s_soc,
                    "end_soc": e_soc,
                    "soc_estimated": False,
                    "anchor_odometer_km": float(watch["anchor_mileage_km"]),
                    "is_in_progress": False,
                }
                if slices_out:
                    cycle_item["energy_slices"] = slices_out
                cycle_list = [cycle_item] if est_kwh >= 1.5 else None
                self.db.sync_charge_ledger(vin=vin, anchor=anchor_payload, cycles=cycle_list)
            self._charge_watch_by_vin.pop(vin, None)
            return

        if (
            not effective_driving
            and prev_sample is not None
            and not prev_sample.is_driving
            and prev_sample.mileage_km is not None
            and prev_sample.soc is not None
            and abs(eff_mileage - prev_sample.mileage_km) <= 0.4
            and (sample.soc - prev_sample.soc) >= 3.0
            and not (
                prev_sample.fuel_soc is not None
                and sample.fuel_soc is not None
                and (prev_sample.fuel_soc - sample.fuel_soc) >= 0.5
            )
        ):
            soc_gain = sample.soc - prev_sample.soc
            est_kwh = _estimate_kwh(soc_gain, False)
            prev_ts = prev_sample.received_at_ms if prev_sample.received_at_ms > 0 else prev_sample.ts_ms
            start_ts = min(prev_ts, event_ts)
            end_ts = max(prev_ts, event_ts)
            anchor_odo = max(eff_mileage, prev_sample.mileage_km)
            anchor_payload = {
                "anchor_mileage_km": anchor_odo,
                "charge_start_ms": start_ts,
                "charge_end_ms": end_ts,
                "start_soc": prev_sample.soc,
                "charged_to_soc": sample.soc,
                "charged_energy_kwh": est_kwh if est_kwh >= 1.5 else None,
                "is_approximate": False,
                "is_in_progress": False,
            }
            cycle_list = (
                [
                    {
                        "start_time_ms": start_ts,
                        "end_time_ms": end_ts,
                        "is_fast_charge": False,
                        "energy_kwh": est_kwh,
                        "energy_estimated": True,
                        "start_soc": prev_sample.soc,
                        "end_soc": sample.soc,
                        "soc_estimated": False,
                        "anchor_odometer_km": anchor_odo,
                        "is_in_progress": False,
                    }
                ]
                if est_kwh >= 1.5
                else None
            )
            self.db.sync_charge_ledger(vin=vin, anchor=anchor_payload, cycles=cycle_list)

    def _observe_parked_drain(
        self,
        sample: TelemetrySample,
        effective_driving: bool,
        active_trip_present: bool,
    ) -> None:
        """纯内存跟踪锁车静置区间，仅在下次发车/插枪/离线补能前或超 24 小时显著掉电时结算落库（普通驻车 0 数据库连接、零坐标）。"""
        vin = sample.vin
        event_ts = sample.received_at_ms if sample.received_at_ms > 0 else sample.ts_ms
        watch = self._parked_watch_by_vin.get(vin)

        def _new_watch() -> Dict[str, Any]:
            return {
                "start_ts_ms": event_ts,
                "last_ts_ms": event_ts,
                "last_flushed_ms": event_ts,
                "start_soc": sample.soc,
                "last_soc": sample.soc,
                "odometer_km": sample.mileage_km,
                "sentry_on_ms": 0,
                "sentry_total_ms": 0,
                "last_sentry_state": sample.sentry_mode,
                "last_sentry_ts_ms": event_ts if sample.sentry_mode is not None else 0,
                "sentry_samples_total": 1 if sample.sentry_mode is not None else 0,
                "sentry_samples_on": 1 if sample.sentry_mode is True else 0,
                "min_temp_c": sample.min_battery_temp_c,
            }

        def _accumulate_sentry(w: Dict[str, Any], cur_ts: int, cur_sentry: Optional[bool]) -> None:
            prev_state = w.get("last_sentry_state")
            prev_ts = int(w.get("last_sentry_ts_ms") or 0)
            if prev_state is not None and prev_ts > 0 and cur_ts > prev_ts:
                # 按时间跨度加权（单段封顶 2 小时），彻底消除白天 90s 与深夜 600s 轮询频率差异带来的占比失真
                dt = min(cur_ts - prev_ts, 2 * 3_600_000)
                w["sentry_total_ms"] = int(w.get("sentry_total_ms") or 0) + dt
                if prev_state is True:
                    w["sentry_on_ms"] = int(w.get("sentry_on_ms") or 0) + dt
            if cur_sentry is not None:
                w["last_sentry_state"] = cur_sentry
                w["last_sentry_ts_ms"] = cur_ts
                w["sentry_samples_total"] = int(w.get("sentry_samples_total") or 0) + 1
                if cur_sentry is True:
                    w["sentry_samples_on"] = int(w.get("sentry_samples_on") or 0) + 1

        def _flush_watch(w: Dict[str, Any], end_ts: int, end_soc_val: float) -> None:
            dur_ms = end_ts - int(w["start_ts_ms"])
            soc_drop = round(float(w["start_soc"]) - end_soc_val, 2)
            min_dur_ms = 15 * 60_000 if bool(w.get("powered_on_load")) else 4 * 3_600_000
            if dur_ms < min_dur_ms or soc_drop < 0.8:
                return
            custom_cap = self.db.get_cached_battery_capacity_kwh(vin)
            cap = (
                custom_cap
                if (custom_cap is not None and 10.0 <= custom_cap <= 200.0)
                else estimate_battery_capacity_kwh(sample.car_type, has_fuel=(sample.fuel_soc is not None))
            )
            energy_kwh = round((soc_drop / 100.0) * cap, 2)
            if energy_kwh <= 0.05:
                return
            total_ms = int(w.get("sentry_total_ms") or 0)
            if total_ms > 0:
                sentry_ratio = float(w.get("sentry_on_ms") or 0) / float(total_ms)
            elif int(w.get("sentry_samples_total") or 0) > 0:
                sentry_ratio = float(w.get("sentry_samples_on") or 0) / float(w["sentry_samples_total"])
            else:
                sentry_ratio = 0.0
            self.db.record_parked_drain(
                vin=vin,
                start_time_ms=int(w["start_ts_ms"]),
                end_time_ms=end_ts,
                start_soc=float(w["start_soc"]),
                end_soc=end_soc_val,
                energy_kwh=energy_kwh,
                sentry_active_ratio=sentry_ratio,
                min_battery_temp_c=w.get("min_temp_c"),
                odometer_km=w.get("odometer_km"),
                allow_short_powered_on=bool(w.get("powered_on_load")),
            )

        if effective_driving or active_trip_present:
            if watch is not None:
                # 起步首帧：用上一次驻车最终电量（或当前未补能且里程增幅 <= 1.0 km 的起步电量）结算刚结束的驻车静置掉电
                end_soc_ref = float(watch["last_soc"])
                end_ts_ref = int(watch["last_ts_ms"])
                if (
                    sample.soc is not None
                    and 0.0 <= sample.soc <= end_soc_ref
                    and (end_soc_ref - sample.soc) <= 1.5
                    and (
                        sample.mileage_km is None
                        or watch.get("odometer_km") is None
                        or abs(sample.mileage_km - float(watch["odometer_km"])) <= 1.0
                    )
                ):
                    end_soc_ref = min(end_soc_ref, sample.soc)
                    end_ts_ref = max(end_ts_ref, event_ts)
                _accumulate_sentry(watch, end_ts_ref, None)
                _flush_watch(watch, end_ts_ref, end_soc_ref)
                self._parked_watch_by_vin.pop(vin, None)
            return

        # 驻车态但开始插枪充电 / 预约等待 -> 先结算插枪前的静置掉电（避免整晚开哨兵后次日直接插枪导致掉电账单丢失），再清理基线
        if sample.charge_state in (1, 2, 4, 5, 6):
            if watch is not None:
                _accumulate_sentry(watch, max(int(watch["last_ts_ms"]), event_ts), None)
                _flush_watch(watch, int(watch["last_ts_ms"]), float(watch["last_soc"]))
                self._parked_watch_by_vin.pop(vin, None)
            return

        if sample.soc is None or not (0.0 <= sample.soc <= 100.0) or event_ts <= 0:
            return

        if watch is None:
            self._parked_watch_by_vin[vin] = _new_watch()
            return

        # 若驻车期间总里程跳增 > 0.8 km 或电量反升 >= 1.5%（离线补能/BMS 回温大幅回弹），先尝试结算此前有效静置，再重置起点
        odo_prev = watch.get("odometer_km")
        if (
            (odo_prev is not None and sample.mileage_km is not None and abs(sample.mileage_km - float(odo_prev)) > 0.8)
            or (sample.soc - float(watch["last_soc"]) >= 1.5)
            or (sample.soc - float(watch["start_soc"]) >= 1.0)
        ):
            _accumulate_sentry(watch, int(watch["last_ts_ms"]), None)
            _flush_watch(watch, int(watch["last_ts_ms"]), float(watch["last_soc"]))
            self._parked_watch_by_vin[vin] = _new_watch()
            return

        _accumulate_sentry(watch, event_ts, sample.sentry_mode)
        watch["last_ts_ms"] = max(int(watch["last_ts_ms"]), event_ts)
        watch["last_soc"] = sample.soc
        if watch.get("odometer_km") is None and sample.mileage_km is not None:
            watch["odometer_km"] = sample.mileage_km
        if sample.min_battery_temp_c is not None:
            prev_min_t = watch.get("min_temp_c")
            watch["min_temp_c"] = min(float(prev_min_t), sample.min_battery_temp_c) if prev_min_t is not None else sample.min_battery_temp_c

        # 超长停放（如机场停数天未开车）：每满 24 小时且掉电 >= 1.5% 原地刷新一次记录，平时完全 0 数据库访问
        if (event_ts - int(watch["last_flushed_ms"])) >= 24 * 3_600_000 and (float(watch["start_soc"]) - sample.soc) >= 1.5:
            _flush_watch(watch, int(watch["last_ts_ms"]), sample.soc)
            watch["last_flushed_ms"] = event_ts

    def _observe_daily_health_snapshot(self, sample: TelemetrySample, effective_driving: bool) -> None:
        """仅在行车态（TPMS 传感器已唤醒且数据库连接已处于活跃期）按自然日摘取最多 1 条胎压与电池最低温快照。"""
        if not effective_driving:
            return
        tires = (sample.lf_pressure_kpa, sample.rf_pressure_kpa, sample.lr_pressure_kpa, sample.rr_pressure_kpa)
        valid_tire_count = sum(1 for v in tires if v is not None)
        has_all_tires = valid_tire_count == 4
        has_temp = sample.min_battery_temp_c is not None
        if valid_tire_count < 2 and not has_temp:
            return

        event_ts = sample.received_at_ms if sample.received_at_ms > 0 else sample.ts_ms
        if event_ts <= 0:
            return
        day_key = datetime.fromtimestamp(event_ts / 1000.0, tz=SHANGHAI_TZ).strftime("%Y-%m-%d")
        cur_temp = sample.min_battery_temp_c
        prev_mark = self._last_health_snap_by_vin.get(sample.vin)
        if prev_mark is not None:
            prev_day, prev_all_tires, prev_min_temp = prev_mark
            if prev_day == day_key:
                temp_dropped_lower = (
                    cur_temp is not None
                    and (prev_min_temp is None or cur_temp <= prev_min_temp - 1.0)
                )
                # 当天已记录完整四轮胎压且本次既未补齐四轮胎压、电池最低温也未创新低 -> 直接跳过 0 写库
                if (prev_all_tires or not has_all_tires) and not temp_dropped_lower:
                    return

        self.db.upsert_health_snapshot(
            vin=sample.vin,
            day_key=day_key,
            ts_ms=event_ts,
            lf_kpa=sample.lf_pressure_kpa,
            rf_kpa=sample.rf_pressure_kpa,
            lr_kpa=sample.lr_pressure_kpa,
            rr_kpa=sample.rr_pressure_kpa,
            min_battery_temp_c=cur_temp,
            odometer_km=sample.mileage_km,
        )
        prev_same_day = prev_mark if (prev_mark and prev_mark[0] == day_key) else None
        next_min_temp: Optional[float]
        if prev_same_day and prev_same_day[2] is not None and cur_temp is not None:
            next_min_temp = min(prev_same_day[2], cur_temp)
        else:
            next_min_temp = cur_temp if cur_temp is not None else (prev_same_day[2] if prev_same_day else None)
        self._last_health_snap_by_vin[sample.vin] = (
            day_key,
            has_all_tires or (prev_same_day[1] if prev_same_day else False),
            next_min_temp,
        )


def backfill_pending_trip_energy(
    client: LeapClient,
    db: TrackerDatabase,
    vin: str,
    max_items: int = 5,
    min_retry_gap_ms: Optional[int] = None,
    max_attempts: int = TrackerDatabase.DEFAULT_EC_MAX_ATTEMPTS,
    min_settle_after_end_ms: int = TrackerDatabase.DEFAULT_EC_INITIAL_SETTLE_DELAY_MS,
    now_epoch_ms: Optional[int] = None,
) -> Dict[str, int]:
    """按秒级起止时间窗静默补齐已完结行程的原厂三项分路度电（driverEC / acEC / otherEC），采用首查 2m 成熟延迟 + 6 次阶梯退避并永久落盘。"""
    clean_vin = (vin or "").strip()
    if not clean_vin or not client.session.old_auth:
        return {"checked": 0, "settled": 0}
    pending = db.list_trips_pending_ec(
        vin=clean_vin,
        max_attempts=max_attempts,
        min_retry_gap_ms=min_retry_gap_ms,
        limit=max(1, min(int(max_items), 40)),
        min_settle_after_end_ms=min_settle_after_end_ms,
        now_epoch_ms=now_epoch_ms,
    )
    checked = 0
    settled = 0
    for row in pending:
        tid = int(row["id"])
        s_ms = int(row.get("start_time_ms") or 0)
        e_ms = int(row.get("end_time_ms") or 0)
        if s_ms <= 0 or e_ms <= s_ms:
            db.save_trip_energy_composition(tid, None, None, None, settled=False, now_epoch_ms=now_epoch_ms)
            checked += 1
            continue
        b_sec = max(1, s_ms // 1000)
        e_sec = max(b_sec + 1, (e_ms + 999) // 1000)
        try:
            ec = client.query_energy_composition(begin_time=b_sec, end_time=e_sec, vin=clean_vin)
        except Exception:
            break
        checked += 1
        res_code = str(ec.get("result") if ec.get("result") is not None else (ec.get("code") or ""))
        has_vals = (
            ec.get("driver_ec") is not None
            or ec.get("ac_ec") is not None
            or ec.get("other_ec") is not None
        )
        if res_code in ("0", "200") and has_vals:
            d_val = round(max(0.0, float(ec.get("driver_ec") or 0.0)), 2)
            a_val = round(max(0.0, float(ec.get("ac_ec") or 0.0)), 2)
            o_val = round(max(0.0, float(ec.get("other_ec") or 0.0)), 2)
            db.save_trip_energy_composition(tid, d_val, a_val, o_val, settled=True, now_epoch_ms=now_epoch_ms)
            settled += 1
        elif res_code == "100" or (res_code in ("0", "200") and not has_vals):
            db.save_trip_energy_composition(tid, None, None, None, settled=False, now_epoch_ms=now_epoch_ms)
        else:
            break
    return {"checked": checked, "settled": settled}


def _extract_short_amap_poi(regeo: Dict[str, Any]) -> str:
    """对齐 VehicleLocationGeocoder.formatShortAddress：优先提取 AOI / 最近 POI / 小区 / 街道门牌短地名。"""
    def _clean(val: Any) -> str:
        if val is None or isinstance(val, (list, dict, bool)):
            return ""
        s = str(val).strip()
        return "" if s in ("[]", "{}", "None") else s

    aois = regeo.get("aois")
    if isinstance(aois, list) and aois and isinstance(aois[0], dict):
        aoi_name = _clean(aois[0].get("name"))
        if aoi_name:
            return aoi_name[:48]
    pois = regeo.get("pois")
    if isinstance(pois, list) and pois and isinstance(pois[0], dict):
        poi_name = _clean(pois[0].get("name"))
        if poi_name:
            return poi_name[:48]
    comp = regeo.get("addressComponent")
    if isinstance(comp, dict):
        nb = comp.get("neighborhood")
        if isinstance(nb, dict):
            nb_name = _clean(nb.get("name"))
            if nb_name:
                return nb_name[:48]
        bd = comp.get("building")
        if isinstance(bd, dict):
            bd_name = _clean(bd.get("name"))
            if bd_name:
                return bd_name[:48]
        sn = comp.get("streetNumber")
        if isinstance(sn, dict):
            st_txt = _clean(sn.get("street")) + _clean(sn.get("number"))
            if st_txt:
                return st_txt[:48]
        dist_town = _clean(comp.get("district")) + _clean(comp.get("township"))
        if dist_town:
            return dist_town[:48]
    fmt = _clean(regeo.get("formatted_address"))
    return fmt[:48]


_DIAG_PHONE_RE = re.compile(r"\b1[3-9]\d{9}\b")
_DIAG_SECRET_KV_RE = re.compile(r"(?i)(token|secret|password|authorization|sign)\s*[:=]\s*[^\s,;\"']+")


def _sanitize_diag_note(raw_note: Any, vin: Optional[str] = None) -> str:
    txt = str(raw_note or "").strip()
    if not txt:
        return ""
    v = (vin or "").strip()
    if v and v != "SYSTEM" and len(v) >= 8 and v in txt:
        masked = f"{v[:3]}***{v[-4:]}"
        txt = txt.replace(v, masked)
    txt = _DIAG_PHONE_RE.sub("1**********", txt)
    txt = _DIAG_SECRET_KV_RE.sub(r"\1=<redacted>", txt)
    return txt[:180]


class BackgroundTrackPoller:
    """后台守护轮询线程，负责按智能间隔采集零跑位置并写入 Neon 云库。"""

    def __init__(
        self,
        db: TrackerDatabase,
        config: Optional[PollerConfig] = None,
        client_factory: Optional[Callable[[LeapSession], LeapClient]] = None,
        rand_fn: Optional[Callable[[], float]] = None,
    ):
        self.db = db
        self._config_source: str = "default"
        if config is not None:
            self.config = config
        else:
            base_env_cfg = PollerConfig.from_env()
            loaded_cfg = base_env_cfg
            try:
                raw_saved = self.db.get_meta(POLLER_DYNAMIC_CONFIG_META_KEY, "").strip()
                if raw_saved:
                    parsed_saved = json.loads(raw_saved)
                    if isinstance(parsed_saved, dict):
                        loaded_cfg = validate_and_build_dynamic_poller_config(parsed_saved, base=base_env_cfg)
                        self._config_source = "custom"
            except Exception:
                loaded_cfg = base_env_cfg
                self._config_source = "default"
            self.config = loaded_cfg
        self.processor = TripSegmentProcessor(db, self.config)
        self._client_factory = client_factory
        self._rand_fn = rand_fn
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._op_lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._http_session = requests.Session()

        self.last_poll_ms: int = 0
        self.last_result: Dict[str, Any] = {}
        self.last_error: str = ""
        self.consecutive_errors: int = 0
        self.consecutive_waf_blocks: int = 0
        self.next_interval_sec: int = self.config.parked_interval_sec
        self._last_boost_reason: str = ""
        self._geo_lock = threading.Lock()
        self._geo_cache: List[Tuple[float, float, str]] = []
        self._amap_backfill_attempted: set[Tuple[int, str]] = set()
        self._diag_lock = threading.Lock()
        self._diag_ring: deque[Dict[str, Any]] = deque(maxlen=1500)
        self._diag_idle_context: deque[Dict[str, Any]] = deque(maxlen=6)
        self._prev_diag_poll_ts_ms: int = 0

    def _record_diag_event(self, entry: Dict[str, Any], persist_to_db: bool) -> None:
        """零坐标采集诊断日志收集：普通锁车静置仅写内存环形缓冲（0 数据库连接），一旦进入行车/预备/报错/启停则连同前序最近 6 条静置上下文一并落盘。"""
        poll_ts = int(entry.get("poll_ts_ms") or 0)
        if poll_ts <= 0:
            return
        if entry.get("note"):
            entry = {**entry, "note": _sanitize_diag_note(entry.get("note"), str(entry.get("vin") or ""))}
        to_persist: List[Dict[str, Any]] = []
        with self._diag_lock:
            gap_sec: Optional[float] = None
            if self._prev_diag_poll_ts_ms > 0 and poll_ts >= self._prev_diag_poll_ts_ms:
                gap_sec = round((poll_ts - self._prev_diag_poll_ts_ms) / 1000.0, 1)
            if entry.get("gap_prev_sec") is None and gap_sec is not None:
                entry = {**entry, "gap_prev_sec": gap_sec}
            if entry.get("action") not in ("boost_wake", "poller_boot", "ota_event"):
                self._prev_diag_poll_ts_ms = poll_ts
            self._diag_ring.append(entry)
            if persist_to_db:
                while self._diag_idle_context:
                    to_persist.append(self._diag_idle_context.popleft())
                to_persist.append(entry)
            else:
                self._diag_idle_context.append(entry)

        if to_persist:
            try:
                self.db.append_diag_logs(to_persist)
            except Exception:
                pass

    def record_system_diag_event(self, reason_code: str, note: str = "") -> None:
        self._record_diag_event(
            {
                "vin": "SYSTEM",
                "poll_ts_ms": now_ms(),
                "sts_ts_ms": None,
                "trip_id": None,
                "action": "ota_event",
                "reason_code": reason_code,
                "has_gps": 0,
                "next_wait_sec": 0,
                "note": (note or "")[:160],
            },
            persist_to_db=True,
        )

    def is_busy_for_ota_restart(self) -> bool:
        """零数据库查询判定当前是否处于正在采样、正在行车、临战快采或离车供电缓冲中。"""
        if self._op_lock.locked():
            return True
        last_act = str((self.last_result or {}).get("action") or "")
        return last_act in {
            "trip_started",
            "point_recorded",
            "driving_dedup",
            "driving_invalid_coord",
            "park_cooldown",
            "pre_drive_ready",
        }

    def query_merged_diag_logs(
        self,
        vin: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        limit: int = 1000,
    ) -> List[Dict[str, Any]]:
        """合并持久化诊断表与内存实时环形缓冲（补全未落盘的静置巡检点），按时间正序输出。"""
        clean_vin = (vin or "").strip()
        safe_limit = max(1, min(int(limit), 2000))
        db_rows: List[Dict[str, Any]] = []
        try:
            db_rows = self.db.query_diag_logs(
                vin=clean_vin or None,
                start_ms=start_ms,
                end_ms=end_ms,
                limit=safe_limit,
            )
        except Exception:
            db_rows = []

        with self._diag_lock:
            mem_rows = list(self._diag_ring)

        seen_keys: set[Tuple[int, str, str, str]] = set()
        merged: List[Dict[str, Any]] = []

        def _accept(row: Dict[str, Any]) -> None:
            r_vin = str(row.get("vin") or "SYSTEM")
            if clean_vin and r_vin not in (clean_vin, "SYSTEM"):
                return
            p_ts = int(row.get("poll_ts_ms") or 0)
            if p_ts <= 0:
                return
            if start_ms is not None and int(start_ms) > 0 and p_ts < int(start_ms):
                return
            if end_ms is not None and int(end_ms) > 0 and p_ts > int(end_ms):
                return
            key = (
                p_ts,
                r_vin,
                str(row.get("action") or ""),
                str(row.get("reason_code") or ""),
            )
            if key in seen_keys:
                return
            seen_keys.add(key)
            merged.append(dict(row))

        for r in db_rows:
            _accept(r)
        for r in mem_rows:
            _accept(r)

        merged.sort(key=lambda x: int(x.get("poll_ts_ms") or 0))
        if len(merged) > safe_limit:
            merged = merged[-safe_limit:]
        return merged

    @property
    def operation_lock(self) -> threading.Lock:
        return self._op_lock

    def is_paused(self) -> bool:
        try:
            return self.db.get_meta("poller_paused", "0") == "1"
        except Exception:
            return False

    def set_paused(self, paused: bool) -> None:
        self.db.set_meta("poller_paused", "1" if paused else "0")
        if not paused:
            self.consecutive_errors = 0
            self.consecutive_waf_blocks = 0
            self.wake()

    def wake(self) -> None:
        self._wake_event.set()

    def _apply_schedule_jitter(self, base_sec: int, action: str) -> int:
        if action in ("parked_idle", "charging_active") or (
            action == "trip_completed" and base_sec != self.config.standby_interval_sec
        ):
            return apply_poll_jitter(base_sec, self.config.parked_jitter_ratio, self._rand_fn)
        return base_sec

    def activate_boost(self, duration_sec: int = 300, reason: str = "app_open") -> Dict[str, Any]:
        """App 打开或解锁时激活短时预备待命（默认 5 分钟内按 30s 巡检，第一时间捕捉起步）。"""
        if self.is_paused():
            return {
                "ok": True,
                "paused": True,
                "boost_active": False,
                "boost_remaining_sec": 0,
                "interval_sec": self.config.standby_interval_sec,
                "woke": False,
            }
        cur_ms = now_ms()
        if self.consecutive_waf_blocks >= 3 and (cur_ms - self.last_poll_ms) < (self.next_interval_sec * 1000):
            return {
                "ok": True,
                "paused": False,
                "waf_circuit_open": True,
                "boost_active": False,
                "boost_remaining_sec": 0,
                "interval_sec": self.next_interval_sec,
                "woke": False,
            }
        until_ms = self.processor.activate_boost(duration_sec=duration_sec, now_epoch_ms=cur_ms)
        self._last_boost_reason = str(reason or "app_open").strip()[:32]
        woke = False
        # 距上次采样满 25 秒才立即唤醒，防止高频前后台切换导致短时间重复请求零跑网关
        if cur_ms - self.last_poll_ms >= 25_000:
            self.wake()
            woke = True
        if woke:
            self._record_diag_event(
                {
                    "vin": "SYSTEM",
                    "poll_ts_ms": cur_ms,
                    "sts_ts_ms": None,
                    "trip_id": None,
                    "action": "boost_wake",
                    "reason_code": "BOOST_WAKE",
                    "has_gps": 0,
                    "next_wait_sec": self.config.standby_interval_sec,
                    "note": f"reason={self._last_boost_reason}",
                },
                persist_to_db=False,
            )
        return {
            "ok": True,
            "paused": False,
            "boost_active": True,
            "boost_until_ms": until_ms,
            "boost_remaining_sec": self.processor.boost_remaining_sec(cur_ms),
            "interval_sec": self.config.standby_interval_sec,
            "woke": woke,
        }

    def _build_client(self, session: LeapSession) -> LeapClient:
        if self._client_factory is not None:
            return self._client_factory(session)
        return LeapClient(
            session=session,
            http_session=self._http_session,
            on_session_updated=self.db.save_session,
        )

    def poll_once(self) -> Dict[str, Any]:
        with self._op_lock:
            session = self.db.load_session()
            if session is None or not session.selected_vin or not session.new_auth:
                self.last_error = "尚未导入零跑账号凭据"
                idle_sec = resolve_parked_interval_sec(now_ms(), self.config)
                return {"ok": False, "error": self.last_error, "next_interval_sec": idle_sec}

            client = self._build_client(session)
            try:
                sample = client.fetch_telemetry()
                result = self.processor.process_sample(sample)
                self._maybe_reverse_geocode_sample(sample, str(result.get("action") or ""), result.get("trip_id"))
                base_interval = int(result["next_interval_sec"])
                action_name = str(result.get("action") or "")
                if action_name == "trip_completed" or not result.get("is_driving"):
                    self._backfill_unnamed_trips_amap(sample.vin, max_trips=5)
                    if session.old_auth:
                        try:
                            backfill_pending_trip_energy(client, self.db, sample.vin, max_items=5)
                        except Exception:
                            pass
                scheduled_interval = self._apply_schedule_jitter(base_interval, action_name)
                result = {
                    **result,
                    "base_interval_sec": base_interval,
                    "next_interval_sec": scheduled_interval,
                }
                now_poll = now_ms()
                diag_poll_ts = sample.received_at_ms if sample.received_at_ms > 0 else now_poll
                self.last_poll_ms = now_poll
                self.last_result = result
                self.last_error = ""
                self.consecutive_errors = 0
                self.consecutive_waf_blocks = 0
                self.next_interval_sec = scheduled_interval
                self._record_diag_event(
                    {
                        "vin": sample.vin,
                        "poll_ts_ms": diag_poll_ts,
                        "sts_ts_ms": sample.ts_ms,
                        "trip_id": result.get("trip_id"),
                        "action": action_name,
                        "reason_code": str(result.get("reason_code") or "NONE"),
                        "gear": sample.gear,
                        "speed_kmh": sample.speed_kmh,
                        "vehicle_state": sample.vehicle_state,
                        "locked": (1 if sample.locked else 0) if sample.locked is not None else None,
                        "ac_on": (1 if sample.ac_on else 0) if sample.ac_on is not None else None,
                        "charge_state": sample.charge_state,
                        "mileage_km": sample.mileage_km,
                        "soc": sample.soc,
                        "fuel_soc": sample.fuel_soc,
                        "has_gps": 1 if (sample.lat is not None and sample.lon is not None) else 0,
                        "dist_prev_m": result.get("dist_prev_m"),
                        "next_wait_sec": scheduled_interval,
                        "note": str(result.get("diag_note") or ""),
                    },
                    persist_to_db=(action_name != "parked_idle"),
                )
                return {"ok": True, **result}
            except LeapApiError as exc:
                err_ts = now_ms()
                self.last_poll_ms = err_ts
                self.consecutive_errors += 1
                self.last_error = str(exc)
                err_low = self.last_error.lower()
                is_waf_block = exc.http_status == 405 or (
                    exc.http_status == 403 and ("aliyun_waf" in err_low or "waf" in err_low)
                )
                if is_waf_block:
                    self.consecutive_waf_blocks += 1
                    if self.consecutive_waf_blocks == 1:
                        backoff = 120
                        err_reason = "API_ERROR"
                    elif self.consecutive_waf_blocks == 2:
                        backoff = 300
                        err_reason = "API_ERROR"
                    elif self.consecutive_waf_blocks == 3:
                        backoff = apply_poll_jitter(1800, 0.15, rand_fn=self._rand_fn)
                        err_reason = "WAF_CIRCUIT_BREAKER"
                    else:
                        backoff = apply_poll_jitter(3600, 0.15, rand_fn=self._rand_fn)
                        err_reason = "WAF_CIRCUIT_BREAKER"
                else:
                    self.consecutive_waf_blocks = 0
                    backoff = min(300, 30 * (2 ** min(self.consecutive_errors - 1, 3)))
                    err_reason = "API_ERROR"
                self.next_interval_sec = backoff
                cur_act = self.db.get_active_trip(session.selected_vin)
                self._record_diag_event(
                    {
                        "vin": session.selected_vin,
                        "poll_ts_ms": err_ts,
                        "sts_ts_ms": None,
                        "trip_id": cur_act.get("id") if cur_act else None,
                        "action": "api_error",
                        "reason_code": err_reason,
                        "has_gps": 0,
                        "next_wait_sec": backoff,
                        "note": f"err={self.last_error[:120]}",
                    },
                    persist_to_db=True,
                )
                return {"ok": False, "error": self.last_error, "next_interval_sec": backoff}
            except Exception as exc:
                err_ts = now_ms()
                self.last_poll_ms = err_ts
                self.consecutive_errors += 1
                self.last_error = f"采样异常: {type(exc).__name__}"
                backoff = min(300, 30 * (2 ** min(self.consecutive_errors - 1, 3)))
                self.next_interval_sec = backoff
                cur_act = self.db.get_active_trip(session.selected_vin)
                self._record_diag_event(
                    {
                        "vin": session.selected_vin,
                        "poll_ts_ms": err_ts,
                        "sts_ts_ms": None,
                        "trip_id": cur_act.get("id") if cur_act else None,
                        "action": "api_error",
                        "reason_code": "API_ERROR",
                        "has_gps": 0,
                        "next_wait_sec": backoff,
                        "note": self.last_error[:120],
                    },
                    persist_to_db=True,
                )
                return {"ok": False, "error": self.last_error, "next_interval_sec": backoff}

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            if self.is_paused():
                wait_sec = 30
            else:
                res = self.poll_once()
                wait_sec = int(res.get("next_interval_sec") or self.config.parked_interval_sec)

            self._wake_event.clear()
            # 可被 wake() 或 stop() 立即唤醒；等待期间顺手回收超时空闲的 Postgres 连接以保障 Neon 休眠
            deadline = now_ms() + wait_sec * 1000
            ticks = 0
            while not self._stop_event.is_set() and not self._wake_event.is_set():
                ticks += 1
                if ticks % 15 == 0:
                    self.db.close_idle_connections()
                remain = (deadline - now_ms()) / 1000.0
                if remain <= 0:
                    break
                self._wake_event.wait(timeout=min(1.0, remain))
            self.db.close_idle_connections()

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._record_diag_event(
            {
                "vin": "SYSTEM",
                "poll_ts_ms": now_ms(),
                "sts_ts_ms": None,
                "trip_id": None,
                "action": "poller_boot",
                "reason_code": "CONTAINER_BOOT",
                "has_gps": 0,
                "next_wait_sec": 0,
                "note": f"night={self.config.night_start_minute}..{self.config.night_end_minute}m@{self.config.night_parked_interval_sec}s,pre={self.config.pre_drive_interval_sec}s",
            },
            persist_to_db=True,
        )
        self._thread = threading.Thread(target=self._loop, name="leap-track-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        with self._op_lock:
            try:
                self.processor.flush_runtime_watches()
            except Exception:
                pass
        try:
            self._http_session.close()
        except Exception:
            pass
        self.db.close_idle_connections(max_idle_sec=0.0)

    def clear_live_cache(self) -> None:
        self.processor.clear_samples()
        with self._geo_lock:
            self._geo_cache.clear()
            self._amap_backfill_attempted.clear()
        with self._diag_lock:
            self._diag_ring.clear()
            self._diag_idle_context.clear()
            self._prev_diag_poll_ts_ms = 0
        self.last_result = {}
        self.last_error = ""
        self.consecutive_errors = 0
        self.consecutive_waf_blocks = 0

    def clear_diag_memory(self) -> int:
        """仅清空内存中的采集诊断日志环形缓冲与静置上下文，不影响当前行程或车辆状态快照。"""
        with self._diag_lock:
            cleared = len(self._diag_ring)
            self._diag_ring.clear()
            self._diag_idle_context.clear()
            self._prev_diag_poll_ts_ms = 0
        return cleared

    def _query_amap_short_poi(self, amap_key: str, lat: float, lon: float) -> Optional[str]:
        cached = self._lookup_cached_poi(lat, lon, radius_km=0.08)
        if cached:
            return cached
        try:
            resp = self._http_session.get(
                "https://restapi.amap.com/v3/geocode/regeo",
                params={
                    "key": amap_key,
                    "location": f"{lon:.6f},{lat:.6f}",
                    "extensions": "all",
                },
                timeout=3.2,
            )
            if resp.status_code != 200:
                return None
            body = resp.json()
            if str(body.get("status") or "") != "1":
                return None
            regeo = body.get("regeocode")
            if not isinstance(regeo, dict):
                return None
            short_name = _extract_short_amap_poi(regeo)
            if not short_name:
                return None
            with self._geo_lock:
                self._geo_cache.append((lat, lon, short_name))
                if len(self._geo_cache) > 128:
                    self._geo_cache = self._geo_cache[-128:]
            return short_name
        except Exception:
            return None

    def _backfill_unnamed_trips_amap(self, vin: str, max_trips: int = 5) -> None:
        """若配置了 AMAP_WEB_KEY，驻车空闲期自动补齐近期尚未命名的全新陌生地点行程（每端点仅尝试一次，零重复消耗）。"""
        amap_key = os.getenv("AMAP_WEB_KEY", "").strip()
        if not amap_key or not vin:
            return
        try:
            self.db.auto_inherit_known_trip_locations(vin=vin)
            recent = self.db.list_trips(vin=vin, limit=max(10, max_trips * 4))
        except Exception:
            return
        patches: List[Dict[str, Any]] = []
        handled = 0
        for row in recent:
            if handled >= max_trips:
                break
            tid = int(row.get("id") or 0)
            if tid <= 0:
                continue
            s_patch: Optional[str] = None
            e_patch: Optional[str] = None
            if not str(row.get("start_location") or "").strip() and row.get("start_lat") is not None and row.get("start_lon") is not None:
                if (tid, "s") not in self._amap_backfill_attempted:
                    self._amap_backfill_attempted.add((tid, "s"))
                    s_patch = self._query_amap_short_poi(amap_key, float(row["start_lat"]), float(row["start_lon"]))
                    handled += 1
            if str(row.get("status") or "") == "completed" and not str(row.get("end_location") or "").strip() and row.get("end_lat") is not None and row.get("end_lon") is not None:
                if (tid, "e") not in self._amap_backfill_attempted:
                    self._amap_backfill_attempted.add((tid, "e"))
                    e_patch = self._query_amap_short_poi(amap_key, float(row["end_lat"]), float(row["end_lon"]))
                    handled += 1
            if s_patch or e_patch:
                patches.append({"trip_id": tid, "start_location": s_patch, "end_location": e_patch, "overwrite": False})
        if patches:
            try:
                self.db.update_trip_locations(vin, patches)
            except Exception:
                pass

    def _lookup_cached_poi(self, lat: float, lon: float, radius_km: float = 0.08) -> Optional[str]:
        with self._geo_lock:
            for c_lat, c_lon, name in reversed(self._geo_cache):
                if haversine_km(lat, lon, c_lat, c_lon) <= radius_km:
                    return name
        return None

    def _maybe_reverse_geocode_sample(
        self,
        sample: TelemetrySample,
        action_name: str,
        trip_id: Optional[Any],
    ) -> None:
        """可选 AMAP_WEB_KEY 环境变量支持：仅在配置了 Key 且坐标跳出 80m 内存缓存时轻量解析短地名（默认不触发外网请求）。"""
        amap_key = os.getenv("AMAP_WEB_KEY", "").strip()
        if not amap_key or sample.lat is None or sample.lon is None:
            return
        cached = self._lookup_cached_poi(sample.lat, sample.lon, radius_km=0.08)
        if cached:
            if trip_id and action_name in ("trip_started", "trip_completed"):
                field = "start_location" if action_name == "trip_started" else "end_location"
                try:
                    self.db.update_trip_locations(sample.vin, [{"trip_id": int(trip_id), field: cached, "overwrite": False}])
                except Exception:
                    pass
            return
        # 行车途中若非起点/终点，跳过中间点高频逆地理编码以节约用户配额；驻车或起终点时解析一次并缓存
        if sample.is_driving and action_name not in ("trip_started", "trip_completed"):
            return
        try:
            resp = self._http_session.get(
                "https://restapi.amap.com/v3/geocode/regeo",
                params={
                    "key": amap_key,
                    "location": f"{sample.lon:.6f},{sample.lat:.6f}",
                    "extensions": "all",
                },
                timeout=3.2,
            )
            if resp.status_code != 200:
                return
            body = resp.json()
            if str(body.get("status") or "") != "1":
                return
            regeo = body.get("regeocode")
            if not isinstance(regeo, dict):
                return
            short_name = _extract_short_amap_poi(regeo)
            if not short_name:
                return
            with self._geo_lock:
                self._geo_cache.append((sample.lat, sample.lon, short_name))
                if len(self._geo_cache) > 128:
                    self._geo_cache = self._geo_cache[-128:]
            if trip_id and action_name in ("trip_started", "trip_completed"):
                field = "start_location" if action_name == "trip_started" else "end_location"
                self.db.update_trip_locations(sample.vin, [{"trip_id": int(trip_id), field: short_name, "overwrite": False}])
        except Exception:
            pass

    def live_vehicle_snapshot(self, vin: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """从内存最新采样快照构建实时车况摘要（0 数据库查询、0 零跑接口调用）。"""
        sample = self.processor.latest_sample(vin)
        if sample is None:
            return None
        loc_name: Optional[str] = None
        if sample.lat is not None and sample.lon is not None:
            loc_name = self._lookup_cached_poi(sample.lat, sample.lon, radius_km=0.12)
        tires = (
            sample.lf_pressure_kpa,
            sample.rf_pressure_kpa,
            sample.lr_pressure_kpa,
            sample.rr_pressure_kpa,
        )
        tires_dict = (
            {
                "lf": sample.lf_pressure_kpa,
                "rf": sample.rf_pressure_kpa,
                "lr": sample.lr_pressure_kpa,
                "rr": sample.rr_pressure_kpa,
            }
            if any(x is not None for x in tires)
            else None
        )
        return {
            "ts_ms": sample.ts_ms,
            "received_at_ms": sample.received_at_ms,
            "has_location": sample.lat is not None and sample.lon is not None,
            "lat": round(sample.lat, 6) if sample.lat is not None else None,
            "lon": round(sample.lon, 6) if sample.lon is not None else None,
            "coord_system": sample.coord_system,
            "location_name": loc_name,
            "is_driving": bool(sample.is_driving),
            "gear": sample.gear,
            "speed_kmh": round(sample.speed_kmh, 1) if sample.speed_kmh is not None else None,
            "mileage_km": round(sample.mileage_km, 1) if sample.mileage_km is not None else None,
            "soc": round(sample.soc, 1) if sample.soc is not None else None,
            "fuel_soc": round(sample.fuel_soc, 1) if sample.fuel_soc is not None else None,
            "remaining_range_km": round(sample.remaining_range_km, 0) if sample.remaining_range_km is not None else None,
            "fuel_range_km": round(sample.fuel_range_km, 0) if sample.fuel_range_km is not None else None,
            "combined_range_km": round(sample.combined_range_km, 0) if sample.combined_range_km is not None else None,
            "charge_state": sample.charge_state,
            "is_fast_charge": sample.is_fast_charge,
            "charging_power_kw": round(sample.charging_power_kw, 1) if sample.charging_power_kw is not None else None,
            "charge_remain_min": sample.charge_remain_min,
            "interior_temp_c": sample.interior_temp_c,
            "ac_on": sample.ac_on,
            "ac_target_temp_c": sample.ac_target_temp_c,
            "min_battery_temp_c": sample.min_battery_temp_c,
            "locked": sample.locked,
            "sentry_mode": sample.sentry_mode,
            "open_windows": list(sample.open_windows),
            "open_doors": list(sample.open_doors),
            "tires_kpa": tires_dict,
        }

    def get_config_snapshot(self) -> Dict[str, Any]:
        return self.config.to_admin_dict(source=self._config_source)

    def update_dynamic_config(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """校验并持久化 Web 动态采集频率与时段配置，校验通过后毫秒级热更新内存状态机并立即唤醒按新周期调度。"""
        new_cfg = validate_and_build_dynamic_poller_config(payload, base=self.config)
        persisted_obj = {
            "driving_interval_sec": new_cfg.driving_interval_sec,
            "pre_drive_interval_sec": new_cfg.pre_drive_interval_sec,
            "standby_interval_sec": new_cfg.standby_interval_sec,
            "charging_interval_sec": new_cfg.charging_interval_sec,
            "parked_interval_sec": new_cfg.parked_interval_sec,
            "night_parked_interval_sec": new_cfg.night_parked_interval_sec,
            "night_start_hhmm": format_minute_to_hhmm(new_cfg.night_start_minute),
            "night_end_hhmm": format_minute_to_hhmm(new_cfg.night_end_minute),
            "parked_jitter_pct": int(round(new_cfg.parked_jitter_ratio * 100)),
            "park_finish_sec": new_cfg.park_finish_sec,
        }
        self.db.set_meta(POLLER_DYNAMIC_CONFIG_META_KEY, json.dumps(persisted_obj, ensure_ascii=False))
        with self._op_lock:
            self.config = new_cfg
            self.processor.config = new_cfg
            self._config_source = "custom"
            self.next_interval_sec = resolve_parked_interval_sec(now_ms(), new_cfg)
        self.record_system_diag_event(
            "POLLER_CFG_UPDATED",
            f"drv={new_cfg.driving_interval_sec}s,day={new_cfg.parked_interval_sec}s,night={new_cfg.night_parked_interval_sec}s({persisted_obj['night_start_hhmm']}-{persisted_obj['night_end_hhmm']})",
        )
        self.wake()
        return self.get_config_snapshot()

    def reset_dynamic_config(self) -> Dict[str, Any]:
        """清除自定义动态配置并立即恢复经过防封校验的默认推荐参数。"""
        default_cfg = PollerConfig.from_env()
        self.db.set_meta(POLLER_DYNAMIC_CONFIG_META_KEY, "")
        with self._op_lock:
            self.config = default_cfg
            self.processor.config = default_cfg
            self._config_source = "default"
            self.next_interval_sec = resolve_parked_interval_sec(now_ms(), default_cfg)
        self.record_system_diag_event("POLLER_CFG_RESET", "restored_safe_defaults")
        self.wake()
        return self.get_config_snapshot()

    def status_snapshot(self) -> Dict[str, Any]:
        return {
            "running": bool(self._thread and self._thread.is_alive()),
            "paused": self.is_paused(),
            "last_poll_ms": self.last_poll_ms,
            "next_interval_sec": self.next_interval_sec,
            "boost_active": self.processor.is_boost_active(),
            "boost_remaining_sec": self.processor.boost_remaining_sec(),
            "last_boost_reason": self._last_boost_reason,
            "consecutive_errors": self.consecutive_errors,
            "consecutive_waf_blocks": self.consecutive_waf_blocks,
            "waf_circuit_open": self.consecutive_waf_blocks >= 3,
            "last_error": self.last_error,
            "last_result": self.last_result,
            "config": self.get_config_snapshot(),
        }
