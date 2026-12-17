"""持久化存储层：生产环境对接 Neon PostgreSQL，单元测试支持 SQLite 内存库。

特性：
1. 自动清洗误粘贴带引号或前缀的 DATABASE_URL；
2. 零跑会话凭据使用由 API_SECRET 派生的 Fernet 密钥加密落库；
3. PostgreSQL 按需短连接 + 冷启动断线自动重试，兼容 Neon scale-to-zero。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import sqlite3
import threading
import time
from contextlib import contextmanager
from typing import Any, Dict, Iterator, List, Optional, Tuple

from cryptography.fernet import Fernet, InvalidToken

from leap_client import LeapSession, TelemetrySample, now_ms

try:
    import psycopg
    from psycopg.rows import dict_row
except ImportError:  # pragma: no cover - 本地无 psycopg 时仅跑 sqlite 单测
    psycopg = None  # type: ignore
    dict_row = None  # type: ignore


def normalize_database_url(raw: str) -> str:
    """容错清洗环境变量：去掉误复制的 KEY= 前缀及首尾引号。"""
    cleaned = (raw or "").strip()
    if not cleaned:
        return ""
    match = re.search(r"""((?:postgres(?:ql)?|sqlite)://[^\s"']+)""", cleaned)
    if match:
        cleaned = match.group(1)
    cleaned = cleaned.strip().strip('"').strip("'")
    if cleaned.startswith("postgres://"):
        cleaned = "postgresql://" + cleaned[len("postgres://") :]
    if cleaned.startswith("sqlite:///mnt/workspace/"):
        cleaned = "sqlite:////mnt/workspace/" + cleaned[len("sqlite:///mnt/workspace/") :]
    return cleaned


class SessionCipher:
    """基于 API_SECRET 派生 Fernet 密钥，用于加密持久化零跑会话。"""

    def __init__(self, api_secret: str):
        if not api_secret or len(api_secret.strip()) < 8:
            raise ValueError("API_SECRET 不能为空且长度至少 8 位")
        key_bytes = hashlib.sha256(api_secret.encode("utf-8")).digest()
        self._fernet = Fernet(base64.urlsafe_b64encode(key_bytes))

    def encrypt_json(self, data: Dict[str, Any]) -> str:
        raw = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        return self._fernet.encrypt(raw).decode("ascii")

    def decrypt_json(self, token: str) -> Dict[str, Any]:
        try:
            raw = self._fernet.decrypt(token.encode("ascii"))
        except InvalidToken as exc:
            raise ValueError("会话解密失败，可能是 API_SECRET 已变更") from exc
        return json.loads(raw.decode("utf-8"))


POSTGRES_DDL = [
    """
    CREATE TABLE IF NOT EXISTS leap_session (
        id INTEGER PRIMARY KEY,
        session_cipher TEXT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tracker_meta (
        meta_key TEXT PRIMARY KEY,
        meta_value TEXT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trips (
        id BIGSERIAL PRIMARY KEY,
        vin TEXT NOT NULL,
        status TEXT NOT NULL,
        start_time_ms BIGINT NOT NULL,
        end_time_ms BIGINT NOT NULL,
        start_lat DOUBLE PRECISION,
        start_lon DOUBLE PRECISION,
        end_lat DOUBLE PRECISION,
        end_lon DOUBLE PRECISION,
        start_mileage DOUBLE PRECISION,
        end_mileage DOUBLE PRECISION,
        distance_km DOUBLE PRECISION NOT NULL DEFAULT 0,
        start_soc DOUBLE PRECISION,
        end_soc DOUBLE PRECISION,
        start_fuel_soc DOUBLE PRECISION,
        end_fuel_soc DOUBLE PRECISION,
        max_speed_kmh DOUBLE PRECISION NOT NULL DEFAULT 0,
        point_count INTEGER NOT NULL DEFAULT 0,
        created_at_ms BIGINT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS track_points (
        id BIGSERIAL PRIMARY KEY,
        trip_id BIGINT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        vin TEXT NOT NULL,
        ts_ms BIGINT NOT NULL,
        lat DOUBLE PRECISION NOT NULL,
        lon DOUBLE PRECISION NOT NULL,
        speed_kmh DOUBLE PRECISION,
        soc DOUBLE PRECISION,
        mileage_km DOUBLE PRECISION,
        gear TEXT,
        coord_system TEXT NOT NULL DEFAULT 'GCJ02'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trips_vin_start ON trips (vin, start_time_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_track_points_trip_ts ON track_points (trip_id, ts_ms ASC)",
    "CREATE INDEX IF NOT EXISTS idx_track_points_vin_ts ON track_points (vin, ts_ms ASC)",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS start_fuel_soc DOUBLE PRECISION",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS end_fuel_soc DOUBLE PRECISION",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS start_location TEXT",
    "ALTER TABLE trips ADD COLUMN IF NOT EXISTS end_location TEXT",
    """
    CREATE TABLE IF NOT EXISTS charge_cycles (
        id BIGSERIAL PRIMARY KEY,
        vin TEXT NOT NULL,
        start_time_ms BIGINT NOT NULL,
        end_time_ms BIGINT NOT NULL,
        is_fast_charge INTEGER NOT NULL DEFAULT 0,
        energy_kwh DOUBLE PRECISION NOT NULL DEFAULT 0,
        energy_estimated INTEGER NOT NULL DEFAULT 1,
        start_soc DOUBLE PRECISION,
        end_soc DOUBLE PRECISION,
        soc_estimated INTEGER NOT NULL DEFAULT 0,
        anchor_odometer_km DOUBLE PRECISION,
        settled_driven_km DOUBLE PRECISION,
        is_in_progress INTEGER NOT NULL DEFAULT 0,
        energy_slices_json TEXT,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_charge_cycles_vin_start ON charge_cycles (vin, start_time_ms DESC)",
    "ALTER TABLE charge_cycles ADD COLUMN IF NOT EXISTS energy_slices_json TEXT",
    """
    CREATE TABLE IF NOT EXISTS charge_anchors (
        vin TEXT PRIMARY KEY,
        anchor_mileage_km DOUBLE PRECISION NOT NULL,
        charge_start_ms BIGINT,
        charge_end_ms BIGINT NOT NULL,
        start_soc DOUBLE PRECISION,
        charged_to_soc DOUBLE PRECISION,
        charged_energy_kwh DOUBLE PRECISION,
        is_approximate INTEGER NOT NULL DEFAULT 0,
        is_in_progress INTEGER NOT NULL DEFAULT 0,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS charge_price_configs (
        vin TEXT PRIMARY KEY,
        config_cipher TEXT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vehicle_profiles (
        vin TEXT PRIMARY KEY,
        profile_cipher TEXT NOT NULL,
        updated_at_ms BIGINT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS parked_drain_logs (
        id BIGSERIAL PRIMARY KEY,
        vin TEXT NOT NULL,
        start_time_ms BIGINT NOT NULL,
        end_time_ms BIGINT NOT NULL,
        duration_hours DOUBLE PRECISION NOT NULL,
        start_soc DOUBLE PRECISION NOT NULL,
        end_soc DOUBLE PRECISION NOT NULL,
        soc_drop_pct DOUBLE PRECISION NOT NULL,
        energy_kwh DOUBLE PRECISION NOT NULL,
        sentry_active_ratio DOUBLE PRECISION NOT NULL DEFAULT 0,
        min_battery_temp_c DOUBLE PRECISION,
        odometer_km DOUBLE PRECISION,
        created_at_ms BIGINT NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_parked_drain_vin_start ON parked_drain_logs (vin, start_time_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS vehicle_health_snapshots (
        id BIGSERIAL PRIMARY KEY,
        vin TEXT NOT NULL,
        day_key TEXT NOT NULL,
        ts_ms BIGINT NOT NULL,
        lf_kpa DOUBLE PRECISION,
        rf_kpa DOUBLE PRECISION,
        lr_kpa DOUBLE PRECISION,
        rr_kpa DOUBLE PRECISION,
        min_battery_temp_c DOUBLE PRECISION,
        odometer_km DOUBLE PRECISION
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_health_snap_vin_day ON vehicle_health_snapshots (vin, day_key)",
    """
    CREATE TABLE IF NOT EXISTS deleted_trips (
        vin TEXT NOT NULL,
        start_time_ms BIGINT NOT NULL,
        deleted_at_ms BIGINT NOT NULL,
        PRIMARY KEY (vin, start_time_ms)
    )
    """,
]

SQLITE_DDL = [
    """
    CREATE TABLE IF NOT EXISTS leap_session (
        id INTEGER PRIMARY KEY,
        session_cipher TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS tracker_meta (
        meta_key TEXT PRIMARY KEY,
        meta_value TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS trips (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vin TEXT NOT NULL,
        status TEXT NOT NULL,
        start_time_ms INTEGER NOT NULL,
        end_time_ms INTEGER NOT NULL,
        start_lat REAL,
        start_lon REAL,
        end_lat REAL,
        end_lon REAL,
        start_mileage REAL,
        end_mileage REAL,
        distance_km REAL NOT NULL DEFAULT 0,
        start_soc REAL,
        end_soc REAL,
        start_fuel_soc REAL,
        end_fuel_soc REAL,
        start_location TEXT,
        end_location TEXT,
        max_speed_kmh REAL NOT NULL DEFAULT 0,
        point_count INTEGER NOT NULL DEFAULT 0,
        created_at_ms INTEGER NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS track_points (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        trip_id INTEGER NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
        vin TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        speed_kmh REAL,
        soc REAL,
        mileage_km REAL,
        gear TEXT,
        coord_system TEXT NOT NULL DEFAULT 'GCJ02'
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_trips_vin_start ON trips (vin, start_time_ms DESC)",
    "CREATE INDEX IF NOT EXISTS idx_track_points_trip_ts ON track_points (trip_id, ts_ms ASC)",
    "CREATE INDEX IF NOT EXISTS idx_track_points_vin_ts ON track_points (vin, ts_ms ASC)",
    """
    CREATE TABLE IF NOT EXISTS charge_cycles (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vin TEXT NOT NULL,
        start_time_ms INTEGER NOT NULL,
        end_time_ms INTEGER NOT NULL,
        is_fast_charge INTEGER NOT NULL DEFAULT 0,
        energy_kwh REAL NOT NULL DEFAULT 0,
        energy_estimated INTEGER NOT NULL DEFAULT 1,
        start_soc REAL,
        end_soc REAL,
        soc_estimated INTEGER NOT NULL DEFAULT 0,
        anchor_odometer_km REAL,
        settled_driven_km REAL,
        is_in_progress INTEGER NOT NULL DEFAULT 0,
        energy_slices_json TEXT,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_charge_cycles_vin_start ON charge_cycles (vin, start_time_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS charge_anchors (
        vin TEXT PRIMARY KEY,
        anchor_mileage_km REAL NOT NULL,
        charge_start_ms INTEGER,
        charge_end_ms INTEGER NOT NULL,
        start_soc REAL,
        charged_to_soc REAL,
        charged_energy_kwh REAL,
        is_approximate INTEGER NOT NULL DEFAULT 0,
        is_in_progress INTEGER NOT NULL DEFAULT 0,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS charge_price_configs (
        vin TEXT PRIMARY KEY,
        config_cipher TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS vehicle_profiles (
        vin TEXT PRIMARY KEY,
        profile_cipher TEXT NOT NULL,
        updated_at_ms INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS parked_drain_logs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vin TEXT NOT NULL,
        start_time_ms INTEGER NOT NULL,
        end_time_ms INTEGER NOT NULL,
        duration_hours REAL NOT NULL,
        start_soc REAL NOT NULL,
        end_soc REAL NOT NULL,
        soc_drop_pct REAL NOT NULL,
        energy_kwh REAL NOT NULL,
        sentry_active_ratio REAL NOT NULL DEFAULT 0,
        min_battery_temp_c REAL,
        odometer_km REAL,
        created_at_ms INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_parked_drain_vin_start ON parked_drain_logs (vin, start_time_ms DESC)",
    """
    CREATE TABLE IF NOT EXISTS vehicle_health_snapshots (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        vin TEXT NOT NULL,
        day_key TEXT NOT NULL,
        ts_ms INTEGER NOT NULL,
        lf_kpa REAL,
        rf_kpa REAL,
        lr_kpa REAL,
        rr_kpa REAL,
        min_battery_temp_c REAL,
        odometer_km REAL
    )
    """,
    "CREATE UNIQUE INDEX IF NOT EXISTS idx_health_snap_vin_day ON vehicle_health_snapshots (vin, day_key)",
    """
    CREATE TABLE IF NOT EXISTS deleted_trips (
        vin TEXT NOT NULL,
        start_time_ms INTEGER NOT NULL,
        deleted_at_ms INTEGER NOT NULL,
        PRIMARY KEY (vin, start_time_ms)
    )
    """,
]


class TrackerDatabase:
    """线程安全的轨迹与会话数据库访问层（内置热状态写穿透缓存与空闲自动释放连接池，保障 Neon Scale-to-Zero）。"""

    PG_POOL_MAX_SIZE = 2
    PG_IDLE_CLOSE_SEC = 75.0
    MAX_STORED_CHARGE_CYCLES = 2000

    def __init__(self, database_url: str, api_secret: str, pg_idle_close_sec: float = PG_IDLE_CLOSE_SEC):
        self.database_url = normalize_database_url(database_url)
        if not self.database_url:
            raise ValueError("DATABASE_URL 未配置")
        self.cipher = SessionCipher(api_secret)
        self.is_sqlite = self.database_url.startswith("sqlite://")
        self._lock = threading.RLock()
        self._write_lock = threading.RLock()
        self._pool_lock = threading.Lock()
        self._sqlite_conn: Optional[sqlite3.Connection] = None
        self._pg_pool: List[Tuple[Any, float]] = []
        self._pg_idle_close_sec = max(5.0, float(pg_idle_close_sec))

        # 热路径写穿透缓存：停车休眠期间（>90% 时间）实现 0 数据库连接，确保 Neon 5 分钟无访问自动休眠省额度
        self._session_cache_loaded: bool = False
        self._session_cache_dict: Optional[Dict[str, Any]] = None
        self._meta_cache: Dict[str, str] = {}
        self._active_trip_by_vin: Dict[str, Optional[Dict[str, Any]]] = {}
        self._last_point_by_trip_id: Dict[int, Optional[Dict[str, Any]]] = {}
        self._profile_cap_by_vin: Dict[str, Optional[float]] = {}

        if self.is_sqlite:
            sqlite_path = self.database_url[len("sqlite:///") :] if self.database_url.startswith("sqlite:///") else ":memory:"
            if sqlite_path != ":memory:" and not sqlite_path.startswith("file:"):
                parent_dir = os.path.dirname(os.path.abspath(sqlite_path))
                if parent_dir:
                    os.makedirs(parent_dir, exist_ok=True)
            self._sqlite_conn = sqlite3.connect(sqlite_path, timeout=15.0, check_same_thread=False)
            self._sqlite_conn.row_factory = sqlite3.Row
            self._sqlite_conn.execute("PRAGMA foreign_keys = ON")
            if sqlite_path != ":memory:" and not sqlite_path.startswith("file:"):
                self._sqlite_conn.execute("PRAGMA journal_mode = WAL")
                self._sqlite_conn.execute("PRAGMA synchronous = NORMAL")
                self._sqlite_conn.execute("PRAGMA busy_timeout = 5000")
        else:
            if psycopg is None:
                raise RuntimeError("使用 PostgreSQL 需要安装 psycopg[binary]")

    def _sql(self, query: str) -> str:
        return query.replace("%s", "?") if self.is_sqlite else query

    @staticmethod
    def _safe_close_pg(conn: Any) -> None:
        try:
            conn.close()
        except Exception:
            pass

    @staticmethod
    def _is_pg_conn_usable(conn: Any) -> bool:
        if conn is None:
            return False
        if getattr(conn, "closed", False) or getattr(conn, "broken", False):
            return False
        return True

    def _acquire_pg_conn(self, force_new: bool = False) -> Any:
        assert psycopg is not None
        now_mono = time.monotonic()
        stale_conns: List[Any] = []
        chosen: Optional[Any] = None
        with self._pool_lock:
            if force_new:
                while self._pg_pool:
                    conn, _ = self._pg_pool.pop()
                    stale_conns.append(conn)
            else:
                while self._pg_pool:
                    conn, last_used = self._pg_pool.pop()
                    if not self._is_pg_conn_usable(conn) or (now_mono - last_used) >= self._pg_idle_close_sec:
                        stale_conns.append(conn)
                        continue
                    chosen = conn
                    break
        for c in stale_conns:
            self._safe_close_pg(c)
        if chosen is not None:
            return chosen
        return psycopg.connect(self.database_url, connect_timeout=15, row_factory=dict_row)

    def _release_pg_conn(self, conn: Any, discard: bool = False) -> None:
        if conn is None:
            return
        if discard or not self._is_pg_conn_usable(conn):
            self._safe_close_pg(conn)
            return
        overflow: Optional[Any] = None
        with self._pool_lock:
            if len(self._pg_pool) < self.PG_POOL_MAX_SIZE:
                self._pg_pool.append((conn, time.monotonic()))
            else:
                overflow = conn
        if overflow is not None:
            self._safe_close_pg(overflow)

    def close_idle_connections(self, max_idle_sec: Optional[float] = None) -> int:
        """主动释放超过空闲阈值的 PostgreSQL 连接，让 Neon 无访问时平滑进入 Scale-to-Zero。"""
        if self.is_sqlite:
            return 0
        threshold = self._pg_idle_close_sec if max_idle_sec is None else max(0.0, float(max_idle_sec))
        now_mono = time.monotonic()
        to_close: List[Any] = []
        with self._pool_lock:
            kept: List[Tuple[Any, float]] = []
            for conn, last_used in self._pg_pool:
                if not self._is_pg_conn_usable(conn) or (now_mono - last_used) >= threshold:
                    to_close.append(conn)
                else:
                    kept.append((conn, last_used))
            self._pg_pool = kept
        for c in to_close:
            self._safe_close_pg(c)
        return len(to_close)

    @contextmanager
    def _connection(self, force_new: bool = False) -> Iterator[Any]:
        if self.is_sqlite:
            assert self._sqlite_conn is not None
            with self._lock:
                try:
                    yield self._sqlite_conn
                    self._sqlite_conn.commit()
                except Exception:
                    self._sqlite_conn.rollback()
                    raise
            return

        conn = self._acquire_pg_conn(force_new=force_new)
        discard = False
        try:
            yield conn
            conn.commit()
        except Exception:
            discard = True
            try:
                conn.rollback()
            except Exception:
                pass
            raise
        finally:
            self._release_pg_conn(conn, discard=discard)

    def _run_with_retry(self, fn):
        last_err: Optional[Exception] = None
        attempts = 1 if self.is_sqlite else 2
        for attempt in range(attempts):
            try:
                with self._connection(force_new=(attempt > 0)) as conn:
                    return fn(conn)
            except Exception as exc:
                last_err = exc
                if attempt + 1 < attempts:
                    time.sleep(0.8)
                    continue
                raise
        assert last_err is not None
        raise last_err

    def init_schema(self) -> None:
        ddl = SQLITE_DDL if self.is_sqlite else POSTGRES_DDL

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            for stmt in ddl:
                cur.execute(stmt)
            if self.is_sqlite:
                cur.execute("PRAGMA table_info(trips)")
                cols = {row["name"] for row in cur.fetchall()}
                if "start_fuel_soc" not in cols:
                    cur.execute("ALTER TABLE trips ADD COLUMN start_fuel_soc REAL")
                if "end_fuel_soc" not in cols:
                    cur.execute("ALTER TABLE trips ADD COLUMN end_fuel_soc REAL")
                if "start_location" not in cols:
                    cur.execute("ALTER TABLE trips ADD COLUMN start_location TEXT")
                if "end_location" not in cols:
                    cur.execute("ALTER TABLE trips ADD COLUMN end_location TEXT")
                cur.execute("PRAGMA table_info(charge_cycles)")
                charge_cols = {row["name"] for row in cur.fetchall()}
                if "energy_slices_json" not in charge_cols:
                    cur.execute("ALTER TABLE charge_cycles ADD COLUMN energy_slices_json TEXT")
            cur.close()

        self._run_with_retry(_exec)
        self.repair_polluted_trip_times()
        self.repair_zero_distance_short_trips()

    def compute_gps_track_distance_km(self, trip_id: int, max_jump_km: float = 15.0) -> float:
        """基于已记录轨迹点计算单趟行程的真实 GPS 累计轨迹长度（km）。"""
        from leap_client import haversine_km

        pts = self.query_tracks(trip_id=int(trip_id))
        if len(pts) < 2:
            return 0.0
        total = 0.0
        prev = pts[0]
        for cur_pt in pts[1:]:
            step = haversine_km(
                float(prev["lat"]),
                float(prev["lon"]),
                float(cur_pt["lat"]),
                float(cur_pt["lon"]),
            )
            if 0.0 <= step <= max_jump_km:
                total += step
            prev = cur_pt
        return round(total, 3)

    def repair_zero_distance_short_trips(self, max_jump_km: float = 15.0) -> int:
        """幂等自愈历史因零跑 1km 整数里程表未跨进位点导致 distance_km=0 的短途行程（按真实 GPS 轨迹回填）。"""
        from leap_client import haversine_km

        ts_now = now_ms()

        def _exec(conn: Any) -> int:
            cur = conn.cursor()
            cur.execute(
                """
                SELECT id, start_mileage, end_mileage, distance_km, point_count
                FROM trips
                WHERE point_count >= 2 AND (distance_km IS NULL OR distance_km < 0.05)
                """
            )
            candidates = cur.fetchall()
            repaired = 0
            for t in candidates:
                tid = int(t["id"])
                s_mil = t["start_mileage"]
                e_mil = t["end_mileage"]
                if s_mil is not None and e_mil is not None:
                    d = float(e_mil) - float(s_mil)
                    if d >= 0.05:
                        continue

                cur.execute(
                    self._sql(
                        """
                        SELECT lat, lon FROM track_points
                        WHERE trip_id = %s
                        ORDER BY ts_ms ASC, id ASC
                        """
                    ),
                    (tid,),
                )
                pts = cur.fetchall()
                if len(pts) < 2:
                    continue
                gps_km = 0.0
                prev_pt = pts[0]
                for p in pts[1:]:
                    step = haversine_km(
                        float(prev_pt["lat"]),
                        float(prev_pt["lon"]),
                        float(p["lat"]),
                        float(p["lon"]),
                    )
                    if 0.0 <= step <= max_jump_km:
                        gps_km += step
                    prev_pt = p
                gps_km = round(gps_km, 3)
                if not (0.05 <= gps_km <= 1.35):
                    continue
                cur.execute(
                    self._sql("UPDATE trips SET distance_km = %s, updated_at_ms = %s WHERE id = %s"),
                    (gps_km, ts_now, tid),
                )
                repaired += 1
            cur.close()
            return repaired

        return self._run_with_retry(_exec)

    def repair_polluted_trip_times(self, max_seed_gap_ms: int = 10 * 60 * 1000) -> int:
        """幂等自愈历史因隔夜驻车旧 sts 污染导致的异常起止时间（仅修复首两点间隔 > 10 分钟的已结行程）。"""
        ts_now = now_ms()

        def _exec(conn: Any) -> int:
            cur = conn.cursor()
            cur.execute("SELECT id, start_time_ms, end_time_ms FROM trips WHERE status = 'completed'")
            trips = cur.fetchall()
            repaired = 0
            for t in trips:
                tid = int(t["id"])
                cur.execute(
                    self._sql(
                        """
                        SELECT id, ts_ms FROM track_points
                        WHERE trip_id = %s
                        ORDER BY ts_ms ASC, id ASC
                        """
                    ),
                    (tid,),
                )
                pts = cur.fetchall()
                if len(pts) < 2:
                    continue
                first_ts = int(pts[0]["ts_ms"])
                second_ts = int(pts[1]["ts_ms"])
                last_ts = int(pts[-1]["ts_ms"])
                if second_ts - first_ts <= max_seed_gap_ms:
                    continue
                fixed_start_ms = max(0, second_ts - 1_000)
                cur_end_ms = int(t["end_time_ms"])
                fixed_end_ms = last_ts if (last_ts >= fixed_start_ms and cur_end_ms > last_ts + 30_000) else cur_end_ms
                cur.execute(
                    self._sql("UPDATE track_points SET ts_ms = %s WHERE id = %s"),
                    (fixed_start_ms, int(pts[0]["id"])),
                )
                cur.execute(
                    self._sql(
                        """
                        UPDATE trips SET
                            start_time_ms = %s,
                            end_time_ms = %s,
                            updated_at_ms = %s
                        WHERE id = %s
                        """
                    ),
                    (fixed_start_ms, fixed_end_ms, ts_now, tid),
                )
                repaired += 1
            cur.close()
            return repaired

        return self._run_with_retry(_exec)

    def close(self) -> None:
        if self._sqlite_conn is not None:
            self._sqlite_conn.close()
            self._sqlite_conn = None
        to_close: List[Any] = []
        with self._pool_lock:
            to_close = [c for c, _ in self._pg_pool]
            self._pg_pool = []
        for c in to_close:
            self._safe_close_pg(c)

    # ------------------------------------------------------------ 会话持久化（含写穿透缓存）

    def save_session(self, session: LeapSession) -> None:
        session_dict = session.to_dict()
        cipher_text = self.cipher.encrypt_json(session_dict)
        ts = now_ms()

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO leap_session (id, session_cipher, updated_at_ms)
                    VALUES (1, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        session_cipher = EXCLUDED.session_cipher,
                        updated_at_ms = EXCLUDED.updated_at_ms
                    """
                ),
                (cipher_text, ts),
            )
            cur.close()

        self._run_with_retry(_exec)
        with self._lock:
            self._session_cache_dict = dict(session_dict)
            self._session_cache_loaded = True

    def load_session(self) -> Optional[LeapSession]:
        with self._lock:
            if self._session_cache_loaded:
                return LeapSession.from_dict(dict(self._session_cache_dict)) if self._session_cache_dict else None

        def _exec(conn: Any) -> Optional[str]:
            cur = conn.cursor()
            cur.execute("SELECT session_cipher FROM leap_session WHERE id = 1")
            row = cur.fetchone()
            cur.close()
            return str(row["session_cipher"]) if row else None

        cipher_text = self._run_with_retry(_exec)
        decoded = self.cipher.decrypt_json(cipher_text) if cipher_text else None
        with self._lock:
            self._session_cache_dict = dict(decoded) if decoded else None
            self._session_cache_loaded = True
            return LeapSession.from_dict(dict(decoded)) if decoded else None

    def clear_session(self) -> None:
        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute("DELETE FROM leap_session WHERE id = 1")
            cur.close()

        self._run_with_retry(_exec)
        with self._lock:
            self._session_cache_dict = None
            self._session_cache_loaded = True

    def get_session_with_meta(self) -> Tuple[Optional[Dict[str, Any]], int]:
        """读取解密后的零跑会话字典及其落盘更新时间戳（供双服务热备 LWW 同步防切换 401）。"""
        def _exec(conn: Any) -> Optional[Tuple[str, int]]:
            cur = conn.cursor()
            cur.execute("SELECT session_cipher, updated_at_ms FROM leap_session WHERE id = 1")
            row = cur.fetchone()
            cur.close()
            if not row:
                return None
            return str(row["session_cipher"]), int(row["updated_at_ms"] or 0)

        res = self._run_with_retry(_exec)
        if not res:
            return None, 0
        cipher_text, updated_ms = res
        try:
            decoded = self.cipher.decrypt_json(cipher_text)
            return (dict(decoded) if isinstance(decoded, dict) else None), updated_ms
        except Exception:
            return None, 0

    def sync_session_if_newer(self, incoming_dict: Dict[str, Any], incoming_updated_ms: int) -> bool:
        """当对端主服务的零跑会话更新时，用本库密钥重新 Fernet 加密落盘（保障未来切主备 0 掉线接管）。"""
        if not isinstance(incoming_dict, dict) or incoming_updated_ms <= 0:
            return False
        parsed = LeapSession.from_dict(dict(incoming_dict))
        if not parsed.selected_vin or not parsed.new_auth:
            return False
        _, local_updated_ms = self.get_session_with_meta()
        if incoming_updated_ms <= local_updated_ms:
            return False

        clean_dict = parsed.to_dict()
        cipher_text = self.cipher.encrypt_json(clean_dict)

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO leap_session (id, session_cipher, updated_at_ms)
                    VALUES (1, %s, %s)
                    ON CONFLICT (id) DO UPDATE SET
                        session_cipher = EXCLUDED.session_cipher,
                        updated_at_ms = EXCLUDED.updated_at_ms
                    """
                ),
                (cipher_text, int(incoming_updated_ms)),
            )
            cur.close()

        with self._write_lock:
            self._run_with_retry(_exec)
        with self._lock:
            self._session_cache_dict = dict(clean_dict)
            self._session_cache_loaded = True
        return True

    # ------------------------------------------------------------ 元数据开关（含写穿透缓存）

    def set_meta(self, key: str, value: str) -> None:
        ts = now_ms()
        str_val = str(value)

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO tracker_meta (meta_key, meta_value, updated_at_ms)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (meta_key) DO UPDATE SET
                        meta_value = EXCLUDED.meta_value,
                        updated_at_ms = EXCLUDED.updated_at_ms
                    """
                ),
                (key, str_val, ts),
            )
            cur.close()

        self._run_with_retry(_exec)
        with self._lock:
            self._meta_cache[key] = str_val

    def get_meta(self, key: str, default: str = "") -> str:
        with self._lock:
            if key in self._meta_cache:
                return self._meta_cache[key]

        def _exec(conn: Any) -> Optional[str]:
            cur = conn.cursor()
            cur.execute(self._sql("SELECT meta_value FROM tracker_meta WHERE meta_key = %s"), (key,))
            row = cur.fetchone()
            cur.close()
            return str(row["meta_value"]) if row else None

        found = self._run_with_retry(_exec)
        resolved = found if found is not None else default
        with self._lock:
            self._meta_cache[key] = resolved
        return resolved

    # ------------------------------------------------------------ 行程与轨迹点（含热状态缓存）

    def get_active_trip(self, vin: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            if vin in self._active_trip_by_vin:
                cached = self._active_trip_by_vin[vin]
                return dict(cached) if cached is not None else None

        def _exec(conn: Any) -> Optional[Dict[str, Any]]:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT * FROM trips
                    WHERE vin = %s AND status = 'active'
                    ORDER BY start_time_ms DESC
                    LIMIT 1
                    """
                ),
                (vin,),
            )
            row = cur.fetchone()
            cur.close()
            return dict(row) if row else None

        loaded = self._run_with_retry(_exec)
        with self._lock:
            self._active_trip_by_vin[vin] = dict(loaded) if loaded is not None else None
        return dict(loaded) if loaded is not None else None

    def get_last_point(self, trip_id: int) -> Optional[Dict[str, Any]]:
        tid = int(trip_id)
        with self._lock:
            if tid in self._last_point_by_trip_id:
                cached = self._last_point_by_trip_id[tid]
                return dict(cached) if cached is not None else None

        def _exec(conn: Any) -> Optional[Dict[str, Any]]:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT * FROM track_points
                    WHERE trip_id = %s
                    ORDER BY ts_ms DESC, id DESC
                    LIMIT 1
                    """
                ),
                (tid,),
            )
            row = cur.fetchone()
            cur.close()
            return dict(row) if row else None

        loaded = self._run_with_retry(_exec)
        with self._lock:
            if len(self._last_point_by_trip_id) >= 32:
                self._last_point_by_trip_id.clear()
            self._last_point_by_trip_id[tid] = dict(loaded) if loaded is not None else None
        return dict(loaded) if loaded is not None else None

    def create_trip(
        self,
        vin: str,
        start_time_ms: int,
        start_lat: Optional[float],
        start_lon: Optional[float],
        start_mileage: Optional[float],
        start_soc: Optional[float],
        initial_point: Optional[TelemetrySample] = None,
        start_fuel_soc: Optional[float] = None,
    ) -> int:
        ts_now = now_ms()
        init_speed = max(0.0, initial_point.speed_kmh or 0.0) if initial_point else 0.0
        init_count = 1 if (initial_point and initial_point.lat is not None and initial_point.lon is not None) else 0
        eff_fuel_soc = start_fuel_soc if start_fuel_soc is not None else (initial_point.fuel_soc if initial_point else None)

        def _exec(conn: Any) -> int:
            cur = conn.cursor()
            if self.is_sqlite:
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO trips (
                            vin, status, start_time_ms, end_time_ms,
                            start_lat, start_lon, end_lat, end_lon,
                            start_mileage, end_mileage, distance_km,
                            start_soc, end_soc, start_fuel_soc, end_fuel_soc,
                            max_speed_kmh, point_count,
                            created_at_ms, updated_at_ms
                        ) VALUES (%s, 'active', %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s)
                        """
                    ),
                    (
                        vin,
                        start_time_ms,
                        start_time_ms,
                        start_lat,
                        start_lon,
                        start_lat,
                        start_lon,
                        start_mileage,
                        start_mileage,
                        start_soc,
                        start_soc,
                        eff_fuel_soc,
                        eff_fuel_soc,
                        init_speed,
                        init_count,
                        ts_now,
                        ts_now,
                    ),
                )
                trip_id = int(cur.lastrowid)
            else:
                cur.execute(
                    """
                    INSERT INTO trips (
                        vin, status, start_time_ms, end_time_ms,
                        start_lat, start_lon, end_lat, end_lon,
                        start_mileage, end_mileage, distance_km,
                        start_soc, end_soc, start_fuel_soc, end_fuel_soc,
                        max_speed_kmh, point_count,
                        created_at_ms, updated_at_ms
                    ) VALUES (%s, 'active', %s, %s, %s, %s, %s, %s, %s, %s, 0, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        vin,
                        start_time_ms,
                        start_time_ms,
                        start_lat,
                        start_lon,
                        start_lat,
                        start_lon,
                        start_mileage,
                        start_mileage,
                        start_soc,
                        start_soc,
                        eff_fuel_soc,
                        eff_fuel_soc,
                        init_speed,
                        init_count,
                        ts_now,
                        ts_now,
                    ),
                )
                row = cur.fetchone()
                trip_id = int(row["id"])

            if initial_point and initial_point.lat is not None and initial_point.lon is not None:
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO track_points (
                            trip_id, vin, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        """
                    ),
                    (
                        trip_id,
                        vin,
                        initial_point.ts_ms,
                        initial_point.lat,
                        initial_point.lon,
                        initial_point.speed_kmh,
                        initial_point.soc,
                        initial_point.mileage_km,
                        initial_point.gear,
                        initial_point.coord_system,
                    ),
                )
            cur.close()
            return trip_id

        created_id = self._run_with_retry(_exec)
        with self._lock:
            self._active_trip_by_vin[vin] = {
                "id": created_id,
                "vin": vin,
                "status": "active",
                "start_time_ms": start_time_ms,
                "end_time_ms": start_time_ms,
                "start_lat": start_lat,
                "start_lon": start_lon,
                "end_lat": start_lat,
                "end_lon": start_lon,
                "start_mileage": start_mileage,
                "end_mileage": start_mileage,
                "distance_km": 0.0,
                "start_soc": start_soc,
                "end_soc": start_soc,
                "start_fuel_soc": eff_fuel_soc,
                "end_fuel_soc": eff_fuel_soc,
                "max_speed_kmh": init_speed,
                "point_count": init_count,
                "created_at_ms": ts_now,
                "updated_at_ms": ts_now,
            }
            if initial_point and initial_point.lat is not None and initial_point.lon is not None:
                self._last_point_by_trip_id[created_id] = {
                    "trip_id": created_id,
                    "vin": vin,
                    "ts_ms": initial_point.ts_ms,
                    "lat": initial_point.lat,
                    "lon": initial_point.lon,
                    "speed_kmh": initial_point.speed_kmh,
                    "soc": initial_point.soc,
                    "mileage_km": initial_point.mileage_km,
                    "gear": initial_point.gear,
                    "coord_system": initial_point.coord_system,
                }
            else:
                self._last_point_by_trip_id[created_id] = None
        return created_id

    def append_point(
        self,
        trip_id: int,
        sample: TelemetrySample,
        distance_km: Optional[float] = None,
    ) -> None:
        if sample.lat is None or sample.lon is None:
            return
        ts_now = now_ms()
        speed_val = max(0.0, sample.speed_kmh or 0.0)

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    INSERT INTO track_points (
                        trip_id, vin, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """
                ),
                (
                    trip_id,
                    sample.vin,
                    sample.ts_ms,
                    sample.lat,
                    sample.lon,
                    sample.speed_kmh,
                    sample.soc,
                    sample.mileage_km,
                    sample.gear,
                    sample.coord_system,
                ),
            )
            cur.execute(
                self._sql(
                    """
                    UPDATE trips SET
                        end_time_ms = CASE WHEN %s > end_time_ms THEN %s ELSE end_time_ms END,
                        start_lat = COALESCE(start_lat, %s),
                        start_lon = COALESCE(start_lon, %s),
                        end_lat = %s,
                        end_lon = %s,
                        start_mileage = COALESCE(start_mileage, %s),
                        end_mileage = COALESCE(%s, end_mileage),
                        distance_km = CASE WHEN %s IS NOT NULL THEN %s ELSE distance_km END,
                        start_soc = COALESCE(start_soc, %s),
                        end_soc = COALESCE(%s, end_soc),
                        start_fuel_soc = COALESCE(start_fuel_soc, %s),
                        end_fuel_soc = COALESCE(%s, end_fuel_soc),
                        max_speed_kmh = CASE WHEN %s > max_speed_kmh THEN %s ELSE max_speed_kmh END,
                        point_count = point_count + 1,
                        updated_at_ms = %s
                    WHERE id = %s
                    """
                ),
                (
                    sample.ts_ms,
                    sample.ts_ms,
                    sample.lat,
                    sample.lon,
                    sample.lat,
                    sample.lon,
                    sample.mileage_km,
                    sample.mileage_km,
                    distance_km,
                    distance_km,
                    sample.soc,
                    sample.soc,
                    sample.fuel_soc,
                    sample.fuel_soc,
                    speed_val,
                    speed_val,
                    ts_now,
                    trip_id,
                ),
            )
            cur.close()

        self._run_with_retry(_exec)
        tid = int(trip_id)
        with self._lock:
            self._last_point_by_trip_id[tid] = {
                "trip_id": tid,
                "vin": sample.vin,
                "ts_ms": sample.ts_ms,
                "lat": sample.lat,
                "lon": sample.lon,
                "speed_kmh": sample.speed_kmh,
                "soc": sample.soc,
                "mileage_km": sample.mileage_km,
                "gear": sample.gear,
                "coord_system": sample.coord_system,
            }
            cached_trip = self._active_trip_by_vin.get(sample.vin)
            if cached_trip is not None and int(cached_trip.get("id") or 0) == tid:
                updated = dict(cached_trip)
                updated["end_time_ms"] = max(int(updated.get("end_time_ms") or 0), sample.ts_ms)
                if updated.get("start_lat") is None:
                    updated["start_lat"] = sample.lat
                if updated.get("start_lon") is None:
                    updated["start_lon"] = sample.lon
                updated["end_lat"] = sample.lat
                updated["end_lon"] = sample.lon
                if updated.get("start_mileage") is None:
                    updated["start_mileage"] = sample.mileage_km
                if sample.mileage_km is not None:
                    updated["end_mileage"] = sample.mileage_km
                if distance_km is not None:
                    updated["distance_km"] = distance_km
                if updated.get("start_soc") is None:
                    updated["start_soc"] = sample.soc
                if sample.soc is not None:
                    updated["end_soc"] = sample.soc
                if updated.get("start_fuel_soc") is None:
                    updated["start_fuel_soc"] = sample.fuel_soc
                if sample.fuel_soc is not None:
                    updated["end_fuel_soc"] = sample.fuel_soc
                updated["max_speed_kmh"] = max(float(updated.get("max_speed_kmh") or 0.0), speed_val)
                updated["point_count"] = int(updated.get("point_count") or 0) + 1
                updated["updated_at_ms"] = ts_now
                self._active_trip_by_vin[sample.vin] = updated

    def update_active_trip_telemetry(
        self,
        trip_id: int,
        vin: str,
        end_mileage: Optional[float] = None,
        end_soc: Optional[float] = None,
        distance_km: Optional[float] = None,
        end_fuel_soc: Optional[float] = None,
    ) -> bool:
        """在无新轨迹点写入（如地库无 GPS 或驻车冷却期电量/里程收敛）时，按需轻量刷新 active 行程终点遥测。"""
        tid = int(trip_id)
        with self._lock:
            cached_trip = self._active_trip_by_vin.get(vin)
            if cached_trip is not None and int(cached_trip.get("id") or 0) == tid:
                same_mileage = end_mileage is None or cached_trip.get("end_mileage") == end_mileage
                same_soc = end_soc is None or cached_trip.get("end_soc") == end_soc
                same_dist = distance_km is None or cached_trip.get("distance_km") == distance_km
                same_fuel = end_fuel_soc is None or cached_trip.get("end_fuel_soc") == end_fuel_soc
                if same_mileage and same_soc and same_dist and same_fuel:
                    return False

        ts_now = now_ms()

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    UPDATE trips SET
                        end_mileage = COALESCE(%s, end_mileage),
                        end_soc = COALESCE(%s, end_soc),
                        end_fuel_soc = COALESCE(%s, end_fuel_soc),
                        distance_km = CASE WHEN %s IS NOT NULL THEN %s ELSE distance_km END,
                        updated_at_ms = %s
                    WHERE id = %s AND status = 'active'
                    """
                ),
                (
                    end_mileage,
                    end_soc,
                    end_fuel_soc,
                    distance_km,
                    distance_km,
                    ts_now,
                    tid,
                ),
            )
            cur.close()

        self._run_with_retry(_exec)
        with self._lock:
            cached_trip = self._active_trip_by_vin.get(vin)
            if cached_trip is not None and int(cached_trip.get("id") or 0) == tid:
                updated = dict(cached_trip)
                if end_mileage is not None:
                    updated["end_mileage"] = end_mileage
                if end_soc is not None:
                    updated["end_soc"] = end_soc
                if end_fuel_soc is not None:
                    updated["end_fuel_soc"] = end_fuel_soc
                if distance_km is not None:
                    updated["distance_km"] = distance_km
                updated["updated_at_ms"] = ts_now
                self._active_trip_by_vin[vin] = updated
        return True

    def complete_trip(
        self,
        trip_id: int,
        end_time_ms: int,
        end_mileage: Optional[float] = None,
        end_soc: Optional[float] = None,
        distance_km: Optional[float] = None,
        end_fuel_soc: Optional[float] = None,
    ) -> None:
        ts_now = now_ms()

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    UPDATE trips SET
                        status = 'completed',
                        end_time_ms = CASE WHEN %s > end_time_ms THEN %s ELSE end_time_ms END,
                        end_mileage = COALESCE(%s, end_mileage),
                        end_soc = COALESCE(%s, end_soc),
                        end_fuel_soc = COALESCE(%s, end_fuel_soc),
                        distance_km = CASE WHEN %s IS NOT NULL THEN %s ELSE distance_km END,
                        updated_at_ms = %s
                    WHERE id = %s
                    """
                ),
                (
                    end_time_ms,
                    end_time_ms,
                    end_mileage,
                    end_soc,
                    end_fuel_soc,
                    distance_km,
                    distance_km,
                    ts_now,
                    trip_id,
                ),
            )
            cur.close()

        self._run_with_retry(_exec)
        tid = int(trip_id)
        with self._lock:
            self._last_point_by_trip_id.pop(tid, None)
            for k, v in list(self._active_trip_by_vin.items()):
                if v is not None and int(v.get("id") or 0) == tid:
                    self._active_trip_by_vin.pop(k, None)

    def delete_trip(self, trip_id: int) -> bool:
        tid = int(trip_id)
        ts_now = now_ms()

        def _exec(conn: Any) -> bool:
            cur = conn.cursor()
            cur.execute(self._sql("SELECT vin, start_time_ms FROM trips WHERE id = %s"), (tid,))
            row = cur.fetchone()
            t_vin = str(row["vin"] or "").strip() if row else ""
            s_ms = int(row["start_time_ms"] or 0) if row else 0
            cur.execute(self._sql("DELETE FROM trips WHERE id = %s"), (tid,))
            deleted = cur.rowcount > 0
            if deleted and t_vin and s_ms > 0:
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO deleted_trips (vin, start_time_ms, deleted_at_ms)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (vin, start_time_ms) DO UPDATE SET
                            deleted_at_ms = EXCLUDED.deleted_at_ms
                        """
                    ),
                    (t_vin, s_ms, ts_now),
                )
                cur.execute(
                    self._sql(
                        """
                        DELETE FROM deleted_trips
                        WHERE vin = %s AND start_time_ms NOT IN (
                            SELECT start_time_ms FROM deleted_trips
                            WHERE vin = %s
                            ORDER BY deleted_at_ms DESC
                            LIMIT 500
                        )
                        """
                    ),
                    (t_vin, t_vin),
                )
            cur.close()
            return deleted

        with self._write_lock:
            deleted = self._run_with_retry(_exec)
        with self._lock:
            self._last_point_by_trip_id.pop(tid, None)
            for k, v in list(self._active_trip_by_vin.items()):
                if v is not None and int(v.get("id") or 0) == tid:
                    self._active_trip_by_vin.pop(k, None)
        return deleted

    def list_trips(
        self,
        vin: Optional[str] = None,
        limit: int = 50,
        before_start_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 500))
        safe_before = int(before_start_ms) if (before_start_ms is not None and int(before_start_ms) > 0) else None

        def _exec(conn: Any) -> List[Dict[str, Any]]:
            cur = conn.cursor()
            if vin and safe_before is not None:
                cur.execute(
                    self._sql(
                        """
                        SELECT * FROM trips
                        WHERE vin = %s AND start_time_ms < %s
                        ORDER BY start_time_ms DESC
                        LIMIT %s
                        """
                    ),
                    (vin, safe_before, safe_limit),
                )
            elif vin:
                cur.execute(
                    self._sql(
                        """
                        SELECT * FROM trips
                        WHERE vin = %s
                        ORDER BY start_time_ms DESC
                        LIMIT %s
                        """
                    ),
                    (vin, safe_limit),
                )
            elif safe_before is not None:
                cur.execute(
                    self._sql(
                        """
                        SELECT * FROM trips
                        WHERE start_time_ms < %s
                        ORDER BY start_time_ms DESC
                        LIMIT %s
                        """
                    ),
                    (safe_before, safe_limit),
                )
            else:
                cur.execute(
                    self._sql(
                        """
                        SELECT * FROM trips
                        ORDER BY start_time_ms DESC
                        LIMIT %s
                        """
                    ),
                    (safe_limit,),
                )
            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
            return rows

        return self._run_with_retry(_exec)

    def query_tracks(
        self,
        trip_id: Optional[int] = None,
        vin: Optional[str] = None,
        start_ms: Optional[int] = None,
        end_ms: Optional[int] = None,
        pad_ms: int = 60_000,
        max_points: int = 5000,
        after_ts_ms: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(max_points), 10_000))
        safe_pad = max(0, min(int(pad_ms), 10 * 60 * 1000))
        safe_after = int(after_ts_ms) if (after_ts_ms is not None and int(after_ts_ms) > 0) else None

        # 实时追点内存短路：若当前活跃行程的最新点时间戳尚未超过客户端已持有的 after_ts_ms，直接 0 数据库查询秒回空列表
        if trip_id is not None and safe_after is not None:
            tid = int(trip_id)
            with self._lock:
                if tid in self._last_point_by_trip_id:
                    cached_last = self._last_point_by_trip_id[tid]
                    if cached_last is None or int(cached_last.get("ts_ms") or 0) <= safe_after:
                        return []

        def _exec(conn: Any) -> List[Dict[str, Any]]:
            cur = conn.cursor()
            if trip_id is not None and safe_after is not None:
                cur.execute(
                    self._sql(
                        """
                        SELECT trip_id, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                        FROM track_points
                        WHERE trip_id = %s AND ts_ms > %s
                        ORDER BY ts_ms ASC, id ASC
                        LIMIT %s
                        """
                    ),
                    (int(trip_id), safe_after, safe_limit),
                )
            elif trip_id is not None:
                cur.execute(
                    self._sql(
                        """
                        SELECT trip_id, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                        FROM track_points
                        WHERE trip_id = %s
                        ORDER BY ts_ms ASC, id ASC
                        LIMIT %s
                        """
                    ),
                    (int(trip_id), safe_limit),
                )
            elif vin and start_ms is not None and end_ms is not None:
                cur.execute(
                    self._sql(
                        """
                        SELECT trip_id, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                        FROM track_points
                        WHERE vin = %s AND ts_ms >= %s AND ts_ms <= %s
                        ORDER BY ts_ms ASC, id ASC
                        LIMIT %s
                        """
                    ),
                    (vin, start_ms - safe_pad, end_ms + safe_pad, safe_limit),
                )
            elif vin:
                cur.execute(
                    self._sql(
                        """
                        SELECT trip_id, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                        FROM track_points
                        WHERE vin = %s
                        ORDER BY ts_ms DESC, id DESC
                        LIMIT %s
                        """
                    ),
                    (vin, safe_limit),
                )
            else:
                cur.close()
                return []

            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
            if trip_id is None and (start_ms is None or end_ms is None):
                rows.reverse()
            return rows

        return self._run_with_retry(_exec)

    def get_stats(self, vin: Optional[str] = None) -> Dict[str, Any]:
        def _exec(conn: Any) -> Dict[str, Any]:
            cur = conn.cursor()
            if vin:
                cur.execute(
                    self._sql("SELECT COUNT(*) AS cnt, MAX(updated_at_ms) AS latest FROM trips WHERE vin = %s"),
                    (vin,),
                )
                trip_row = cur.fetchone()
                cur.execute(
                    self._sql("SELECT COUNT(*) AS cnt, MAX(ts_ms) AS latest FROM track_points WHERE vin = %s"),
                    (vin,),
                )
                pt_row = cur.fetchone()
            else:
                cur.execute("SELECT COUNT(*) AS cnt, MAX(updated_at_ms) AS latest FROM trips")
                trip_row = cur.fetchone()
                cur.execute("SELECT COUNT(*) AS cnt, MAX(ts_ms) AS latest FROM track_points")
                pt_row = cur.fetchone()

            stats: Dict[str, Any] = {
                "backend": "sqlite" if self.is_sqlite else "postgresql",
                "trip_count": int(trip_row["cnt"] or 0) if trip_row else 0,
                "point_count": int(pt_row["cnt"] or 0) if pt_row else 0,
                "latest_point_ts_ms": int(pt_row["latest"] or 0) if pt_row else 0,
            }

            if self.is_sqlite:
                cur.execute("PRAGMA page_count")
                pc_row = cur.fetchone()
                cur.execute("PRAGMA page_size")
                ps_row = cur.fetchone()
                page_count = int(pc_row[0] or 0) if pc_row else 0
                page_size = int(ps_row[0] or 0) if ps_row else 0
                db_bytes = page_count * page_size
                stats["db_size_bytes"] = db_bytes
                stats["db_size_mb"] = round(db_bytes / (1024.0 * 1024.0), 2)
            else:
                cur.execute(
                    """
                    SELECT
                        pg_database_size(current_database()) AS db_bytes,
                        COALESCE(pg_total_relation_size(to_regclass('trips')), 0) AS trips_bytes,
                        COALESCE(pg_total_relation_size(to_regclass('track_points')), 0) AS track_points_bytes,
                        COALESCE(pg_total_relation_size(to_regclass('leap_session')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('tracker_meta')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('charge_cycles')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('charge_anchors')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('charge_price_configs')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('vehicle_profiles')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('parked_drain_logs')), 0)
                            + COALESCE(pg_total_relation_size(to_regclass('vehicle_health_snapshots')), 0) AS meta_bytes
                    """
                )
                sz_row = cur.fetchone() or {}
                db_bytes = int(sz_row.get("db_bytes") or 0)
                trips_bytes = int(sz_row.get("trips_bytes") or 0)
                pts_bytes = int(sz_row.get("track_points_bytes") or 0)
                meta_bytes = int(sz_row.get("meta_bytes") or 0)
                data_bytes = trips_bytes + pts_bytes + meta_bytes
                free_quota_mb = 512.0
                db_mb = db_bytes / (1024.0 * 1024.0)
                stats["db_size_bytes"] = db_bytes
                stats["db_size_mb"] = round(db_mb, 2)
                stats["data_tables_bytes"] = data_bytes
                stats["data_tables_kb"] = round(data_bytes / 1024.0, 1)
                stats["track_points_kb"] = round(pts_bytes / 1024.0, 1)
                stats["trips_kb"] = round(trips_bytes / 1024.0, 1)
                stats["neon_free_quota_mb"] = free_quota_mb
                stats["neon_free_usage_pct"] = round((db_mb / free_quota_mb) * 100.0, 2)
                stats["neon_remaining_mb"] = round(max(0.0, free_quota_mb - db_mb), 2)

            cur.close()
            return stats

        return self._run_with_retry(_exec)

    # ------------------------------------------------------------ 充后里程与电价配置同步（零经纬度坐标落库）

    @staticmethod
    def _clean_opt_float(val: Any, low: float, high: float) -> Optional[float]:
        if val is None or isinstance(val, bool):
            return None
        try:
            f = float(val)
        except (TypeError, ValueError):
            return None
        if not (f == f) or f < low or f > high:  # NaN / range check
            return None
        return round(f, 4)

    @classmethod
    def _sanitize_energy_slices(cls, raw_slices: Any) -> List[Dict[str, Any]]:
        if not isinstance(raw_slices, list) or not raw_slices:
            return []
        candidates: List[Dict[str, Any]] = []
        for item in raw_slices[:400]:
            if not isinstance(item, dict):
                continue
            s_raw = item.get("s") if item.get("s") is not None else (
                item.get("start_time_ms") if item.get("start_time_ms") is not None else item.get("startEpochMs")
            )
            e_raw = item.get("e") if item.get("e") is not None else (
                item.get("end_time_ms") if item.get("end_time_ms") is not None else item.get("endEpochMs")
            )
            kwh_raw = item.get("kwh") if item.get("kwh") is not None else (
                item.get("energy_kwh") if item.get("energy_kwh") is not None else item.get("energyKwh")
            )
            try:
                s_ms = int(s_raw or 0)
                e_ms = int(e_raw or 0)
            except (TypeError, ValueError):
                continue
            kwh = cls._clean_opt_float(kwh_raw, 0.0001, 200.0)
            if s_ms <= 0 or e_ms <= s_ms or (e_ms - s_ms) > 6 * 3_600_000 or kwh is None:
                continue
            candidates.append({"s": s_ms, "e": e_ms, "kwh": float(kwh)})
        return cls._merge_energy_slice_lists([], candidates)

    @staticmethod
    def _merge_energy_slice_lists(
        old_slices: Optional[List[Dict[str, Any]]],
        inc_slices: Optional[List[Dict[str, Any]]],
    ) -> List[Dict[str, Any]]:
        combined = [x for x in (old_slices or []) + (inc_slices or []) if float(x.get("kwh") or 0.0) >= 0.0005]
        if not combined:
            return []
        combined.sort(key=lambda item: (int(item["s"]), -int(item["e"])))
        merged: List[Dict[str, Any]] = []
        for cur in combined:
            cs, ce, ck = int(cur["s"]), int(cur["e"]), float(cur["kwh"])
            if not merged:
                merged.append({"s": cs, "e": ce, "kwh": round(ck, 4)})
                continue
            prev = merged[-1]
            ps, pe, pk = int(prev["s"]), int(prev["e"]), float(prev["kwh"])
            # 同一时间桶半途增量刷库（时间区间正向重叠）：合并为包络起止与最大累计电量；不重叠分段则独立保留
            if cs < pe and (cs // 300_000) == (ps // 300_000):
                prev["s"] = min(ps, cs)
                prev["e"] = max(pe, ce)
                prev["kwh"] = round(max(pk, ck), 4)
            elif cs == ps and ce == pe:
                prev["kwh"] = round(max(pk, ck), 4)
            else:
                merged.append({"s": cs, "e": ce, "kwh": round(ck, 4)})
        if len(merged) > 288:
            merged = merged[-288:]
        return merged

    @staticmethod
    def _filter_slices_within_window(
        slices: List[Dict[str, Any]],
        start_ms: int,
        end_ms: int,
    ) -> List[Dict[str, Any]]:
        if not slices or start_ms <= 0:
            return slices
        eff_end = max(start_ms, end_ms)
        if eff_end <= start_ms:
            return []
        clipped: List[Dict[str, Any]] = []
        for item in slices:
            s_ms = int(item["s"])
            e_ms = int(item["e"])
            kwh = float(item["kwh"])
            if e_ms <= s_ms or kwh <= 0.0:
                continue
            cs = max(s_ms, start_ms)
            ce = min(e_ms, eff_end)
            if ce <= cs:
                continue
            if cs == s_ms and ce == e_ms:
                clipped.append(item)
            else:
                part_kwh = round(kwh * (float(ce - cs) / float(e_ms - s_ms)), 4)
                if part_kwh >= 0.0005:
                    clipped.append({"s": cs, "e": ce, "kwh": part_kwh})
        return clipped

    @classmethod
    def _sanitize_charge_cycle(cls, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        try:
            start_ms = int(raw.get("start_time_ms") if raw.get("start_time_ms") is not None else (raw.get("startEpochMs") or 0))
            end_raw = raw.get("end_time_ms") if raw.get("end_time_ms") is not None else raw.get("endEpochMs")
            end_ms = max(start_ms, int(end_raw) if end_raw is not None else start_ms)
        except (TypeError, ValueError):
            return None
        energy = cls._clean_opt_float(
            raw.get("energy_kwh") if raw.get("energy_kwh") is not None else raw.get("energyKwh"),
            0.05,
            500.0,
        )
        if start_ms <= 0 or energy is None:
            return None

        is_fast_raw = raw.get("is_fast_charge") if raw.get("is_fast_charge") is not None else raw.get("isFastCharge", False)
        est_raw = raw.get("energy_estimated") if raw.get("energy_estimated") is not None else raw.get("energyEstimated", False)
        soc_est_raw = raw.get("soc_estimated") if raw.get("soc_estimated") is not None else raw.get("socEstimated", False)
        in_prog_raw = raw.get("is_in_progress") if raw.get("is_in_progress") is not None else raw.get("isInProgress", False)

        start_soc = cls._clean_opt_float(
            raw.get("start_soc") if raw.get("start_soc") is not None else raw.get("startSocPercent"),
            0.0,
            100.0,
        )
        end_soc = cls._clean_opt_float(
            raw.get("end_soc") if raw.get("end_soc") is not None else raw.get("endSocPercent"),
            1.0,
            100.0,
        )
        anchor_odo = cls._clean_opt_float(
            raw.get("anchor_odometer_km") if raw.get("anchor_odometer_km") is not None else raw.get("anchorOdometerKm"),
            0.1,
            2_000_000.0,
        )
        settled_km = cls._clean_opt_float(
            raw.get("settled_driven_km") if raw.get("settled_driven_km") is not None else raw.get("settledDrivenKm"),
            0.0,
            50_000.0,
        )
        raw_slices = raw.get("energy_slices") if raw.get("energy_slices") is not None else raw.get("energySlices")
        clean_slices = cls._sanitize_energy_slices(raw_slices)
        return {
            "start_time_ms": start_ms,
            "end_time_ms": end_ms,
            "is_fast_charge": bool(int(is_fast_raw) if isinstance(is_fast_raw, (int, float)) else is_fast_raw),
            "energy_kwh": round(energy, 2),
            "energy_estimated": bool(int(est_raw) if isinstance(est_raw, (int, float)) else est_raw),
            "start_soc": round(start_soc, 1) if start_soc is not None else None,
            "end_soc": round(end_soc, 1) if end_soc is not None else None,
            "soc_estimated": bool(int(soc_est_raw) if isinstance(soc_est_raw, (int, float)) else soc_est_raw),
            "anchor_odometer_km": round(anchor_odo, 1) if anchor_odo is not None else None,
            "settled_driven_km": round(settled_km, 1) if (settled_km is not None and settled_km >= 0.5) else None,
            "is_in_progress": bool(int(in_prog_raw) if isinstance(in_prog_raw, (int, float)) else in_prog_raw),
            "energy_slices": clean_slices,
        }

    @classmethod
    def _sanitize_charge_anchor(cls, vin: str, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        odo = cls._clean_opt_float(
            raw.get("anchor_mileage_km") if raw.get("anchor_mileage_km") is not None else raw.get("anchorMileageKm"),
            0.1,
            2_000_000.0,
        )
        try:
            end_ms = int(
                raw.get("charge_end_ms") if raw.get("charge_end_ms") is not None else (raw.get("chargeEndEpochMs") or 0)
            )
            start_raw = raw.get("charge_start_ms") if raw.get("charge_start_ms") is not None else raw.get("chargeStartEpochMs")
            start_ms = int(start_raw) if (start_raw is not None and int(start_raw) > 0) else None
        except (TypeError, ValueError):
            return None
        if odo is None or end_ms <= 0:
            return None

        start_soc = cls._clean_opt_float(
            raw.get("start_soc") if raw.get("start_soc") is not None else raw.get("startSocPercent"),
            0.0,
            100.0,
        )
        end_soc = cls._clean_opt_float(
            raw.get("charged_to_soc") if raw.get("charged_to_soc") is not None else raw.get("chargedToSocPercent"),
            1.0,
            100.0,
        )
        energy = cls._clean_opt_float(
            raw.get("charged_energy_kwh") if raw.get("charged_energy_kwh") is not None else raw.get("chargedEnergyKwh"),
            0.05,
            500.0,
        )
        approx_raw = raw.get("is_approximate") if raw.get("is_approximate") is not None else raw.get("isApproximate", False)
        in_prog_raw = (
            raw.get("is_in_progress")
            if raw.get("is_in_progress") is not None
            else raw.get("isChargingInProgress", False)
        )
        return {
            "vin": vin,
            "anchor_mileage_km": round(odo, 1),
            "charge_start_ms": start_ms,
            "charge_end_ms": end_ms,
            "start_soc": round(start_soc, 1) if start_soc is not None else None,
            "charged_to_soc": round(end_soc, 1) if end_soc is not None else None,
            "charged_energy_kwh": round(energy, 2) if energy is not None else None,
            "is_approximate": bool(int(approx_raw) if isinstance(approx_raw, (int, float)) else approx_raw),
            "is_in_progress": bool(int(in_prog_raw) if isinstance(in_prog_raw, (int, float)) else in_prog_raw),
        }

    @classmethod
    def _sanitize_pricing_config(cls, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        try:
            updated_at_ms = int(
                raw.get("updated_at_ms") if raw.get("updated_at_ms") is not None else (raw.get("updatedAtMs") or 0)
            )
        except (TypeError, ValueError):
            return None
        if updated_at_ms <= 0:
            return None

        fast_price = cls._clean_opt_float(
            raw.get("default_fast_price") if raw.get("default_fast_price") is not None else raw.get("defaultFastPrice"),
            0.05,
            15.0,
        )
        slow_price = cls._clean_opt_float(
            raw.get("default_slow_price") if raw.get("default_slow_price") is not None else raw.get("defaultSlowPrice"),
            0.05,
            15.0,
        )
        if fast_price is None or slow_price is None:
            return None

        tou_raw = raw.get("slow_tou_config") if raw.get("slow_tou_config") is not None else raw.get("slowTouConfig")
        if not isinstance(tou_raw, dict):
            tou_raw = {}

        def _clean_windows(arr: Any) -> List[Dict[str, str]]:
            if not isinstance(arr, list):
                return []
            out: List[Dict[str, str]] = []
            for item in arr[:12]:
                if not isinstance(item, dict):
                    continue
                s = str(item.get("start") or "").strip()[:5]
                e = str(item.get("end") or "").strip()[:5]
                if re.match(r"^\d{2}:\d{2}$", s) and re.match(r"^\d{2}:\d{2}$", e):
                    out.append({"start": s, "end": e})
            return out

        clean_tou = {
            "enabled": bool(tou_raw.get("enabled", False)),
            "sharpEnabled": bool(tou_raw.get("sharpEnabled", False)),
            "sharpPrice": cls._clean_opt_float(tou_raw.get("sharpPrice"), 0.05, 15.0) or 0.92,
            "sharpWindows": _clean_windows(tou_raw.get("sharpWindows")),
            "peakEnabled": bool(tou_raw.get("peakEnabled", True)),
            "peakPrice": cls._clean_opt_float(tou_raw.get("peakPrice"), 0.05, 15.0) or 0.58,
            "peakWindows": _clean_windows(tou_raw.get("peakWindows")),
            "flatPrice": cls._clean_opt_float(tou_raw.get("flatPrice"), 0.05, 15.0) or slow_price,
            "flatWindows": _clean_windows(tou_raw.get("flatWindows")),
            "valleyEnabled": bool(tou_raw.get("valleyEnabled", True)),
            "valleyPrice": cls._clean_opt_float(tou_raw.get("valleyPrice"), 0.05, 15.0) or 0.38,
            "valleyWindows": _clean_windows(tou_raw.get("valleyWindows")),
        }

        custom_raw = raw.get("custom_prices") if raw.get("custom_prices") is not None else raw.get("customPrices")
        clean_custom: Dict[str, float] = {}
        if isinstance(custom_raw, dict):
            pairs: List[Tuple[int, float]] = []
            for k, v in custom_raw.items():
                try:
                    ts_k = int(str(k).strip())
                except (TypeError, ValueError):
                    continue
                p_v = cls._clean_opt_float(v, 0.05, 15.0)
                if ts_k > 0 and p_v is not None:
                    pairs.append((ts_k, p_v))
            pairs.sort(key=lambda item: item[0], reverse=True)
            for ts_k, p_v in pairs[:200]:
                clean_custom[str(ts_k)] = p_v

        return {
            "updated_at_ms": updated_at_ms,
            "default_fast_price": fast_price,
            "default_slow_price": slow_price,
            "slow_tou_config": clean_tou,
            "custom_prices": clean_custom,
        }

    @staticmethod
    def _is_same_charge_cycle(a: Dict[str, Any], b: Dict[str, Any]) -> bool:
        a_start, a_end = int(a["start_time_ms"]), max(int(a["start_time_ms"]), int(a["end_time_ms"]))
        b_start, b_end = int(b["start_time_ms"]), max(int(b["start_time_ms"]), int(b["end_time_ms"]))
        a_est = bool(a.get("energy_estimated"))
        b_est = bool(b.get("energy_estimated"))
        if (not a_est) and (not b_est):
            # 两条均为官方精确记录：
            # 1) 同笔记录重复上报；
            # 2) 单充电口物理约束：时间区间包含包裹（如充后里程合并整单包裹跳枪子分片）或正向重叠 >= 10 分钟；
            # 相隔不重叠的跳枪两段分片（如 22:00-23:00 与 23:15-06:00）overlap < 0 且互不包含，保持独立不误合。
            if abs(a_start - b_start) <= 5 * 60_000 and abs(a_end - b_end) <= 10 * 60_000:
                return True
            a_contains_b = a_start <= b_start + 5 * 60_000 and a_end >= b_end - 5 * 60_000
            b_contains_a = b_start <= a_start + 5 * 60_000 and b_end >= a_end - 5 * 60_000
            if a_contains_b or b_contains_a:
                return True
            overlap_ms = min(a_end, b_end) - max(a_start, b_start)
            return overlap_ms >= 10 * 60_000

        if abs(a_start - b_start) <= 25 * 60_000:
            return True
        if abs(a_end - b_end) <= 30 * 60_000:
            return True
        overlap_time = a_start <= b_end + 2 * 3_600_000 and a_end >= b_start - 2 * 3_600_000
        if overlap_time:
            return True
        a_odo = a.get("anchor_odometer_km")
        b_odo = b.get("anchor_odometer_km")
        if (
            a_odo is not None
            and b_odo is not None
            and abs(float(a_odo) - float(b_odo)) <= 0.5
            and abs(a_end - b_end) <= 24 * 3_600_000
        ):
            return True
        return False

    @staticmethod
    def _merge_charge_cycle_pair(old: Dict[str, Any], inc: Dict[str, Any]) -> Dict[str, Any]:
        old_exact = (not bool(old.get("energy_estimated"))) and float(old.get("energy_kwh") or 0.0) > 0.0
        inc_exact = (not bool(inc.get("energy_estimated"))) and float(inc.get("energy_kwh") or 0.0) > 0.0

        if inc_exact and not old_exact:
            start_ms = int(inc["start_time_ms"])
            end_ms = int(inc["end_time_ms"])
            is_fast = bool(inc["is_fast_charge"])
            energy_kwh = float(inc["energy_kwh"])
            energy_estimated = False
        elif old_exact and not inc_exact:
            start_ms = int(old["start_time_ms"])
            end_ms = int(old["end_time_ms"])
            is_fast = bool(old["is_fast_charge"])
            energy_kwh = float(old["energy_kwh"])
            energy_estimated = False
        elif old_exact and inc_exact:
            start_ms = min(int(old["start_time_ms"]), int(inc["start_time_ms"]))
            end_ms = max(start_ms, int(old["end_time_ms"]), int(inc["end_time_ms"]))
            energy_kwh = max(float(old["energy_kwh"]), float(inc["energy_kwh"]))
            is_fast = bool(inc["is_fast_charge"]) if float(inc["energy_kwh"]) >= float(old["energy_kwh"]) else bool(old["is_fast_charge"])
            energy_estimated = False
        else:
            if abs(int(old["start_time_ms"]) - int(inc["start_time_ms"])) <= 60 * 60_000:
                start_ms = min(int(old["start_time_ms"]), int(inc["start_time_ms"]))
            else:
                start_ms = int(inc["start_time_ms"]) if int(inc["end_time_ms"]) >= int(old["end_time_ms"]) else int(old["start_time_ms"])
            end_ms = max(start_ms, int(old["end_time_ms"]), int(inc["end_time_ms"]))
            energy_kwh = max(float(old["energy_kwh"]), float(inc["energy_kwh"]))
            is_fast = bool(inc["is_fast_charge"] or old["is_fast_charge"])
            energy_estimated = True

        if not energy_estimated:
            is_in_progress = False
        elif int(inc["end_time_ms"]) > int(old["end_time_ms"]) + 60_000:
            is_in_progress = bool(inc.get("is_in_progress", False))
        elif int(old["end_time_ms"]) > int(inc["end_time_ms"]) + 60_000:
            is_in_progress = bool(old.get("is_in_progress", False))
        else:
            is_in_progress = bool(old.get("is_in_progress", False)) and bool(inc.get("is_in_progress", False))

        old_odo = old.get("anchor_odometer_km")
        inc_odo = inc.get("anchor_odometer_km")
        if old_odo is not None and inc_odo is not None:
            if abs(float(old_odo) - float(inc_odo)) <= 0.5:
                anchor_odo: Optional[float] = max(float(old_odo), float(inc_odo))
            elif inc_exact and not old_exact:
                anchor_odo = float(inc_odo)
            elif old_exact and not inc_exact:
                anchor_odo = float(old_odo)
            else:
                anchor_odo = float(inc_odo) if int(inc["end_time_ms"]) >= int(old["end_time_ms"]) else float(old_odo)
        else:
            anchor_odo = float(inc_odo) if inc_odo is not None else (float(old_odo) if old_odo is not None else None)

        old_s, old_e, old_soc_est = old.get("start_soc"), old.get("end_soc"), bool(old.get("soc_estimated", False))
        inc_s, inc_e, inc_soc_est = inc.get("start_soc"), inc.get("end_soc"), bool(inc.get("soc_estimated", False))
        old_has_soc = old_s is not None or old_e is not None
        inc_has_soc = inc_s is not None or inc_e is not None

        if inc_has_soc and (not inc_soc_est) and (not old_has_soc or old_soc_est):
            start_soc = inc_s if inc_s is not None else old_s
            end_soc = inc_e if inc_e is not None else old_e
            soc_estimated = False
        elif old_has_soc and (not old_soc_est) and (not inc_has_soc or inc_soc_est):
            start_soc = old_s if old_s is not None else inc_s
            end_soc = old_e if old_e is not None else inc_e
            soc_estimated = False
        else:
            start_soc = (
                min(float(old_s), float(inc_s))
                if (old_s is not None and inc_s is not None)
                else (inc_s if inc_s is not None else old_s)
            )
            end_soc = (
                max(float(old_e), float(inc_e))
                if (old_e is not None and inc_e is not None)
                else (inc_e if inc_e is not None else old_e)
            )
            soc_estimated = (old_soc_est and inc_soc_est) if (old_has_soc and inc_has_soc) else (inc_soc_est if inc_has_soc else old_soc_est)

        if start_soc is not None and end_soc is not None and float(start_soc) >= float(end_soc):
            if inc_s is not None and inc_e is not None and float(inc_s) < float(inc_e):
                start_soc, end_soc = inc_s, inc_e
            elif old_s is not None and old_e is not None and float(old_s) < float(old_e):
                start_soc, end_soc = old_s, old_e
            else:
                start_soc = None

        old_settled = old.get("settled_driven_km")
        inc_settled = inc.get("settled_driven_km")
        settled_km = inc_settled if (inc_settled is not None and float(inc_settled) >= 0.5) else old_settled
        merged_slices = TrackerDatabase._merge_energy_slice_lists(old.get("energy_slices"), inc.get("energy_slices"))
        if not energy_estimated:
            merged_slices = TrackerDatabase._filter_slices_within_window(merged_slices, start_ms, end_ms)

        return {
            "start_time_ms": start_ms,
            "end_time_ms": end_ms,
            "is_fast_charge": is_fast,
            "energy_kwh": round(energy_kwh, 2),
            "energy_estimated": energy_estimated,
            "start_soc": round(float(start_soc), 1) if start_soc is not None else None,
            "end_soc": round(float(end_soc), 1) if end_soc is not None else None,
            "soc_estimated": soc_estimated,
            "anchor_odometer_km": round(float(anchor_odo), 1) if anchor_odo is not None else None,
            "settled_driven_km": round(float(settled_km), 1) if (settled_km is not None and float(settled_km) >= 0.5) else None,
            "is_in_progress": is_in_progress,
            "energy_slices": merged_slices,
        }

    @staticmethod
    def _merge_charge_anchor(old: Optional[Dict[str, Any]], inc: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
        if old is None:
            return inc
        if inc is None:
            return old

        old_approx = bool(old.get("is_approximate", False))
        inc_approx = bool(inc.get("is_approximate", False))
        old_odo = float(old["anchor_mileage_km"])
        inc_odo = float(inc["anchor_mileage_km"])
        old_end = int(old["charge_end_ms"])
        inc_end = int(inc["charge_end_ms"])

        same_spot = abs(old_odo - inc_odo) <= 0.5 and abs(old_end - inc_end) <= 12 * 3_600_000
        if same_spot:
            if old_approx and not inc_approx:
                return inc
            if inc_approx and not old_approx:
                merged_same = dict(old)
                if merged_same.get("charged_energy_kwh") is None and inc.get("charged_energy_kwh") is not None:
                    merged_same["charged_energy_kwh"] = inc["charged_energy_kwh"]
                return merged_same

            s_soc_candidates = [v for v in (old.get("start_soc"), inc.get("start_soc")) if v is not None]
            e_soc_candidates = [v for v in (old.get("charged_to_soc"), inc.get("charged_to_soc")) if v is not None]
            e_soc = max(e_soc_candidates) if e_soc_candidates else None
            s_soc = min(s_soc_candidates) if s_soc_candidates else None
            if s_soc is not None and e_soc is not None and float(s_soc) >= float(e_soc):
                s_soc = inc.get("start_soc") if (inc.get("start_soc") is not None and float(inc["start_soc"]) < float(e_soc)) else None

            s_ts_candidates = [int(v) for v in (old.get("charge_start_ms"), inc.get("charge_start_ms")) if v is not None and int(v) > 0]
            energy = inc.get("charged_energy_kwh") if inc.get("charged_energy_kwh") is not None else old.get("charged_energy_kwh")
            if old.get("charged_energy_kwh") is not None and inc.get("charged_energy_kwh") is not None:
                energy = inc["charged_energy_kwh"] if inc_end >= old_end else old["charged_energy_kwh"]

            if inc_end > old_end + 60_000:
                in_prog = bool(inc.get("is_in_progress", False))
            elif old_end > inc_end + 60_000:
                in_prog = bool(old.get("is_in_progress", False))
            else:
                in_prog = bool(old.get("is_in_progress", False)) and bool(inc.get("is_in_progress", False))

            return {
                "vin": old["vin"],
                "anchor_mileage_km": round(max(old_odo, inc_odo), 1),
                "charge_start_ms": min(s_ts_candidates) if s_ts_candidates else None,
                "charge_end_ms": max(old_end, inc_end),
                "start_soc": round(float(s_soc), 1) if s_soc is not None else None,
                "charged_to_soc": round(float(e_soc), 1) if e_soc is not None else None,
                "charged_energy_kwh": energy,
                "is_approximate": old_approx and inc_approx,
                "is_in_progress": in_prog,
            }

        # 非同一位置充电：真实锚点优先，或显著更新的充电周期胜出
        if inc_approx and not old_approx:
            if inc_end > old_end + 30 * 60_000 and inc_odo > old_odo + 0.5:
                return inc
            return old
        if old_approx and not inc_approx:
            if old_end > inc_end + 30 * 60_000 and old_odo > inc_odo + 0.5:
                return old
            return inc
        if inc_odo > old_odo + 0.5 or inc_end > old_end + 15 * 60_000:
            return inc
        return old

    @classmethod
    def _row_to_cycle_dict(cls, row: Any) -> Dict[str, Any]:
        d = dict(row)
        raw_slices_str = d.get("energy_slices_json")
        parsed_slices: List[Dict[str, Any]] = []
        if isinstance(raw_slices_str, str) and raw_slices_str.strip():
            try:
                parsed_slices = cls._sanitize_energy_slices(json.loads(raw_slices_str))
            except Exception:
                parsed_slices = []
        return {
            "start_time_ms": int(d["start_time_ms"]),
            "end_time_ms": int(d["end_time_ms"]),
            "is_fast_charge": bool(d["is_fast_charge"]),
            "energy_kwh": float(d["energy_kwh"]),
            "energy_estimated": bool(d["energy_estimated"]),
            "start_soc": float(d["start_soc"]) if d.get("start_soc") is not None else None,
            "end_soc": float(d["end_soc"]) if d.get("end_soc") is not None else None,
            "soc_estimated": bool(d.get("soc_estimated", 0)),
            "anchor_odometer_km": float(d["anchor_odometer_km"]) if d.get("anchor_odometer_km") is not None else None,
            "settled_driven_km": float(d["settled_driven_km"]) if d.get("settled_driven_km") is not None else None,
            "is_in_progress": bool(d.get("is_in_progress", 0)),
            "energy_slices": parsed_slices,
        }

    @staticmethod
    def _row_to_anchor_dict(row: Any) -> Dict[str, Any]:
        d = dict(row)
        return {
            "vin": str(d["vin"]),
            "anchor_mileage_km": float(d["anchor_mileage_km"]),
            "charge_start_ms": int(d["charge_start_ms"]) if d.get("charge_start_ms") is not None else None,
            "charge_end_ms": int(d["charge_end_ms"]),
            "start_soc": float(d["start_soc"]) if d.get("start_soc") is not None else None,
            "charged_to_soc": float(d["charged_to_soc"]) if d.get("charged_to_soc") is not None else None,
            "charged_energy_kwh": float(d["charged_energy_kwh"]) if d.get("charged_energy_kwh") is not None else None,
            "is_approximate": bool(d.get("is_approximate", 0)),
            "is_in_progress": bool(d.get("is_in_progress", 0)),
        }

    def get_charge_ledger(self, vin: str, max_cycles: int = 2000) -> Dict[str, Any]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            return {"vin": "", "anchor": None, "cycles": [], "pricing": None}
        safe_limit = max(1, min(int(max_cycles), self.MAX_STORED_CHARGE_CYCLES))

        def _exec(conn: Any) -> Dict[str, Any]:
            cur = conn.cursor()
            cur.execute(
                self._sql("SELECT * FROM charge_anchors WHERE vin = %s"),
                (clean_vin,),
            )
            anchor_row = cur.fetchone()
            anchor = self._row_to_anchor_dict(anchor_row) if anchor_row else None

            cur.execute(
                self._sql(
                    """
                    SELECT * FROM charge_cycles
                    WHERE vin = %s
                    ORDER BY start_time_ms DESC
                    LIMIT %s
                    """
                ),
                (clean_vin, safe_limit),
            )
            cycles = [self._row_to_cycle_dict(r) for r in cur.fetchall()]

            cur.execute(
                self._sql("SELECT config_cipher, updated_at_ms FROM charge_price_configs WHERE vin = %s"),
                (clean_vin,),
            )
            price_row = cur.fetchone()
            pricing: Optional[Dict[str, Any]] = None
            if price_row:
                try:
                    pricing = self.cipher.decrypt_json(str(price_row["config_cipher"]))
                except Exception:
                    pricing = None
            cur.close()
            return {"vin": clean_vin, "anchor": anchor, "cycles": cycles, "pricing": pricing}

        return self._run_with_retry(_exec)

    def sync_charge_ledger(
        self,
        vin: str,
        anchor: Optional[Dict[str, Any]] = None,
        cycles: Optional[List[Dict[str, Any]]] = None,
        pricing: Optional[Dict[str, Any]] = None,
        max_cycles: int = 2000,
    ) -> Dict[str, Any]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            raise ValueError("vin 不能为空")
        response_limit = max(1, min(int(max_cycles), self.MAX_STORED_CHARGE_CYCLES))
        storage_cap = self.MAX_STORED_CHARGE_CYCLES

        clean_anchor = self._sanitize_charge_anchor(clean_vin, anchor) if isinstance(anchor, dict) else None
        clean_cycles = (
            [c for c in (self._sanitize_charge_cycle(item) for item in cycles) if c is not None]
            if isinstance(cycles, list)
            else []
        )
        clean_pricing = self._sanitize_pricing_config(pricing) if isinstance(pricing, dict) else None
        ts_now = now_ms()

        def _exec(conn: Any) -> Dict[str, Any]:
            cur = conn.cursor()
            cur.execute(
                self._sql("SELECT * FROM charge_anchors WHERE vin = %s"),
                (clean_vin,),
            )
            anchor_row = cur.fetchone()
            stored_anchor = self._row_to_anchor_dict(anchor_row) if anchor_row else None

            cur.execute(
                self._sql(
                    """
                    SELECT * FROM charge_cycles
                    WHERE vin = %s
                    ORDER BY start_time_ms ASC
                    """
                ),
                (clean_vin,),
            )
            working: List[Dict[str, Any]] = [self._row_to_cycle_dict(r) for r in cur.fetchall()]

            cycles_changed = False
            for inc in sorted(clean_cycles, key=lambda x: int(x["start_time_ms"])):
                matching_indices = [
                    idx for idx, existing in enumerate(working) if self._is_same_charge_cycle(existing, inc)
                ]
                if not matching_indices:
                    working.append(inc)
                    cycles_changed = True
                else:
                    primary_idx = matching_indices[0]
                    merged = self._merge_charge_cycle_pair(working[primary_idx], inc)
                    for extra_idx in matching_indices[1:]:
                        merged = self._merge_charge_cycle_pair(working[extra_idx], merged)
                    if merged != working[primary_idx] or len(matching_indices) > 1:
                        working[primary_idx] = merged
                        for dup_idx in reversed(matching_indices[1:]):
                            working.pop(dup_idx)
                        cycles_changed = True

            if working:
                working.sort(key=lambda x: int(x["start_time_ms"]))
                if len(working) > storage_cap:
                    working = working[-storage_cap:]
                    cycles_changed = True

                # 仅在有效补能（>= 1.5 kWh）之间封账充后里程，防止 < 1.5 kWh 的短暂补电打断相邻有效周期的里程差
                effective_indices = [
                    idx for idx, c in enumerate(working) if float(c.get("energy_kwh") or 0.0) >= 1.5
                ]
                for pos, idx in enumerate(effective_indices):
                    cur_c = working[idx]
                    is_last_effective = pos == len(effective_indices) - 1
                    if is_last_effective:
                        if cur_c.get("settled_driven_km") is not None:
                            cur_c = {**cur_c, "settled_driven_km": None}
                            working[idx] = cur_c
                            cycles_changed = True
                    else:
                        nxt_c = working[effective_indices[pos + 1]]
                        cur_odo = cur_c.get("anchor_odometer_km")
                        nxt_odo = nxt_c.get("anchor_odometer_km")
                        sealed = cur_c.get("settled_driven_km")
                        if cur_odo is not None and nxt_odo is not None:
                            delta = round(float(nxt_odo) - float(cur_odo), 1)
                            if delta >= 0.5:
                                sealed = delta
                        if sealed != cur_c.get("settled_driven_km") or cur_c.get("is_in_progress"):
                            cur_c = {**cur_c, "settled_driven_km": sealed, "is_in_progress": False}
                            working[idx] = cur_c
                            cycles_changed = True

            if cycles_changed:
                cur.execute(self._sql("DELETE FROM charge_cycles WHERE vin = %s"), (clean_vin,))
                for item in working:
                    cur.execute(
                        self._sql(
                            """
                            INSERT INTO charge_cycles (
                                vin, start_time_ms, end_time_ms, is_fast_charge,
                                energy_kwh, energy_estimated, start_soc, end_soc,
                                soc_estimated, anchor_odometer_km, settled_driven_km,
                                is_in_progress, energy_slices_json, updated_at_ms
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                            """
                        ),
                        (
                            clean_vin,
                            int(item["start_time_ms"]),
                            int(item["end_time_ms"]),
                            1 if item.get("is_fast_charge") else 0,
                            float(item["energy_kwh"]),
                            1 if item.get("energy_estimated") else 0,
                            item.get("start_soc"),
                            item.get("end_soc"),
                            1 if item.get("soc_estimated") else 0,
                            item.get("anchor_odometer_km"),
                            item.get("settled_driven_km"),
                            1 if item.get("is_in_progress") else 0,
                            json.dumps(item["energy_slices"], separators=(",", ":")) if item.get("energy_slices") else None,
                            ts_now,
                        ),
                    )

            merged_anchor = self._merge_charge_anchor(stored_anchor, clean_anchor)
            effective_latest = next(
                (c for c in reversed(working) if float(c.get("energy_kwh") or 0.0) >= 1.5 and c.get("anchor_odometer_km") is not None),
                None,
            )
            if effective_latest is not None:
                derived_anchor = {
                    "vin": clean_vin,
                    "anchor_mileage_km": float(effective_latest["anchor_odometer_km"]),
                    "charge_start_ms": int(effective_latest["start_time_ms"]),
                    "charge_end_ms": int(effective_latest["end_time_ms"]),
                    "start_soc": effective_latest.get("start_soc"),
                    "charged_to_soc": effective_latest.get("end_soc"),
                    "charged_energy_kwh": float(effective_latest["energy_kwh"]),
                    "is_approximate": False,
                    "is_in_progress": bool(effective_latest.get("is_in_progress", False)),
                }
                merged_anchor = self._merge_charge_anchor(merged_anchor, derived_anchor)

            if merged_anchor is not None and merged_anchor != stored_anchor:
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO charge_anchors (
                            vin, anchor_mileage_km, charge_start_ms, charge_end_ms,
                            start_soc, charged_to_soc, charged_energy_kwh,
                            is_approximate, is_in_progress, updated_at_ms
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (vin) DO UPDATE SET
                            anchor_mileage_km = EXCLUDED.anchor_mileage_km,
                            charge_start_ms = EXCLUDED.charge_start_ms,
                            charge_end_ms = EXCLUDED.charge_end_ms,
                            start_soc = EXCLUDED.start_soc,
                            charged_to_soc = EXCLUDED.charged_to_soc,
                            charged_energy_kwh = EXCLUDED.charged_energy_kwh,
                            is_approximate = EXCLUDED.is_approximate,
                            is_in_progress = EXCLUDED.is_in_progress,
                            updated_at_ms = EXCLUDED.updated_at_ms
                        """
                    ),
                    (
                        clean_vin,
                        float(merged_anchor["anchor_mileage_km"]),
                        merged_anchor.get("charge_start_ms"),
                        int(merged_anchor["charge_end_ms"]),
                        merged_anchor.get("start_soc"),
                        merged_anchor.get("charged_to_soc"),
                        merged_anchor.get("charged_energy_kwh"),
                        1 if merged_anchor.get("is_approximate") else 0,
                        1 if merged_anchor.get("is_in_progress") else 0,
                        ts_now,
                    ),
                )

            cur.execute(
                self._sql("SELECT config_cipher, updated_at_ms FROM charge_price_configs WHERE vin = %s"),
                (clean_vin,),
            )
            price_row = cur.fetchone()
            final_pricing: Optional[Dict[str, Any]] = None
            stored_price_ts = int(price_row["updated_at_ms"] or 0) if price_row else 0
            if price_row:
                try:
                    final_pricing = self.cipher.decrypt_json(str(price_row["config_cipher"]))
                except Exception:
                    final_pricing = None
                    stored_price_ts = 0

            if clean_pricing is not None and int(clean_pricing["updated_at_ms"]) > stored_price_ts:
                cipher_text = self.cipher.encrypt_json(clean_pricing)
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO charge_price_configs (vin, config_cipher, updated_at_ms)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (vin) DO UPDATE SET
                            config_cipher = EXCLUDED.config_cipher,
                            updated_at_ms = EXCLUDED.updated_at_ms
                        """
                    ),
                    (clean_vin, cipher_text, int(clean_pricing["updated_at_ms"])),
                )
                final_pricing = clean_pricing

            cur.close()
            cycles_desc = list(reversed(working))[:response_limit]
            return {
                "vin": clean_vin,
                "anchor": merged_anchor,
                "cycles": cycles_desc,
                "pricing": final_pricing,
            }

        with self._write_lock:
            return self._run_with_retry(_exec)

    # ------------------------------------------------------------ 行程地名共享、爱车档案、驻车掉电与每日胎压/温控快照

    def update_trip_locations(self, vin: str, items: List[Dict[str, Any]]) -> int:
        """批量回填已解析的起终点短地名（供家人手机免配高德 Key 直接共享显示）。"""
        clean_vin = (vin or "").strip()
        if not isinstance(items, list) or not items:
            return 0
        ts_now = now_ms()

        def _clean_loc(val: Any) -> Optional[str]:
            if val is None or isinstance(val, bool):
                return None
            txt = str(val).strip()
            return txt[:80] if txt else None

        prepared: List[Tuple[int, Optional[str], Optional[str], bool]] = []
        for raw in items[:100]:
            if not isinstance(raw, dict):
                continue
            try:
                tid = int(raw.get("trip_id") if raw.get("trip_id") is not None else (raw.get("tripId") or 0))
            except (TypeError, ValueError):
                continue
            if tid <= 0:
                continue
            s_loc = _clean_loc(raw.get("start_location") if raw.get("start_location") is not None else raw.get("startLocation"))
            e_loc = _clean_loc(raw.get("end_location") if raw.get("end_location") is not None else raw.get("endLocation"))
            if s_loc is None and e_loc is None:
                continue
            overwrite = bool(raw.get("overwrite", False))
            prepared.append((tid, s_loc, e_loc, overwrite))

        if not prepared:
            return 0

        def _exec(conn: Any) -> int:
            cur = conn.cursor()
            updated_count = 0
            for tid, s_loc, e_loc, overwrite in prepared:
                set_clauses: List[str] = []
                set_params: List[Any] = []
                where_missing_clauses: List[str] = []

                if s_loc is not None:
                    if overwrite:
                        set_clauses.append("start_location = %s")
                        set_params.append(s_loc)
                    else:
                        set_clauses.append("start_location = COALESCE(NULLIF(start_location, ''), %s)")
                        set_params.append(s_loc)
                        where_missing_clauses.append("(start_location IS NULL OR start_location = '')")
                if e_loc is not None:
                    if overwrite:
                        set_clauses.append("end_location = %s")
                        set_params.append(e_loc)
                    else:
                        set_clauses.append("end_location = COALESCE(NULLIF(end_location, ''), %s)")
                        set_params.append(e_loc)
                        where_missing_clauses.append("(end_location IS NULL OR end_location = '')")

                if not set_clauses:
                    continue

                set_clauses.append("updated_at_ms = %s")
                set_params.append(ts_now)

                where_clauses = ["id = %s"]
                where_params: List[Any] = [tid]
                if not overwrite and where_missing_clauses:
                    where_clauses.append("(" + " OR ".join(where_missing_clauses) + ")")
                if clean_vin:
                    where_clauses.append("vin = %s")
                    where_params.append(clean_vin)

                sql = f"UPDATE trips SET {', '.join(set_clauses)} WHERE {' AND '.join(where_clauses)}"
                cur.execute(self._sql(sql), tuple(set_params + where_params))
                if cur.rowcount > 0:
                    updated_count += 1
            cur.close()
            return updated_count

        updated = self._run_with_retry(_exec)
        if updated > 0 and clean_vin:
            with self._lock:
                cached = self._active_trip_by_vin.get(clean_vin)
                if cached is not None:
                    for tid, s_loc, e_loc, overwrite in prepared:
                        if int(cached.get("id") or 0) == tid:
                            patched = dict(cached)
                            if s_loc and (overwrite or not patched.get("start_location")):
                                patched["start_location"] = s_loc
                            if e_loc and (overwrite or not patched.get("end_location")):
                                patched["end_location"] = e_loc
                            self._active_trip_by_vin[clean_vin] = patched
        return updated

    @classmethod
    def _sanitize_vehicle_profile(cls, raw: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        try:
            updated_at_ms = int(
                raw.get("updated_at_ms") if raw.get("updated_at_ms") is not None else (raw.get("updatedAtMs") or 0)
            )
        except (TypeError, ValueError):
            return None
        if updated_at_ms <= 0:
            return None

        def _s(key_snake: str, key_camel: str, max_len: int = 48) -> str:
            val = raw.get(key_snake) if raw.get(key_snake) is not None else raw.get(key_camel)
            if val is None or isinstance(val, bool):
                return ""
            return str(val).strip()[:max_len]

        power_raw = _s("power_type", "powerType", 24).lower()
        power_type = power_raw if power_raw in ("pure_electric", "range_extender") else ""

        battery_cap = cls._clean_opt_float(
            raw.get("battery_capacity_kwh") if raw.get("battery_capacity_kwh") is not None else raw.get("batteryCapacityKwh"),
            10.0,
            200.0,
        )
        fuel_tank = cls._clean_opt_float(
            raw.get("fuel_tank_liters") if raw.get("fuel_tank_liters") is not None else raw.get("fuelTankLiters"),
            10.0,
            120.0,
        )
        fuel_price = cls._clean_opt_float(
            raw.get("fuel_price") if raw.get("fuel_price") is not None else raw.get("fuelPrice"),
            3.0,
            20.0,
        )
        nick_explicit_raw = (
            raw.get("nickname_explicit")
            if raw.get("nickname_explicit") is not None
            else raw.get("nicknameExplicit", False)
        )
        return {
            "updated_at_ms": updated_at_ms,
            "model_year": _s("model_year", "modelYear", 24),
            "power_type": power_type,
            "model": _s("model", "model", 32),
            "color": _s("color", "color", 32),
            "nickname": _s("nickname", "nickname", 32),
            "nickname_explicit": bool(int(nick_explicit_raw) if isinstance(nick_explicit_raw, (int, float)) else nick_explicit_raw),
            "battery_capacity_kwh": round(battery_cap, 2) if battery_cap is not None else None,
            "fuel_tank_liters": round(fuel_tank, 1) if fuel_tank is not None else None,
            "fuel_price": round(fuel_price, 2) if fuel_price is not None else None,
        }

    def get_vehicle_profile(self, vin: str) -> Optional[Dict[str, Any]]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            return None

        def _exec(conn: Any) -> Optional[Dict[str, Any]]:
            cur = conn.cursor()
            cur.execute(
                self._sql("SELECT profile_cipher FROM vehicle_profiles WHERE vin = %s"),
                (clean_vin,),
            )
            row = cur.fetchone()
            cur.close()
            if not row:
                return None
            try:
                return self.cipher.decrypt_json(str(row["profile_cipher"]))
            except Exception:
                return None

        return self._run_with_retry(_exec)

    def get_cached_battery_capacity_kwh(self, vin: str) -> Optional[float]:
        """读取用户已同步的精准电池容量（带写穿透内存缓存，仅在确实需要落盘计算度数时按需查询一次）。"""
        clean_vin = (vin or "").strip()
        if not clean_vin:
            return None
        with self._lock:
            if clean_vin in self._profile_cap_by_vin:
                return self._profile_cap_by_vin[clean_vin]
        prof = self.get_vehicle_profile(clean_vin)
        cap = (
            float(prof["battery_capacity_kwh"])
            if (isinstance(prof, dict) and prof.get("battery_capacity_kwh") is not None)
            else None
        )
        with self._lock:
            self._profile_cap_by_vin[clean_vin] = cap
        return cap

    def sync_vehicle_profile(self, vin: str, profile: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            raise ValueError("vin 不能为空")
        clean_inc = self._sanitize_vehicle_profile(profile) if isinstance(profile, dict) else None

        def _exec(conn: Any) -> Dict[str, Any]:
            cur = conn.cursor()
            cur.execute(
                self._sql("SELECT profile_cipher, updated_at_ms FROM vehicle_profiles WHERE vin = %s"),
                (clean_vin,),
            )
            row = cur.fetchone()
            stored: Optional[Dict[str, Any]] = None
            stored_ts = int(row["updated_at_ms"] or 0) if row else 0
            if row:
                try:
                    stored = self.cipher.decrypt_json(str(row["profile_cipher"]))
                except Exception:
                    stored = None
                    stored_ts = 0

            final_profile = stored
            if clean_inc is not None and int(clean_inc["updated_at_ms"]) > stored_ts:
                # 若新提交的某项外观/能耗字段为空而旧档案已有值，平滑继承非空字段；
                # 仅当客户端显式标明 nickname_explicit=True 时才允许用 "" 清空云端已有昵称，防止新手机确认动力类型时误清空车主昵称
                merged_profile = dict(clean_inc)
                if stored is not None:
                    for opt_key in ("model_year", "power_type", "model", "color", "battery_capacity_kwh", "fuel_tank_liters", "fuel_price"):
                        if not merged_profile.get(opt_key) and stored.get(opt_key):
                            merged_profile[opt_key] = stored[opt_key]
                    if (not merged_profile.get("nickname")) and (not merged_profile.get("nickname_explicit")) and stored.get("nickname"):
                        merged_profile["nickname"] = stored["nickname"]
                cipher_text = self.cipher.encrypt_json(merged_profile)
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO vehicle_profiles (vin, profile_cipher, updated_at_ms)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (vin) DO UPDATE SET
                            profile_cipher = EXCLUDED.profile_cipher,
                            updated_at_ms = EXCLUDED.updated_at_ms
                        """
                    ),
                    (clean_vin, cipher_text, int(merged_profile["updated_at_ms"])),
                )
                final_profile = merged_profile

            cur.close()
            return {"vin": clean_vin, "profile": final_profile}

        with self._write_lock:
            result = self._run_with_retry(_exec)
        prof_res = result.get("profile")
        if isinstance(prof_res, dict):
            with self._lock:
                self._profile_cap_by_vin[clean_vin] = (
                    float(prof_res["battery_capacity_kwh"])
                    if prof_res.get("battery_capacity_kwh") is not None
                    else None
                )
        return result

    def record_parked_drain(
        self,
        vin: str,
        start_time_ms: int,
        end_time_ms: int,
        start_soc: float,
        end_soc: float,
        energy_kwh: float,
        sentry_active_ratio: float = 0.0,
        min_battery_temp_c: Optional[float] = None,
        odometer_km: Optional[float] = None,
        max_logs: int = 200,
    ) -> Optional[int]:
        """落盘单次有效驻车待机掉电记录（零经纬度坐标，按 start_time_ms 幂等防重）。"""
        clean_vin = (vin or "").strip()
        if not clean_vin or end_time_ms <= start_time_ms:
            return None
        dur_h = round((end_time_ms - start_time_ms) / 3_600_000.0, 2)
        soc_drop = round(float(start_soc) - float(end_soc), 1)
        if dur_h < 1.0 or soc_drop < 0.5 or energy_kwh <= 0.0:
            return None
        ratio = round(max(0.0, min(1.0, float(sentry_active_ratio))), 2)
        ts_now = now_ms()

        def _exec(conn: Any) -> int:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT id FROM parked_drain_logs
                    WHERE vin = %s AND ABS(start_time_ms - %s) <= 600000
                    LIMIT 1
                    """
                ),
                (clean_vin, int(start_time_ms)),
            )
            existing = cur.fetchone()
            if existing:
                row_id = int(existing["id"])
                cur.execute(
                    self._sql(
                        """
                        UPDATE parked_drain_logs SET
                            end_time_ms = %s,
                            duration_hours = %s,
                            start_soc = %s,
                            end_soc = %s,
                            soc_drop_pct = %s,
                            energy_kwh = %s,
                            sentry_active_ratio = %s,
                            min_battery_temp_c = COALESCE(%s, min_battery_temp_c),
                            odometer_km = COALESCE(%s, odometer_km)
                        WHERE id = %s
                        """
                    ),
                    (
                        int(end_time_ms),
                        dur_h,
                        round(float(start_soc), 1),
                        round(float(end_soc), 1),
                        soc_drop,
                        round(float(energy_kwh), 2),
                        ratio,
                        min_battery_temp_c,
                        odometer_km,
                        row_id,
                    ),
                )
            else:
                if self.is_sqlite:
                    cur.execute(
                        """
                        INSERT INTO parked_drain_logs (
                            vin, start_time_ms, end_time_ms, duration_hours,
                            start_soc, end_soc, soc_drop_pct, energy_kwh,
                            sentry_active_ratio, min_battery_temp_c, odometer_km, created_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            clean_vin,
                            int(start_time_ms),
                            int(end_time_ms),
                            dur_h,
                            round(float(start_soc), 1),
                            round(float(end_soc), 1),
                            soc_drop,
                            round(float(energy_kwh), 2),
                            ratio,
                            min_battery_temp_c,
                            odometer_km,
                            ts_now,
                        ),
                    )
                    row_id = int(cur.lastrowid)
                else:
                    cur.execute(
                        """
                        INSERT INTO parked_drain_logs (
                            vin, start_time_ms, end_time_ms, duration_hours,
                            start_soc, end_soc, soc_drop_pct, energy_kwh,
                            sentry_active_ratio, min_battery_temp_c, odometer_km, created_at_ms
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        (
                            clean_vin,
                            int(start_time_ms),
                            int(end_time_ms),
                            dur_h,
                            round(float(start_soc), 1),
                            round(float(end_soc), 1),
                            soc_drop,
                            round(float(energy_kwh), 2),
                            ratio,
                            min_battery_temp_c,
                            odometer_km,
                            ts_now,
                        ),
                    )
                    row_id = int(cur.fetchone()["id"])

                # 滚动保留最近 max_logs 条
                cur.execute(
                    self._sql(
                        """
                        DELETE FROM parked_drain_logs
                        WHERE vin = %s AND id NOT IN (
                            SELECT id FROM parked_drain_logs
                            WHERE vin = %s
                            ORDER BY start_time_ms DESC
                            LIMIT %s
                        )
                        """
                    ),
                    (clean_vin, clean_vin, max(10, int(max_logs))),
                )
            cur.close()
            return row_id

        with self._write_lock:
            return self._run_with_retry(_exec)

    def list_parked_drains(self, vin: str, limit: int = 100) -> List[Dict[str, Any]]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            return []
        safe_limit = max(1, min(int(limit), 200))

        def _exec(conn: Any) -> List[Dict[str, Any]]:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT * FROM parked_drain_logs
                    WHERE vin = %s
                    ORDER BY start_time_ms DESC
                    LIMIT %s
                    """
                ),
                (clean_vin, safe_limit),
            )
            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
            return rows

        return self._run_with_retry(_exec)

    def upsert_health_snapshot(
        self,
        vin: str,
        day_key: str,
        ts_ms: int,
        lf_kpa: Optional[float] = None,
        rf_kpa: Optional[float] = None,
        lr_kpa: Optional[float] = None,
        rr_kpa: Optional[float] = None,
        min_battery_temp_c: Optional[float] = None,
        odometer_km: Optional[float] = None,
        max_days: int = 120,
    ) -> None:
        """按自然日（YYYY-MM-DD）幂等写入或更新单条四轮胎压与电池最低温度快照（零坐标落库）。"""
        clean_vin = (vin or "").strip()
        clean_day = (day_key or "").strip()[:10]
        if not clean_vin or not re.match(r"^\d{4}-\d{2}-\d{2}$", clean_day):
            return
        has_any_tire = any(v is not None for v in (lf_kpa, rf_kpa, lr_kpa, rr_kpa))
        if not has_any_tire and min_battery_temp_c is None:
            return

        def _exec(conn: Any) -> None:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT ts_ms, lf_kpa, rf_kpa, lr_kpa, rr_kpa, min_battery_temp_c, odometer_km
                    FROM vehicle_health_snapshots
                    WHERE vin = %s AND day_key = %s
                    """
                ),
                (clean_vin, clean_day),
            )
            existing = cur.fetchone()
            if existing is not None:
                ex = dict(existing)
                ex_ts = int(ex.get("ts_ms") or 0)
                inc_ts = int(ts_ms)
                ex_tires = (ex.get("lf_kpa"), ex.get("rf_kpa"), ex.get("lr_kpa"), ex.get("rr_kpa"))
                inc_tires = (lf_kpa, rf_kpa, lr_kpa, rr_kpa)
                ex_cnt = sum(1 for v in ex_tires if v is not None)
                inc_cnt = sum(1 for v in inc_tires if v is not None)
                # 四轮原子热力组：有效轮数更多者优先；轮数相同时保留当日最早首趟冷胎基准
                if inc_cnt > ex_cnt or (inc_cnt == ex_cnt and inc_ts > 0 and (ex_ts <= 0 or inc_ts < ex_ts)):
                    merged_tires = inc_tires
                    merged_ts = inc_ts if inc_ts > 0 else ex_ts
                else:
                    merged_tires = ex_tires
                    merged_ts = ex_ts if ex_ts > 0 else inc_ts

                ex_temp = float(ex["min_battery_temp_c"]) if ex.get("min_battery_temp_c") is not None else None
                if ex_temp is not None and min_battery_temp_c is not None:
                    merged_temp: Optional[float] = min(ex_temp, float(min_battery_temp_c))
                else:
                    merged_temp = float(min_battery_temp_c) if min_battery_temp_c is not None else ex_temp

                ex_odo = float(ex["odometer_km"]) if ex.get("odometer_km") is not None else None
                if ex_odo is not None and odometer_km is not None:
                    merged_odo: Optional[float] = max(ex_odo, float(odometer_km))
                else:
                    merged_odo = float(odometer_km) if odometer_km is not None else ex_odo
            else:
                merged_tires = (lf_kpa, rf_kpa, lr_kpa, rr_kpa)
                merged_ts = int(ts_ms)
                merged_temp = float(min_battery_temp_c) if min_battery_temp_c is not None else None
                merged_odo = float(odometer_km) if odometer_km is not None else None

            cur.execute(
                self._sql(
                    """
                    INSERT INTO vehicle_health_snapshots (
                        vin, day_key, ts_ms, lf_kpa, rf_kpa, lr_kpa, rr_kpa,
                        min_battery_temp_c, odometer_km
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (vin, day_key) DO UPDATE SET
                        ts_ms = EXCLUDED.ts_ms,
                        lf_kpa = EXCLUDED.lf_kpa,
                        rf_kpa = EXCLUDED.rf_kpa,
                        lr_kpa = EXCLUDED.lr_kpa,
                        rr_kpa = EXCLUDED.rr_kpa,
                        min_battery_temp_c = EXCLUDED.min_battery_temp_c,
                        odometer_km = EXCLUDED.odometer_km
                    """
                ),
                (
                    clean_vin,
                    clean_day,
                    merged_ts,
                    merged_tires[0],
                    merged_tires[1],
                    merged_tires[2],
                    merged_tires[3],
                    merged_temp,
                    merged_odo,
                ),
            )
            cur.execute(
                self._sql(
                    """
                    DELETE FROM vehicle_health_snapshots
                    WHERE vin = %s AND day_key NOT IN (
                        SELECT day_key FROM vehicle_health_snapshots
                        WHERE vin = %s
                        ORDER BY day_key DESC
                        LIMIT %s
                    )
                    """
                ),
                (clean_vin, clean_vin, max(15, int(max_days))),
            )
            cur.close()

        with self._write_lock:
            self._run_with_retry(_exec)

    def list_health_snapshots(self, vin: str, limit: int = 90) -> List[Dict[str, Any]]:
        clean_vin = (vin or "").strip()
        if not clean_vin:
            return []
        safe_limit = max(1, min(int(limit), 120))

        def _exec(conn: Any) -> List[Dict[str, Any]]:
            cur = conn.cursor()
            cur.execute(
                self._sql(
                    """
                    SELECT day_key, ts_ms, lf_kpa, rf_kpa, lr_kpa, rr_kpa, min_battery_temp_c, odometer_km
                    FROM vehicle_health_snapshots
                    WHERE vin = %s
                    ORDER BY day_key DESC
                    LIMIT %s
                    """
                ),
                (clean_vin, safe_limit),
            )
            rows = [dict(r) for r in cur.fetchall()]
            cur.close()
            return rows

        return self._run_with_retry(_exec)

    # ------------------------------------------------------------ 双服务异地热备增量导出与幂等导入（仅双服务模式按需调用）

    def list_known_vins(self) -> List[str]:
        """收集当前库中已存在数据的车辆 VIN 列表（用于跨服全量/增量辅助档案对齐）。"""
        def _exec(conn: Any) -> List[str]:
            cur = conn.cursor()
            vins: set[str] = set()
            for table in ("trips", "charge_anchors", "charge_cycles", "vehicle_profiles", "parked_drain_logs", "vehicle_health_snapshots"):
                cur.execute(f"SELECT DISTINCT vin FROM {table}")
                for r in cur.fetchall():
                    v = str(r["vin"] or "").strip()
                    if v:
                        vins.add(v)
            cur.close()
            return sorted(vins)

        session = self.load_session()
        base_vins = set(self._run_with_retry(_exec))
        if session and session.selected_vin:
            base_vins.add(session.selected_vin.strip())
        return sorted(v for v in base_vins if v)

    def export_peer_bundle(
        self,
        vin: Optional[str] = None,
        since_updated_ms: int = 0,
        before_start_ms: Optional[int] = None,
        limit_trips: int = 50,
        include_aux: bool = True,
    ) -> Dict[str, Any]:
        """导出已完成行程（含紧凑轨迹点数组）及充电账本/档案/驻车掉电/健康快照增量包。"""
        clean_vin = (vin or "").strip()
        since_ms = max(0, int(since_updated_ms or 0))
        safe_limit = max(1, min(int(limit_trips or 50), 100))

        def _exec_trips(conn: Any) -> Tuple[List[Dict[str, Any]], Dict[int, List[List[Any]]]]:
            cur = conn.cursor()
            clauses = ["status = 'completed'"]
            params: List[Any] = []
            if clean_vin:
                clauses.append("vin = %s")
                params.append(clean_vin)
            if since_ms > 0:
                clauses.append("updated_at_ms >= %s")
                params.append(since_ms)
            if before_start_ms is not None and int(before_start_ms) > 0:
                clauses.append("start_time_ms < %s")
                params.append(int(before_start_ms))

            where_sql = " AND ".join(clauses)
            params.append(safe_limit)
            cur.execute(
                self._sql(f"SELECT * FROM trips WHERE {where_sql} ORDER BY start_time_ms DESC LIMIT %s"),
                tuple(params),
            )
            trip_rows = [dict(r) for r in cur.fetchall()]
            points_by_tid: Dict[int, List[List[Any]]] = {}
            if trip_rows:
                tids = [int(t["id"]) for t in trip_rows]
                placeholders = ", ".join(["%s"] * len(tids))
                cur.execute(
                    self._sql(
                        f"""
                        SELECT trip_id, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear
                        FROM track_points
                        WHERE trip_id IN ({placeholders})
                        ORDER BY trip_id ASC, ts_ms ASC
                        """
                    ),
                    tuple(tids),
                )
                for pt in cur.fetchall():
                    d = dict(pt)
                    tid = int(d["trip_id"])
                    points_by_tid.setdefault(tid, []).append(
                        [
                            int(d["ts_ms"]),
                            float(d["lat"]),
                            float(d["lon"]),
                            float(d["speed_kmh"]) if d.get("speed_kmh") is not None else None,
                            float(d["soc"]) if d.get("soc") is not None else None,
                            float(d["mileage_km"]) if d.get("mileage_km") is not None else None,
                            str(d.get("gear") or ""),
                        ]
                    )
            cur.close()
            return trip_rows, points_by_tid

        trip_rows, points_by_tid = self._run_with_retry(_exec_trips)
        exported_trips: List[Dict[str, Any]] = []
        for t in trip_rows:
            tid = int(t["id"])
            pts = points_by_tid.get(tid, [])
            exported_trips.append(
                {
                    "vin": str(t["vin"]),
                    "start_time_ms": int(t["start_time_ms"]),
                    "end_time_ms": int(t["end_time_ms"]),
                    "start_lat": float(t["start_lat"]) if t.get("start_lat") is not None else None,
                    "start_lon": float(t["start_lon"]) if t.get("start_lon") is not None else None,
                    "end_lat": float(t["end_lat"]) if t.get("end_lat") is not None else None,
                    "end_lon": float(t["end_lon"]) if t.get("end_lon") is not None else None,
                    "start_mileage": float(t["start_mileage"]) if t.get("start_mileage") is not None else None,
                    "end_mileage": float(t["end_mileage"]) if t.get("end_mileage") is not None else None,
                    "distance_km": float(t.get("distance_km") or 0.0),
                    "start_soc": float(t["start_soc"]) if t.get("start_soc") is not None else None,
                    "end_soc": float(t["end_soc"]) if t.get("end_soc") is not None else None,
                    "start_fuel_soc": float(t["start_fuel_soc"]) if t.get("start_fuel_soc") is not None else None,
                    "end_fuel_soc": float(t["end_fuel_soc"]) if t.get("end_fuel_soc") is not None else None,
                    "max_speed_kmh": float(t.get("max_speed_kmh") or 0.0),
                    "point_count": len(pts) if pts else int(t.get("point_count") or 0),
                    "start_location": t.get("start_location"),
                    "end_location": t.get("end_location"),
                    "created_at_ms": int(t.get("created_at_ms") or t["start_time_ms"]),
                    "updated_at_ms": int(t.get("updated_at_ms") or t["end_time_ms"]),
                    "points": pts,
                }
            )

        has_more = len(trip_rows) == safe_limit
        next_cursor = min(int(t["start_time_ms"]) for t in trip_rows) if trip_rows else None

        deleted_tombstones: List[Dict[str, Any]] = []
        charge_ledgers: Dict[str, Any] = {}
        vehicle_profiles: Dict[str, Any] = {}
        parked_drains: Dict[str, List[Dict[str, Any]]] = {}
        health_snapshots: Dict[str, List[Dict[str, Any]]] = {}
        session_payload: Optional[Dict[str, Any]] = None

        if include_aux:
            # 1. 导出删除墓碑（按 since_ms 增量过滤，无删除时返回空列表）
            def _exec_tombstones(conn: Any) -> Tuple[List[Dict[str, Any]], Dict[str, int], Dict[str, int]]:
                cur = conn.cursor()
                t_clauses: List[str] = []
                t_params: List[Any] = []
                if clean_vin:
                    t_clauses.append("vin = %s")
                    t_params.append(clean_vin)
                if since_ms > 0:
                    t_clauses.append("deleted_at_ms >= %s")
                    t_params.append(since_ms)
                t_where = ("WHERE " + " AND ".join(t_clauses)) if t_clauses else ""
                cur.execute(
                    self._sql(f"SELECT vin, start_time_ms, deleted_at_ms FROM deleted_trips {t_where} ORDER BY deleted_at_ms DESC LIMIT 500"),
                    tuple(t_params),
                )
                tombs = [
                    {"vin": str(r["vin"]), "start_time_ms": int(r["start_time_ms"]), "deleted_at_ms": int(r["deleted_at_ms"])}
                    for r in cur.fetchall()
                ]

                # 统计各 VIN 的充电账本与车辆档案最新 updated_at_ms（用于 since_ms > 0 时严格按需增量导出，避免空闲唤醒 Neon）
                ledger_max_ts: Dict[str, int] = {}
                for tbl in ("charge_anchors", "charge_cycles", "charge_price_configs"):
                    cur.execute(f"SELECT vin, MAX(updated_at_ms) AS max_ts FROM {tbl} GROUP BY vin")
                    for r in cur.fetchall():
                        rv = str(r["vin"] or "").strip()
                        rts = int(r["max_ts"] or 0)
                        if rv and rts > ledger_max_ts.get(rv, 0):
                            ledger_max_ts[rv] = rts

                prof_max_ts: Dict[str, int] = {}
                cur.execute("SELECT vin, updated_at_ms FROM vehicle_profiles")
                for r in cur.fetchall():
                    rv = str(r["vin"] or "").strip()
                    if rv:
                        prof_max_ts[rv] = int(r["updated_at_ms"] or 0)

                cur.close()
                return tombs, ledger_max_ts, prof_max_ts

            deleted_tombstones, ledger_max_ts_by_vin, prof_ts_by_vin = self._run_with_retry(_exec_tombstones)

            # 2. 导出零跑加密会话（按 updated_at_ms 增量过滤，传输后由目标库重新 Fernet 加密，防切换后旧 Token 401）
            sess_dict, sess_updated_ms = self.get_session_with_meta()
            if sess_dict and sess_updated_ms > 0 and (since_ms == 0 or sess_updated_ms >= since_ms):
                session_payload = {"data": sess_dict, "updated_at_ms": sess_updated_ms}

            # 3. 导出各车充电账本、车辆档案、驻车掉电与每日健康快照（since_ms > 0 时严格仅导出有新增/变更的数据）
            target_vins = [clean_vin] if clean_vin else self.list_known_vins()
            for v in target_vins:
                if since_ms == 0 or ledger_max_ts_by_vin.get(v, 0) >= since_ms:
                    ledger = self.get_charge_ledger(v, max_cycles=self.MAX_STORED_CHARGE_CYCLES)
                    if ledger.get("anchor") is not None or ledger.get("cycles") or ledger.get("pricing") is not None:
                        charge_ledgers[v] = ledger
                if since_ms == 0 or prof_ts_by_vin.get(v, 0) >= since_ms:
                    prof = self.get_vehicle_profile(v)
                    if isinstance(prof, dict):
                        vehicle_profiles[v] = prof
                drains = [
                    d for d in self.list_parked_drains(v, limit=200)
                    if since_ms == 0 or int(d.get("created_at_ms") or 0) >= since_ms
                ]
                if drains:
                    parked_drains[v] = drains
                snaps = [
                    s for s in self.list_health_snapshots(v, limit=120)
                    if since_ms == 0 or int(s.get("ts_ms") or 0) >= since_ms
                ]
                if snaps:
                    health_snapshots[v] = snaps

        return {
            "exported_at_ms": now_ms(),
            "trips": exported_trips,
            "deleted_trips": deleted_tombstones,
            "leap_session": session_payload,
            "has_more_trips": has_more,
            "next_before_start_ms": next_cursor,
            "charge_ledgers": charge_ledgers,
            "vehicle_profiles": vehicle_profiles,
            "parked_drains": parked_drains,
            "health_snapshots": health_snapshots,
        }

    def import_peer_bundle(self, bundle: Dict[str, Any]) -> Dict[str, int]:
        """幂等导入跨服同步包（含删除墓碑防复活、时间正序自增落库、地名修订覆盖及跨密钥会话重加密）。"""
        if not isinstance(bundle, dict):
            raise ValueError("无效的同步数据包")

        raw_deleted = bundle.get("deleted_trips")
        deleted_list = raw_deleted if isinstance(raw_deleted, list) else []
        raw_trips = bundle.get("trips")
        trips_list = raw_trips if isinstance(raw_trips, list) else []
        ts_now = now_ms()

        def _exec_apply_tombstones(conn: Any) -> Tuple[int, List[int]]:
            cur = conn.cursor()
            applied = 0
            removed_tids: List[int] = []
            for item in deleted_list[:500]:
                if not isinstance(item, dict):
                    continue
                d_vin = str(item.get("vin") or "").strip()[:32]
                try:
                    d_start = int(item.get("start_time_ms") or 0)
                    d_at = int(item.get("deleted_at_ms") or ts_now)
                except (TypeError, ValueError):
                    continue
                if not d_vin or d_start <= 0:
                    continue
                cur.execute(
                    self._sql(
                        """
                        INSERT INTO deleted_trips (vin, start_time_ms, deleted_at_ms)
                        VALUES (%s, %s, %s)
                        ON CONFLICT (vin, start_time_ms) DO UPDATE SET
                            deleted_at_ms = CASE
                                WHEN EXCLUDED.deleted_at_ms > deleted_trips.deleted_at_ms THEN EXCLUDED.deleted_at_ms
                                ELSE deleted_trips.deleted_at_ms
                            END
                        """
                    ),
                    (d_vin, d_start, d_at),
                )
                cur.execute(
                    self._sql(
                        """
                        SELECT id FROM trips
                        WHERE vin = %s AND status = 'completed' AND ABS(start_time_ms - %s) <= 60000
                        """
                    ),
                    (d_vin, d_start),
                )
                for r in cur.fetchall():
                    rid = int(r["id"])
                    cur.execute(self._sql("DELETE FROM trips WHERE id = %s"), (rid,))
                    if cur.rowcount > 0:
                        removed_tids.append(rid)
                        applied += 1
            cur.close()
            return applied, removed_tids

        if deleted_list:
            with self._write_lock:
                deleted_applied, purged_tids = self._run_with_retry(_exec_apply_tombstones)
            if purged_tids:
                with self._lock:
                    for rid in purged_tids:
                        self._last_point_by_trip_id.pop(rid, None)
        else:
            deleted_applied = 0

        def _clean_pts(raw_pts: Any) -> List[Tuple[int, float, float, Optional[float], Optional[float], Optional[float], str]]:
            if not isinstance(raw_pts, list):
                return []
            out: List[Tuple[int, float, float, Optional[float], Optional[float], Optional[float], str]] = []
            for item in raw_pts[:10_000]:
                if isinstance(item, (list, tuple)) and len(item) >= 3:
                    p_ts, p_lat, p_lon = item[0], item[1], item[2]
                    p_spd = item[3] if len(item) > 3 else None
                    p_soc = item[4] if len(item) > 4 else None
                    p_odo = item[5] if len(item) > 5 else None
                    p_gear = item[6] if len(item) > 6 else ""
                elif isinstance(item, dict):
                    p_ts = item.get("ts_ms")
                    p_lat = item.get("lat")
                    p_lon = item.get("lon")
                    p_spd = item.get("speed_kmh")
                    p_soc = item.get("soc")
                    p_odo = item.get("mileage_km")
                    p_gear = item.get("gear", "")
                else:
                    continue
                try:
                    ts_i = int(p_ts)
                    lat_f = float(p_lat)
                    lon_f = float(p_lon)
                except (TypeError, ValueError):
                    continue
                if ts_i <= 0 or not (-90.0 <= lat_f <= 90.0) or not (-180.0 <= lon_f <= 180.0) or (lat_f == 0.0 and lon_f == 0.0):
                    continue
                spd_f = self._clean_opt_float(p_spd, 0.0, 400.0)
                soc_f = self._clean_opt_float(p_soc, 0.0, 100.0)
                odo_f = self._clean_opt_float(p_odo, 0.0, 2_000_000.0)
                gear_s = str(p_gear or "").strip()[:8]
                out.append((ts_i, lat_f, lon_f, spd_f, soc_f, odo_f, gear_s))
            return out

        def _exec_import_trips(conn: Any) -> Tuple[int, int, int]:
            cur = conn.cursor()
            inserted_trips = 0
            updated_trips = 0
            inserted_points = 0

            # 按出发时间正序（由老到新）排列后插入，保证目标库自增 ID 与自然行车时间顺序一致
            ordered_trips = sorted(
                [t for t in trips_list[:100] if isinstance(t, dict)],
                key=lambda item: int(item.get("start_time_ms") or 0),
            )

            for raw_t in ordered_trips:
                t_vin = str(raw_t.get("vin") or "").strip()[:32]
                try:
                    s_ms = int(raw_t.get("start_time_ms") or 0)
                    e_ms = max(s_ms, int(raw_t.get("end_time_ms") or s_ms))
                    inc_updated_ms = int(raw_t.get("updated_at_ms") or e_ms)
                except (TypeError, ValueError):
                    continue
                if not t_vin or s_ms <= 0:
                    continue

                # 核查本地删除墓碑：已被用户删除过的行程绝不从对端备库复活
                cur.execute(
                    self._sql(
                        """
                        SELECT 1 FROM deleted_trips
                        WHERE vin = %s AND ABS(start_time_ms - %s) <= 60000
                        LIMIT 1
                        """
                    ),
                    (t_vin, s_ms),
                )
                if cur.fetchone() is not None:
                    continue

                clean_pts = _clean_pts(raw_t.get("points"))
                s_loc = str(raw_t.get("start_location") or "").strip()[:80] or None
                e_loc = str(raw_t.get("end_location") or "").strip()[:80] or None

                cur.execute(
                    self._sql(
                        """
                        SELECT id, point_count, start_location, end_location, updated_at_ms
                        FROM trips
                        WHERE vin = %s AND status = 'completed' AND ABS(start_time_ms - %s) <= 60000
                        ORDER BY ABS(start_time_ms - %s) ASC
                        LIMIT 1
                        """
                    ),
                    (t_vin, s_ms, s_ms),
                )
                existing = cur.fetchone()
                if existing is not None:
                    ex = dict(existing)
                    ex_id = int(ex["id"])
                    ex_pts = int(ex.get("point_count") or 0)
                    ex_s_loc = str(ex.get("start_location") or "").strip() or None
                    ex_e_loc = str(ex.get("end_location") or "").strip() or None
                    ex_updated = int(ex.get("updated_at_ms") or 0)
                    newer_loc_override = inc_updated_ms > ex_updated
                    next_s_loc = s_loc if (s_loc is not None and (ex_s_loc is None or (newer_loc_override and s_loc != ex_s_loc))) else ex_s_loc
                    next_e_loc = e_loc if (e_loc is not None and (ex_e_loc is None or (newer_loc_override and e_loc != ex_e_loc))) else ex_e_loc
                    need_loc_change = (next_s_loc != ex_s_loc) or (next_e_loc != ex_e_loc)
                    need_pts = ex_pts == 0 and len(clean_pts) > 0
                    if need_loc_change or need_pts:
                        if need_pts:
                            for p_ts, p_lat, p_lon, p_spd, p_soc, p_odo, p_gear in clean_pts:
                                cur.execute(
                                    self._sql(
                                        """
                                        INSERT INTO track_points (
                                            trip_id, vin, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'GCJ02')
                                        """
                                    ),
                                    (ex_id, t_vin, p_ts, p_lat, p_lon, p_spd, p_soc, p_odo, p_gear),
                                )
                            inserted_points += len(clean_pts)
                        new_pt_cnt = len(clean_pts) if need_pts else ex_pts
                        cur.execute(
                            self._sql(
                                """
                                UPDATE trips SET
                                    start_location = %s,
                                    end_location = %s,
                                    point_count = %s,
                                    updated_at_ms = %s
                                WHERE id = %s
                                """
                            ),
                            (next_s_loc, next_e_loc, new_pt_cnt, max(ts_now, inc_updated_ms), ex_id),
                        )
                        updated_trips += 1
                    continue

                dist_km = self._clean_opt_float(raw_t.get("distance_km"), 0.0, 20_000.0) or 0.0
                max_spd = self._clean_opt_float(raw_t.get("max_speed_kmh"), 0.0, 400.0) or 0.0
                s_lat = self._clean_opt_float(raw_t.get("start_lat"), -90.0, 90.0)
                s_lon = self._clean_opt_float(raw_t.get("start_lon"), -180.0, 180.0)
                e_lat = self._clean_opt_float(raw_t.get("end_lat"), -90.0, 90.0)
                e_lon = self._clean_opt_float(raw_t.get("end_lon"), -180.0, 180.0)
                s_odo = self._clean_opt_float(raw_t.get("start_mileage"), 0.0, 2_000_000.0)
                e_odo = self._clean_opt_float(raw_t.get("end_mileage"), 0.0, 2_000_000.0)
                s_soc = self._clean_opt_float(raw_t.get("start_soc"), 0.0, 100.0)
                e_soc = self._clean_opt_float(raw_t.get("end_soc"), 0.0, 100.0)
                s_fuel = self._clean_opt_float(raw_t.get("start_fuel_soc"), 0.0, 100.0)
                e_fuel = self._clean_opt_float(raw_t.get("end_fuel_soc"), 0.0, 100.0)
                pt_count = len(clean_pts) if clean_pts else max(0, int(raw_t.get("point_count") or 0))
                created_ms = int(raw_t.get("created_at_ms") or s_ms)
                insert_params = (
                    t_vin,
                    "completed",
                    s_ms,
                    e_ms,
                    s_lat,
                    s_lon,
                    e_lat,
                    e_lon,
                    s_odo,
                    e_odo,
                    dist_km,
                    s_soc,
                    e_soc,
                    s_fuel,
                    e_fuel,
                    max_spd,
                    pt_count,
                    s_loc,
                    e_loc,
                    created_ms,
                    ts_now,
                )
                if self.is_sqlite:
                    cur.execute(
                        """
                        INSERT INTO trips (
                            vin, status, start_time_ms, end_time_ms,
                            start_lat, start_lon, end_lat, end_lon,
                            start_mileage, end_mileage, distance_km,
                            start_soc, end_soc, start_fuel_soc, end_fuel_soc,
                            max_speed_kmh, point_count, start_location, end_location,
                            created_at_ms, updated_at_ms
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        insert_params,
                    )
                    new_tid = int(cur.lastrowid)
                else:
                    cur.execute(
                        """
                        INSERT INTO trips (
                            vin, status, start_time_ms, end_time_ms,
                            start_lat, start_lon, end_lat, end_lon,
                            start_mileage, end_mileage, distance_km,
                            start_soc, end_soc, start_fuel_soc, end_fuel_soc,
                            max_speed_kmh, point_count, start_location, end_location,
                            created_at_ms, updated_at_ms
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        RETURNING id
                        """,
                        insert_params,
                    )
                    new_tid = int(cur.fetchone()["id"])

                for p_ts, p_lat, p_lon, p_spd, p_soc, p_odo, p_gear in clean_pts:
                    cur.execute(
                        self._sql(
                            """
                            INSERT INTO track_points (
                                trip_id, vin, ts_ms, lat, lon, speed_kmh, soc, mileage_km, gear, coord_system
                            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'GCJ02')
                            """
                        ),
                        (new_tid, t_vin, p_ts, p_lat, p_lon, p_spd, p_soc, p_odo, p_gear),
                    )
                inserted_trips += 1
                inserted_points += len(clean_pts)

            cur.close()
            return inserted_trips, updated_trips, inserted_points

        if trips_list:
            with self._write_lock:
                ins_t, upd_t, ins_p = self._run_with_retry(_exec_import_trips)
        else:
            ins_t, upd_t, ins_p = 0, 0, 0

        aux_vins: set[str] = set()
        raw_ledgers = bundle.get("charge_ledgers")
        if isinstance(raw_ledgers, dict):
            for v, ledger in raw_ledgers.items():
                clean_v = str(v or "").strip()[:32]
                if clean_v and isinstance(ledger, dict):
                    self.sync_charge_ledger(
                        vin=clean_v,
                        anchor=ledger.get("anchor"),
                        cycles=ledger.get("cycles"),
                        pricing=ledger.get("pricing"),
                    )
                    aux_vins.add(clean_v)

        raw_profiles = bundle.get("vehicle_profiles")
        if isinstance(raw_profiles, dict):
            for v, prof in raw_profiles.items():
                clean_v = str(v or "").strip()[:32]
                if clean_v and isinstance(prof, dict):
                    self.sync_vehicle_profile(vin=clean_v, profile=prof)
                    aux_vins.add(clean_v)

        raw_drains = bundle.get("parked_drains")
        if isinstance(raw_drains, dict):
            for v, items in raw_drains.items():
                clean_v = str(v or "").strip()[:32]
                if clean_v and isinstance(items, list):
                    for d in items[:200]:
                        if not isinstance(d, dict):
                            continue
                        try:
                            self.record_parked_drain(
                                vin=clean_v,
                                start_time_ms=int(d["start_time_ms"]),
                                end_time_ms=int(d["end_time_ms"]),
                                start_soc=float(d["start_soc"]),
                                end_soc=float(d["end_soc"]),
                                energy_kwh=float(d["energy_kwh"]),
                                sentry_active_ratio=float(d.get("sentry_active_ratio") or 0.0),
                                min_battery_temp_c=self._clean_opt_float(d.get("min_battery_temp_c"), -50.0, 90.0),
                                odometer_km=self._clean_opt_float(d.get("odometer_km"), 0.0, 2_000_000.0),
                            )
                        except (KeyError, TypeError, ValueError):
                            continue
                    aux_vins.add(clean_v)

        raw_snaps = bundle.get("health_snapshots")
        if isinstance(raw_snaps, dict):
            for v, snaps in raw_snaps.items():
                clean_v = str(v or "").strip()[:32]
                if clean_v and isinstance(snaps, list):
                    for s in snaps[:120]:
                        if not isinstance(s, dict):
                            continue
                        try:
                            self.upsert_health_snapshot(
                                vin=clean_v,
                                day_key=str(s["day_key"]),
                                ts_ms=int(s.get("ts_ms") or 0),
                                lf_kpa=self._clean_opt_float(s.get("lf_kpa"), 50.0, 500.0),
                                rf_kpa=self._clean_opt_float(s.get("rf_kpa"), 50.0, 500.0),
                                lr_kpa=self._clean_opt_float(s.get("lr_kpa"), 50.0, 500.0),
                                rr_kpa=self._clean_opt_float(s.get("rr_kpa"), 50.0, 500.0),
                                min_battery_temp_c=self._clean_opt_float(s.get("min_battery_temp_c"), -50.0, 90.0),
                                odometer_km=self._clean_opt_float(s.get("odometer_km"), 0.0, 2_000_000.0),
                            )
                        except (KeyError, TypeError, ValueError):
                            continue
                    aux_vins.add(clean_v)

        raw_sess = bundle.get("leap_session")
        session_updated = False
        if isinstance(raw_sess, dict) and isinstance(raw_sess.get("data"), dict):
            try:
                session_updated = self.sync_session_if_newer(
                    incoming_dict=raw_sess["data"],
                    incoming_updated_ms=int(raw_sess.get("updated_at_ms") or 0),
                )
            except (TypeError, ValueError):
                session_updated = False

        return {
            "trips_inserted": ins_t,
            "trips_updated": upd_t,
            "trips_deleted": deleted_applied,
            "points_inserted": ins_p,
            "aux_vins_merged": len(aux_vins),
            "session_updated": 1 if session_updated else 0,
        }
