"""智能变速行车轨迹采集器与行程切分状态机。

采集策略：
1. 行车态（挂 D/R 档或车速 > 0 或里程推进）：每 POLL_DRIVING_SEC（默认 15s）采样一次；
2. 上电待命、停车结单缓冲期、或 App 打开/解锁联动预备（5 分钟）：每 POLL_STANDBY_SEC（默认 30s）采样一次；
3. 白天停车休眠态（07:00~23:30 北京时间）：每 POLL_PARKED_SEC（默认 90s）并叠加 ±15% 随机抖动（约 76~104s），既可捕捉前 1 公里内起步又打破固定秒表特征；
4. 深夜静默休眠态（23:30~07:00 北京时间）：自动降频至 POLL_NIGHT_PARKED_SEC（默认 600s / 10 分钟）叠加随机抖动，大幅压低全天请求量；
5. 过滤 GPS 异常跳变与原地重复噪点；回 P 档静止满 PARK_FINISH_SEC（默认 120s）自动结单。
"""

from __future__ import annotations

import os
import random
import threading
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, Optional, Tuple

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


@dataclass
class PollerConfig:
    driving_interval_sec: int = 15
    standby_interval_sec: int = 30
    parked_interval_sec: int = 90
    night_parked_interval_sec: int = 600
    night_start_minute: int = 23 * 60 + 30  # 23:30 Asia/Shanghai
    night_end_minute: int = 7 * 60  # 07:00 Asia/Shanghai
    parked_jitter_ratio: float = 0.15
    boost_duration_sec: int = 300
    park_finish_sec: int = 120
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

        return cls(
            driving_interval_sec=_env_int("POLL_DRIVING_SEC", 15, 5, 120),
            standby_interval_sec=_env_int("POLL_STANDBY_SEC", 30, 10, 300),
            parked_interval_sec=_env_int("POLL_PARKED_SEC", 90, 30, 1800),
            night_parked_interval_sec=_env_int("POLL_NIGHT_PARKED_SEC", 600, 60, 3600),
            parked_jitter_ratio=_env_float("POLL_JITTER_RATIO", 0.15, 0.0, 0.40),
            boost_duration_sec=_env_int("POLL_BOOST_DURATION_SEC", 300, 60, 600),
            park_finish_sec=_env_int("PARK_FINISH_SEC", 120, 30, 900),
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


class TripSegmentProcessor:
    """无网络依赖的纯轨迹切分与写库处理器（便于独立单元测试）。"""

    def __init__(self, db: TrackerDatabase, config: Optional[PollerConfig] = None):
        self.db = db
        self.config = config or PollerConfig()
        self._last_sample_by_vin: Dict[str, TelemetrySample] = {}
        self._parked_since_by_vin: Dict[str, int] = {}
        self._parked_end_ts_by_vin: Dict[str, int] = {}
        self._gps_dist_by_trip_id: Dict[int, float] = {}
        self._charge_watch_by_vin: Dict[str, Dict[str, Any]] = {}
        self._parked_watch_by_vin: Dict[str, Dict[str, Any]] = {}
        self._last_health_snap_by_vin: Dict[str, Tuple[str, bool, Optional[float]]] = {}
        self._boost_until_ms: int = 0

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

    def _valid_for_trip(
        self,
        last_pt: Optional[Dict[str, Any]],
        sample: TelemetrySample,
    ) -> Tuple[bool, float]:
        """校验新点是否可追加到当前行程，返回 (是否有效, 距上一点位移米)。"""
        if sample.lat is None or sample.lon is None:
            return False, 0.0
        if last_pt is None:
            return True, 0.0
        prev_lat = float(last_pt["lat"])
        prev_lon = float(last_pt["lon"])
        prev_ts = int(last_pt["ts_ms"])
        if sample.ts_ms < prev_ts:
            return False, 0.0
        if is_location_jump(prev_lat, prev_lon, prev_ts, sample.lat, sample.lon, sample.ts_ms, self.config):
            return False, 0.0
        dist_m = haversine_km(prev_lat, prev_lon, sample.lat, sample.lon) * 1000.0
        return True, dist_m

    def process_sample(self, sample: TelemetrySample) -> Dict[str, Any]:
        """处理单次车况样本，返回本次处理结果与建议下次轮询间隔（秒）。"""
        vin = sample.vin
        prev_sample = self._last_sample_by_vin.get(vin)
        active_trip = self.db.get_active_trip(vin)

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

        if effective_driving:
            self._parked_since_by_vin.pop(vin, None)
            self._parked_end_ts_by_vin.pop(vin, None)
            self._boost_until_ms = 0

            if active_trip is None:
                # 优先借用紧邻的上一驻车有效点作为行程起跑点（保留精准车位坐标、起点里程与电量），
                # 但若车辆此前隔夜/长时休眠导致 prev_sample.ts_ms（车机 sts）远早于本次起步时刻，
                # 则将起跑点时间戳校准至本次起步附近，严禁把昨晚休眠时间当成本趟出发时刻。
                seed_sample: Optional[TelemetrySample] = None
                if (
                    prev_sample is not None
                    and prev_sample.lat is not None
                    and prev_sample.lon is not None
                    and 0 <= sample.received_at_ms - prev_sample.received_at_ms <= self.config.start_point_max_age_ms
                ):
                    if sample.lat is None or sample.lon is None or not is_location_jump(
                        prev_sample.lat,
                        prev_sample.lon,
                        prev_sample.received_at_ms,
                        sample.lat,
                        sample.lon,
                        sample.received_at_ms,
                        self.config,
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
                # 只要上一驻车样本在 30 分钟内、里程连续且期间未补能，仍继承驻车基线的真实起点里程与起点电量，
                # 避免把驶出地库爬坡后的已掉电读数错当成 start_soc 导致 1km 级短途耗电归零。
                if (
                    seed_sample is None
                    and prev_sample is not None
                    and not prev_sample.is_driving
                    and 0 <= (sample.received_at_ms - prev_sample.received_at_ms) <= 30 * 60 * 1000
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
                    valid, dist_m = self._valid_for_trip(last_pt, sample)
                    if valid and (last_pt is None or dist_m >= self.config.min_move_meters):
                        dist_km = self._compute_distance_km(active_trip, last_pt, sample)
                        self.db.append_point(trip_id, sample, distance_km=dist_km)
                        point_recorded = True
            else:
                assert trip_id is not None
                last_pt = self.db.get_last_point(trip_id)
                valid, dist_m = self._valid_for_trip(last_pt, sample)
                if valid:
                    should_append = False
                    if last_pt is None:
                        should_append = True
                    elif dist_m >= self.config.min_move_meters:
                        should_append = True
                    elif sample.ts_ms - int(last_pt["ts_ms"]) >= self.config.stationary_heartbeat_ms:
                        should_append = True

                    if should_append:
                        dist_km = self._compute_distance_km(active_trip, last_pt, sample)
                        self.db.append_point(trip_id, sample, distance_km=dist_km)
                        point_recorded = True
                        action = "point_recorded"
                    else:
                        action = "driving_dedup"
                else:
                    action = "driving_invalid_coord"

            next_interval = self.config.driving_interval_sec
        else:
            # 非行车态
            if active_trip is not None:
                assert trip_id is not None
                last_pt = self.db.get_last_point(trip_id)
                valid, dist_m = self._valid_for_trip(last_pt, sample)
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
                updated_dist: Optional[float] = None
                if valid and (last_pt is None or dist_m >= self.config.min_move_meters or is_final_park_stop_point):
                    updated_dist = self._compute_distance_km(active_trip, last_pt, sample)
                    self.db.append_point(trip_id, sample, distance_km=updated_dist)
                    point_recorded = True

                # 三条件安全锁：挂 P 挡 + 车速为 0 + 整车已下电（1944 == 0）直接判定停稳结单，
                # 避免下车锁车后仍硬等 120s 缓冲期导致 App 长时间误显示「正在行驶中」；
                # 若整车仍通电（1944 == 1，如长红灯/路边临时停靠等人），继续保留 120s 防拆单缓冲期。
                powered_off_parked = (
                    explicitly_parked
                    and is_stopped_speed
                    and sample.vehicle_state == 0
                )
                cooldown_elapsed = (
                    parked_since is not None
                    and (sample.received_at_ms - parked_since) >= self.config.park_finish_sec * 1000
                )
                if powered_off_parked or cooldown_elapsed or stale_after_restart:
                    final_dist = (
                        updated_dist
                        if updated_dist is not None
                        else self._compute_distance_km(active_trip, last_pt, sample, record_gps_step=False)
                    )
                    if point_recorded:
                        parked_end_ts = sample.ts_ms
                    elif self._parked_end_ts_by_vin.get(vin):
                        parked_end_ts = self._parked_end_ts_by_vin[vin]
                    elif stale_after_restart and last_activity_ts > 0:
                        parked_end_ts = last_activity_ts
                    else:
                        parked_end_ts = sample.ts_ms
                    self.db.complete_trip(
                        trip_id=trip_id,
                        end_time_ms=parked_end_ts,
                        end_mileage=sample.mileage_km,
                        end_soc=sample.soc,
                        distance_km=final_dist,
                        end_fuel_soc=sample.fuel_soc,
                    )
                    self._gps_dist_by_trip_id.pop(trip_id, None)
                    self._parked_since_by_vin.pop(vin, None)
                    self._parked_end_ts_by_vin.pop(vin, None)
                    action = "trip_completed"
                    next_interval = (
                        self.config.standby_interval_sec
                        if sample.vehicle_state == 1
                        else resolve_parked_interval_sec(sample.received_at_ms, self.config)
                    )
                else:
                    if not point_recorded:
                        cooldown_dist = self._compute_distance_km(active_trip, last_pt, sample, record_gps_step=False)
                        self.db.update_active_trip_telemetry(
                            trip_id=trip_id,
                            vin=vin,
                            end_mileage=sample.mileage_km,
                            end_soc=sample.soc,
                            distance_km=cooldown_dist,
                            end_fuel_soc=sample.fuel_soc,
                        )
                    if parked_since is None:
                        self._parked_since_by_vin[vin] = sample.received_at_ms
                        self._parked_end_ts_by_vin[vin] = sample.ts_ms
                    action = "park_cooldown"
                    next_interval = self.config.standby_interval_sec
            else:
                self._parked_since_by_vin.pop(vin, None)
                self._parked_end_ts_by_vin.pop(vin, None)
                if sample.vehicle_state == 1:
                    action = "standby_ready"
                    next_interval = self.config.standby_interval_sec
                elif self.is_boost_active(sample.received_at_ms):
                    action = "parked_boost"
                    next_interval = self.config.standby_interval_sec
                else:
                    action = "parked_idle"
                    next_interval = resolve_parked_interval_sec(sample.received_at_ms, self.config)

        self._observe_charge_sample(sample, prev_sample, effective_driving)
        self._observe_parked_drain(sample, effective_driving, active_trip_present=(action in ("trip_started", "point_recorded", "driving_dedup", "driving_invalid_coord", "park_cooldown")))
        self._observe_daily_health_snapshot(sample, effective_driving)
        self._last_sample_by_vin[vin] = sample
        return {
            "action": action,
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
        if (
            sample.mileage_km is None
            or sample.mileage_km <= 0.0
            or sample.soc is None
            or not (0.0 <= sample.soc <= 100.0)
        ):
            return

        vin = sample.vin
        watch = self._charge_watch_by_vin.get(vin)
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

        if is_charging_or_completed:
            if watch is None or abs(sample.mileage_km - float(watch["anchor_mileage_km"])) > 0.5:
                base_soc = sample.soc
                base_start_ts = event_ts
                if (
                    prev_sample is not None
                    and not prev_sample.is_driving
                    and prev_sample.mileage_km is not None
                    and abs(sample.mileage_km - prev_sample.mileage_km) <= 0.5
                    and prev_sample.soc is not None
                    and 0.0 <= prev_sample.soc <= sample.soc
                ):
                    base_soc = prev_sample.soc
                watch = {
                    "anchor_mileage_km": sample.mileage_km,
                    "start_ts_ms": base_start_ts,
                    "last_end_ts_ms": event_ts,
                    "start_soc": base_soc,
                    "max_soc": sample.soc,
                    "is_fast_charge": bool(sample.is_fast_charge is True),
                    "in_progress": sample.charge_state == 1,
                    "last_persisted_soc": -1.0,
                    "last_persisted_state": None,
                }
                self._charge_watch_by_vin[vin] = watch
            else:
                watch["anchor_mileage_km"] = max(float(watch["anchor_mileage_km"]), sample.mileage_km)
                watch["last_end_ts_ms"] = max(int(watch["last_end_ts_ms"]), event_ts)
                watch["max_soc"] = max(float(watch["max_soc"]), sample.soc)
                watch["start_soc"] = min(float(watch["start_soc"]), sample.soc)
                if sample.is_fast_charge is True:
                    watch["is_fast_charge"] = True
                watch["in_progress"] = sample.charge_state == 1

            soc_gain = float(watch["max_soc"]) - float(watch["start_soc"])
            est_kwh = _estimate_kwh(soc_gain, bool(watch["is_fast_charge"]))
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
                cycle_list = (
                    [
                        {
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
                    ]
                    if est_kwh >= 1.5
                    else None
                )
                self.db.sync_charge_ledger(vin=vin, anchor=anchor_payload, cycles=cycle_list)
                watch["last_persisted_soc"] = e_soc
                watch["last_persisted_state"] = sample.charge_state
            return

        # 当前未处于充电态：若上一轮仍在充电中则收尾封口，否则仅检查离线驻车大幅补能跃升
        if watch is not None:
            if not effective_driving and abs(sample.mileage_km - float(watch["anchor_mileage_km"])) <= 0.5:
                watch["max_soc"] = max(float(watch["max_soc"]), sample.soc)
                watch["last_end_ts_ms"] = max(int(watch["last_end_ts_ms"]), event_ts)
                watch["anchor_mileage_km"] = max(float(watch["anchor_mileage_km"]), sample.mileage_km)
            soc_gain = float(watch["max_soc"]) - float(watch["start_soc"])
            est_kwh = _estimate_kwh(soc_gain, bool(watch["is_fast_charge"]))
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
                cycle_list = (
                    [
                        {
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
                    ]
                    if est_kwh >= 1.5
                    else None
                )
                self.db.sync_charge_ledger(vin=vin, anchor=anchor_payload, cycles=cycle_list)
            self._charge_watch_by_vin.pop(vin, None)
            return

        if (
            not effective_driving
            and prev_sample is not None
            and not prev_sample.is_driving
            and prev_sample.mileage_km is not None
            and prev_sample.soc is not None
            and abs(sample.mileage_km - prev_sample.mileage_km) <= 0.4
            and (sample.soc - prev_sample.soc) >= 3.0
        ):
            soc_gain = sample.soc - prev_sample.soc
            est_kwh = _estimate_kwh(soc_gain, False)
            prev_ts = prev_sample.received_at_ms if prev_sample.received_at_ms > 0 else prev_sample.ts_ms
            start_ts = min(prev_ts, event_ts)
            end_ts = max(prev_ts, event_ts)
            anchor_odo = max(sample.mileage_km, prev_sample.mileage_km)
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
            if dur_ms < 4 * 3_600_000 or soc_drop < 0.8:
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
        if sample.charge_state in (1, 2, 4, 6):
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
        self.config = config or PollerConfig.from_env()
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
        self.next_interval_sec: int = self.config.parked_interval_sec
        self._last_boost_reason: str = ""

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
            self.wake()

    def wake(self) -> None:
        self._wake_event.set()

    def _apply_schedule_jitter(self, base_sec: int, action: str) -> int:
        if action == "parked_idle" or (action == "trip_completed" and base_sec != self.config.standby_interval_sec):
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
        until_ms = self.processor.activate_boost(duration_sec=duration_sec, now_epoch_ms=cur_ms)
        self._last_boost_reason = str(reason or "app_open").strip()[:32]
        woke = False
        # 距上次采样满 25 秒才立即唤醒，防止高频前后台切换导致短时间重复请求零跑网关
        if cur_ms - self.last_poll_ms >= 25_000:
            self.wake()
            woke = True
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
                base_interval = int(result["next_interval_sec"])
                scheduled_interval = self._apply_schedule_jitter(base_interval, str(result.get("action") or ""))
                result = {
                    **result,
                    "base_interval_sec": base_interval,
                    "next_interval_sec": scheduled_interval,
                }
                self.last_poll_ms = now_ms()
                self.last_result = result
                self.last_error = ""
                self.consecutive_errors = 0
                self.next_interval_sec = scheduled_interval
                return {"ok": True, **result}
            except LeapApiError as exc:
                self.last_poll_ms = now_ms()
                self.consecutive_errors += 1
                self.last_error = str(exc)
                backoff = min(300, 30 * (2 ** min(self.consecutive_errors - 1, 3)))
                self.next_interval_sec = backoff
                return {"ok": False, "error": self.last_error, "next_interval_sec": backoff}
            except Exception as exc:
                self.last_poll_ms = now_ms()
                self.consecutive_errors += 1
                self.last_error = f"采样异常: {type(exc).__name__}"
                backoff = min(300, 30 * (2 ** min(self.consecutive_errors - 1, 3)))
                self.next_interval_sec = backoff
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
        self._thread = threading.Thread(target=self._loop, name="leap-track-poller", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
        try:
            self._http_session.close()
        except Exception:
            pass
        self.db.close_idle_connections(max_idle_sec=0.0)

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
            "last_error": self.last_error,
            "last_result": self.last_result,
            "config": {
                "driving_interval_sec": self.config.driving_interval_sec,
                "standby_interval_sec": self.config.standby_interval_sec,
                "parked_interval_sec": self.config.parked_interval_sec,
                "night_parked_interval_sec": self.config.night_parked_interval_sec,
                "parked_jitter_ratio": self.config.parked_jitter_ratio,
                "boost_duration_sec": self.config.boost_duration_sec,
                "park_finish_sec": self.config.park_finish_sec,
            },
        }
