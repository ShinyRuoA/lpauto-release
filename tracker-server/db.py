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
]


class TrackerDatabase:
    """线程安全的轨迹与会话数据库访问层（内置热状态写穿透缓存与空闲自动释放连接池，保障 Neon Scale-to-Zero）。"""

    PG_POOL_MAX_SIZE = 2
    PG_IDLE_CLOSE_SEC = 75.0

    def __init__(self, database_url: str, api_secret: str, pg_idle_close_sec: float = PG_IDLE_CLOSE_SEC):
        self.database_url = normalize_database_url(database_url)
        if not self.database_url:
            raise ValueError("DATABASE_URL 未配置")
        self.cipher = SessionCipher(api_secret)
        self.is_sqlite = self.database_url.startswith("sqlite://")
        self._lock = threading.RLock()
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

        if self.is_sqlite:
            sqlite_path = self.database_url[len("sqlite:///") :] if self.database_url.startswith("sqlite:///") else ":memory:"
            self._sqlite_conn = sqlite3.connect(sqlite_path, check_same_thread=False)
            self._sqlite_conn.row_factory = sqlite3.Row
            self._sqlite_conn.execute("PRAGMA foreign_keys = ON")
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

        def _exec(conn: Any) -> bool:
            cur = conn.cursor()
            cur.execute(self._sql("DELETE FROM trips WHERE id = %s"), (tid,))
            deleted = cur.rowcount > 0
            cur.close()
            return deleted

        deleted = self._run_with_retry(_exec)
        with self._lock:
            self._last_point_by_trip_id.pop(tid, None)
            for k, v in list(self._active_trip_by_vin.items()):
                if v is not None and int(v.get("id") or 0) == tid:
                    self._active_trip_by_vin.pop(k, None)
        return deleted

    def list_trips(self, vin: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 200))

        def _exec(conn: Any) -> List[Dict[str, Any]]:
            cur = conn.cursor()
            if vin:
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
                            + COALESCE(pg_total_relation_size(to_regclass('tracker_meta')), 0) AS meta_bytes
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
