"""GitHub -> 魔搭创空间 / Docker 通用自动热更新引擎（OTA Updater）。

核心特性：
1. 零配置通用：任何用户部署魔搭创空间后无需配置任何 GitHub/魔搭 Token，默认每 30 分钟自动巡检公开分发仓
   `stephenwang1011/lpauto-release`（可通过环境变量 `OTA_GITHUB_REPO` 自定义派生仓）；
2. 国内阿里云机房多源容灾：优先尝试 GitHub Commits API 获取精确最新 Commit SHA 锁定国内可达 CDN 镜像，
   自动兜底多路官方源，彻底规避 `raw.githubusercontent.com` 国内超时与分支 CDN 缓存延迟；
3. 三重防变砖铁律：
   - 逐文件规范化 SHA-256 强校验（兼容 Windows/Linux 换行差异，拒绝任何半截或篡改文件）；
   - 全量 Python 源码 `py_compile` 语法预编译校验 + `requirements.txt` 底层依赖兼容性门禁；
   - 版本化独立目录槽位（`releases/vX.Y.Z` + 原子指针 `active_release.json`）与行车态避让，停稳空闲后 0.5 秒无感热切换。
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import py_compile
import random
import re
import shutil
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

import requests

EXIT_CODE_OTA_RESTART = 42

DEFAULT_OTA_GITHUB_REPO = "stephenwang1011/lpauto-release"
DEFAULT_OTA_GITHUB_BRANCH = "main"
DEFAULT_OTA_GITHUB_SUBDIR = "lp-tracker-ms"
DEFAULT_OTA_CHECK_INTERVAL_SEC = 1800  # 30 分钟
MIN_OTA_CHECK_INTERVAL_SEC = 300
DEFAULT_MS_WORKSPACE_DIR = "/mnt/workspace"

OTA_MANAGED_RUNTIME_FILES: Tuple[str, ...] = (
    "app.py",
    "bootstrap.py",
    "db.py",
    "guide.html",
    "leap_client.py",
    "ota_updater.py",
    "poller.py",
    "requirements.txt",
    "service.py",
    "web_ui.py",
)

_SAFE_FILENAME_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,63}$")
_SAFE_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_SAFE_REF_RE = re.compile(r"^[A-Za-z0-9_./-]+$")
_HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_HEX_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def now_epoch_ms() -> int:
    return int(time.time() * 1000)


def is_safe_ota_filename(name: str) -> bool:
    if not name or ".." in name or "/" in name or "\\" in name:
        return False
    return bool(_SAFE_FILENAME_RE.match(name))


def normalize_ota_file_bytes(raw: bytes) -> bytes:
    """统一将 CRLF 规范化为 LF，确保跨 Windows 构建机、GitHub Raw 与 Linux 容器的 SHA-256 完全一致。"""
    return raw.replace(b"\r\n", b"\n")


def compute_ota_file_sha256(raw: bytes) -> str:
    return hashlib.sha256(normalize_ota_file_bytes(raw)).hexdigest().lower()


def compute_directory_manifest_hashes(
    src_dir: Path,
    filenames: Tuple[str, ...] = OTA_MANAGED_RUNTIME_FILES,
) -> Dict[str, str]:
    hashes: Dict[str, str] = {}
    for fname in sorted(filenames):
        fpath = src_dir / fname
        if not fpath.is_file():
            raise FileNotFoundError(f"缺少受管运行文件: {fpath}")
        hashes[fname] = compute_ota_file_sha256(fpath.read_bytes())
    return hashes


def parse_version_code_fallback(raw_version: Any) -> int:
    txt = str(raw_version or "").strip().lstrip("vV").strip()
    if not txt:
        return 0
    core = txt.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if not (1 <= len(parts) <= 3):
        return 0
    try:
        major = int(parts[0])
        minor = int(parts[1]) if len(parts) > 1 else 0
        patch = int(parts[2]) if len(parts) > 2 else 0
    except ValueError:
        return 0
    if major < 0 or not (0 <= minor <= 999) or not (0 <= patch <= 999):
        return 0
    return major * 1_000_000 + minor * 1_000 + patch


def read_local_manifest(app_dir: Path) -> Dict[str, Any]:
    mpath = app_dir / "tracker-version.json"
    if not mpath.is_file():
        return {"latestVersion": "0.0.0", "latestVersionCode": 0, "files": {}}
    try:
        data = json.loads(mpath.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {"latestVersion": "0.0.0", "latestVersionCode": 0, "files": {}}
        ver = str(data.get("latestVersion") or "0.0.0").strip()
        code = int(data.get("latestVersionCode") or parse_version_code_fallback(ver))
        return {**data, "latestVersion": ver, "latestVersionCode": code}
    except Exception:
        return {"latestVersion": "0.0.0", "latestVersionCode": 0, "files": {}}


def resolve_ota_root_dir(
    builtin_dir: Path,
    explicit_ota_dir: Optional[str] = None,
    workspace_dir: str = DEFAULT_MS_WORKSPACE_DIR,
    raw_database_url: Optional[str] = None,
) -> Path:
    """解析持久化 OTA 根目录：优先显式环境变量 -> 魔搭 /mnt/workspace/lp_ota -> SQLite 同级持久卷 -> 本地 .local_data/lp_ota。"""
    exp = (explicit_ota_dir if explicit_ota_dir is not None else os.getenv("LP_OTA_ROOT_DIR", "")).strip()
    if exp:
        p = Path(exp)
        p.mkdir(parents=True, exist_ok=True)
        return p.resolve()

    ws = Path(workspace_dir)
    if ws.is_dir() and os.access(str(ws), os.W_OK):
        target = ws / "lp_ota"
        target.mkdir(parents=True, exist_ok=True)
        return target.resolve()

    db_env = (raw_database_url if raw_database_url is not None else os.getenv("DATABASE_URL", "")).strip().strip("\"'")
    if db_env.lower().startswith("sqlite:///") and ":memory:" not in db_env.lower():
        raw_path = db_env[len("sqlite:///") :]
        db_file = Path("/" + raw_path.lstrip("/")) if raw_path.startswith("/") else Path(raw_path)
        parent = db_file.parent
        try:
            parent.mkdir(parents=True, exist_ok=True)
            if os.access(str(parent), os.W_OK):
                target = parent / "lp_ota"
                target.mkdir(parents=True, exist_ok=True)
                return target.resolve()
        except OSError:
            pass

    fallback = builtin_dir / ".local_data" / "lp_ota"
    fallback.mkdir(parents=True, exist_ok=True)
    return fallback.resolve()


def _atomic_write_json(target_path: Path, payload: Dict[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    raw_bytes = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=target_path.name + ".", suffix=".tmp", dir=str(target_path.parent))
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(raw_bytes)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_name, str(target_path))
    finally:
        if os.path.exists(tmp_name):
            try:
                os.remove(tmp_name)
            except OSError:
                pass


def load_ota_state(ota_root: Path) -> Dict[str, Any]:
    spath = ota_root / "ota_state.json"
    if not spath.is_file():
        return {}
    try:
        data = json.loads(spath.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_ota_state(ota_root: Path, updates: Dict[str, Any]) -> Dict[str, Any]:
    cur = load_ota_state(ota_root)
    cur.update(updates)
    _atomic_write_json(ota_root / "ota_state.json", cur)
    return cur


def verify_release_directory_integrity(
    release_dir: Path,
    builtin_dir: Path,
) -> Tuple[bool, str, Dict[str, Any]]:
    """校验热更目录的完整性、SHA-256 指纹与底层 Docker Python 依赖兼容性。"""
    manifest = read_local_manifest(release_dir)
    ver = str(manifest.get("latestVersion") or "")
    code = int(manifest.get("latestVersionCode") or 0)
    if code <= 0 or not ver:
        return False, "manifest_missing_or_invalid", manifest

    if manifest.get("requiresDockerRebuild") is True:
        return False, "requires_docker_rebuild", manifest

    files_map = manifest.get("files")
    if not isinstance(files_map, dict) or "app.py" not in files_map:
        return False, "manifest_files_missing", manifest

    builtin_req = builtin_dir / "requirements.txt"
    if builtin_req.is_file() and "requirements.txt" in files_map:
        builtin_req_sha = compute_ota_file_sha256(builtin_req.read_bytes())
        if str(files_map["requirements.txt"]).strip().lower() != builtin_req_sha:
            return False, "requirements_changed_rebuild_needed", manifest

    for fname, exp_sha_raw in files_map.items():
        if not is_safe_ota_filename(fname):
            return False, f"unsafe_filename:{fname}", manifest
        exp_sha = str(exp_sha_raw or "").strip().lower()
        if not _HEX_SHA256_RE.match(exp_sha):
            return False, f"invalid_sha256_entry:{fname}", manifest
        fpath = release_dir / fname
        if not fpath.is_file():
            return False, f"missing_file:{fname}", manifest
        actual_sha = compute_ota_file_sha256(fpath.read_bytes())
        if actual_sha != exp_sha:
            return False, f"sha256_mismatch:{fname}", manifest

    return True, "ok", manifest


def _env_truthy(raw: str, default: bool = True) -> bool:
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in {"0", "false", "no", "off", "disabled"}:
        return False
    if val in {"1", "true", "yes", "on", "enabled"}:
        return True
    return default


class OtaUpdateManager:
    """后台每 30 分钟巡检 GitHub 最新服务端版本并在安全窗口执行无感热更新。"""

    def __init__(
        self,
        current_version: str,
        current_version_code: int,
        current_app_dir: Optional[Path] = None,
        builtin_dir: Optional[Path] = None,
        ota_root_dir: Optional[Path] = None,
        is_busy_fn: Optional[Callable[[], bool]] = None,
        on_diag_event: Optional[Callable[[str, str], None]] = None,
        on_request_restart: Optional[Callable[[], None]] = None,
        http_session: Optional[requests.Session] = None,
        supervised: Optional[bool] = None,
    ) -> None:
        self.current_version = current_version
        self.current_version_code = int(current_version_code)
        self.current_app_dir = (current_app_dir or Path(__file__).resolve().parent).resolve()
        env_builtin = os.getenv("LP_OTA_BUILTIN_DIR", "").strip()
        self.builtin_dir = (builtin_dir or (Path(env_builtin) if env_builtin else self.current_app_dir)).resolve()
        self.ota_root_dir = (ota_root_dir or resolve_ota_root_dir(self.builtin_dir)).resolve()
        self._is_busy_fn = is_busy_fn
        self._on_diag_event = on_diag_event
        self._on_request_restart = on_request_restart
        self._http = http_session or requests.Session()
        self.supervised = (
            supervised if supervised is not None else (os.getenv("LP_OTA_SUPERVISED", "").strip() == "1")
        )
        self.active_source = os.getenv("LP_OTA_ACTIVE_SOURCE", "").strip() or (
            "ota" if self.current_app_dir != self.builtin_dir else "builtin"
        )
        builtin_manifest = read_local_manifest(self.builtin_dir)
        self.builtin_version = os.getenv("LP_OTA_BUILTIN_VERSION", "").strip() or str(
            builtin_manifest.get("latestVersion") or self.current_version
        )
        raw_env_bcode = os.getenv("LP_OTA_BUILTIN_VERSION_CODE", "").strip()
        env_bcode = int(raw_env_bcode) if raw_env_bcode.isdigit() and int(raw_env_bcode) > 0 else 0
        self.builtin_version_code = int(
            env_bcode
            or builtin_manifest.get("latestVersionCode")
            or self.current_version_code
        )

        raw_repo = os.getenv("OTA_GITHUB_REPO", DEFAULT_OTA_GITHUB_REPO).strip()
        self.github_repo = raw_repo if _SAFE_REPO_RE.match(raw_repo) else DEFAULT_OTA_GITHUB_REPO
        raw_branch = os.getenv("OTA_GITHUB_BRANCH", DEFAULT_OTA_GITHUB_BRANCH).strip()
        self.github_branch = raw_branch if _SAFE_REF_RE.match(raw_branch) else DEFAULT_OTA_GITHUB_BRANCH
        raw_subdir = os.getenv("OTA_GITHUB_SUBDIR", DEFAULT_OTA_GITHUB_SUBDIR).strip().strip("/")
        self.github_subdir = raw_subdir if (not raw_subdir or _SAFE_REF_RE.match(raw_subdir)) else DEFAULT_OTA_GITHUB_SUBDIR

        try:
            raw_interval = int(os.getenv("OTA_CHECK_INTERVAL_SEC", str(DEFAULT_OTA_CHECK_INTERVAL_SEC)).strip())
        except ValueError:
            raw_interval = DEFAULT_OTA_CHECK_INTERVAL_SEC
        self.check_interval_sec = max(MIN_OTA_CHECK_INTERVAL_SEC, raw_interval)

        self._lock = threading.RLock()
        self._check_lock = threading.Lock()
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

        persisted = load_ota_state(self.ota_root_dir)
        env_auto_default = _env_truthy(os.getenv("OTA_AUTO_UPDATE", ""), default=True)
        if "auto_update_enabled" in persisted and isinstance(persisted["auto_update_enabled"], bool):
            self._auto_update_enabled: bool = bool(persisted["auto_update_enabled"])
        else:
            self._auto_update_enabled = env_auto_default

        self._state: str = "idle"
        self._message: str = (
            f"每 {self.check_interval_sec // 60} 分钟自动对比 GitHub 最新版本"
            if self._auto_update_enabled
            else "自动热更新已暂停，可随时手动点击检查更新"
        )
        self._last_check_ms: int = int(persisted.get("last_check_ms") or 0)
        self._last_error: str = ""
        self._remote_version: str = str(persisted.get("latest_remote_version") or self.current_version)
        self._remote_version_code: int = int(persisted.get("latest_remote_version_code") or self.current_version_code)
        self._remote_summary: str = str(persisted.get("latest_remote_summary") or "")
        self._pending_restart_version: str = ""
        self._restart_triggered: bool = False

    def set_restart_callback(self, fn: Callable[[], None]) -> None:
        self._on_request_restart = fn

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="leap-ota-updater", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)

    def set_auto_update_enabled(self, enabled: bool) -> Dict[str, Any]:
        with self._lock:
            self._auto_update_enabled = bool(enabled)
            if not self._auto_update_enabled and self._state == "idle":
                self._message = "自动热更新已暂停，可随时手动点击检查更新"
            elif self._auto_update_enabled and self._state == "idle":
                self._message = f"已开启每 {self.check_interval_sec // 60} 分钟自动巡检 GitHub 最新版本"
        try:
            save_ota_state(self.ota_root_dir, {"auto_update_enabled": bool(enabled)})
        except OSError:
            pass
        if enabled:
            self._wake_event.set()
        return self.status_snapshot()

    def status_snapshot(self) -> Dict[str, Any]:
        persisted = load_ota_state(self.ota_root_dir)
        with self._lock:
            return {
                "enabled": self._auto_update_enabled,
                "supervised": self.supervised,
                "active_source": self.active_source,
                "current_version": self.current_version,
                "current_version_code": self.current_version_code,
                "builtin_version": self.builtin_version,
                "builtin_version_code": self.builtin_version_code,
                "github_repo": self.github_repo,
                "github_branch": self.github_branch,
                "check_interval_sec": self.check_interval_sec,
                "state": self._state,
                "message": self._message,
                "last_check_ms": self._last_check_ms,
                "last_error": self._last_error,
                "remote_version": self._remote_version,
                "remote_version_code": self._remote_version_code,
                "remote_summary": self._remote_summary,
                "pending_restart_version": self._pending_restart_version,
                "last_updated_version": persisted.get("last_updated_version") or "",
                "last_updated_ts_ms": int(persisted.get("last_updated_ts_ms") or 0),
                "last_rollback_reason": persisted.get("last_rollback_reason") or "",
                "last_rollback_ts_ms": int(persisted.get("last_rollback_ts_ms") or 0),
            }

    def _emit_diag(self, reason_code: str, note: str) -> None:
        if self._on_diag_event is not None:
            try:
                self._on_diag_event(reason_code, note)
            except Exception:
                pass

    def _is_vehicle_busy(self) -> bool:
        if self._is_busy_fn is None:
            return False
        try:
            return bool(self._is_busy_fn())
        except Exception:
            return False

    def _build_rel_path(self, filename: str) -> str:
        return f"{self.github_subdir}/{filename}" if self.github_subdir else filename

    def _resolve_latest_commit_sha(self) -> Optional[str]:
        """尝试通过 GitHub API 获取分支最新 Commit SHA，用于绕过分支级 CDN 缓存延迟；限流或超时时静默降级。"""
        url = f"https://api.github.com/repos/{self.github_repo}/commits/{self.github_branch}"
        try:
            resp = self._http.get(
                url,
                headers={
                    "Accept": "application/vnd.github+json",
                    "User-Agent": "LeapAuto-Tracker-OTA/6.0",
                },
                timeout=6.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                sha = str(data.get("sha") or "").strip().lower()
                if _HEX_SHA_RE.match(sha):
                    return sha
        except Exception:
            pass
        return None

    def _build_candidate_file_urls(self, filename: str, pinned_sha: Optional[str]) -> List[Tuple[str, str]]:
        """构造多源官方可信下载链：(url, mode)，mode 为 'raw' 或 'gh_contents_api'。"""
        rel = self._build_rel_path(filename)
        urls: List[Tuple[str, str]] = []
        if pinned_sha:
            urls.extend(
                [
                    (f"https://testingcf.jsdelivr.net/gh/{self.github_repo}@{pinned_sha}/{rel}", "raw"),
                    (f"https://fastly.jsdelivr.net/gh/{self.github_repo}@{pinned_sha}/{rel}", "raw"),
                    (f"https://gcore.jsdelivr.net/gh/{self.github_repo}@{pinned_sha}/{rel}", "raw"),
                    (f"https://cdn.jsdelivr.net/gh/{self.github_repo}@{pinned_sha}/{rel}", "raw"),
                    (f"https://raw.githubusercontent.com/{self.github_repo}/{pinned_sha}/{rel}", "raw"),
                ]
            )
        ref = pinned_sha or self.github_branch
        urls.append(
            (f"https://api.github.com/repos/{self.github_repo}/contents/{rel}?ref={ref}", "gh_contents_api")
        )
        ts_bucket = int(time.time() // 60)
        urls.extend(
            [
                (f"https://raw.githubusercontent.com/{self.github_repo}/{self.github_branch}/{rel}?_t={ts_bucket}", "raw"),
                (f"https://testingcf.jsdelivr.net/gh/{self.github_repo}@{self.github_branch}/{rel}", "raw"),
                (f"https://fastly.jsdelivr.net/gh/{self.github_repo}@{self.github_branch}/{rel}", "raw"),
                (f"https://gcore.jsdelivr.net/gh/{self.github_repo}@{self.github_branch}/{rel}", "raw"),
                (f"https://cdn.jsdelivr.net/gh/{self.github_repo}@{self.github_branch}/{rel}", "raw"),
            ]
        )
        return urls

    def _fetch_bytes_from_source(self, url: str, mode: str, timeout: float = 10.0) -> Optional[bytes]:
        headers = {"User-Agent": "LeapAuto-Tracker-OTA/6.0", "Cache-Control": "no-cache"}
        if mode == "gh_contents_api":
            headers["Accept"] = "application/vnd.github+json"
        resp = self._http.get(url, headers=headers, timeout=timeout)
        if resp.status_code != 200:
            return None
        if mode == "gh_contents_api":
            payload = resp.json()
            if isinstance(payload, dict) and payload.get("encoding") == "base64" and payload.get("content"):
                b64_clean = "".join(str(payload["content"]).split())
                return base64.b64decode(b64_clean)
            return None
        return resp.content

    def _fetch_remote_manifest(self, pinned_sha: Optional[str]) -> Tuple[Optional[Dict[str, Any]], str]:
        candidates = self._build_candidate_file_urls("tracker-version.json", pinned_sha)
        best_manifest: Optional[Dict[str, Any]] = None
        last_err = "所有 GitHub / CDN 镜像源均连接超时或不可达"

        for url, mode in candidates:
            try:
                raw = self._fetch_bytes_from_source(url, mode, timeout=8.0)
                if not raw:
                    continue
                parsed = json.loads(raw.decode("utf-8"))
                if not isinstance(parsed, dict):
                    continue
                ver = str(parsed.get("latestVersion") or "").strip()
                code = int(parsed.get("latestVersionCode") or parse_version_code_fallback(ver))
                if not ver or code <= 0:
                    continue
                normalized = {**parsed, "latestVersion": ver, "latestVersionCode": code}
                if pinned_sha:
                    # 已锁定最新 Commit SHA 时，首个校验合法的镜像即为精确最新版
                    return normalized, ""
                if best_manifest is None or code > int(best_manifest["latestVersionCode"]):
                    best_manifest = normalized
                # 若通过 GitHub Contents API 或 Raw 主源成功拿到清单，无需继续遍历低优先级缓存源
                if mode == "gh_contents_api" or "raw.githubusercontent.com" in url:
                    return best_manifest, ""
            except Exception as exc:
                last_err = f"{type(exc).__name__}: {str(exc)[:100]}"
                continue

        if best_manifest is not None:
            return best_manifest, ""
        return None, last_err

    def _find_local_matching_file(self, filename: str, expected_sha256: str) -> Optional[bytes]:
        for base in (self.current_app_dir, self.builtin_dir):
            candidate = base / filename
            if candidate.is_file():
                try:
                    raw = normalize_ota_file_bytes(candidate.read_bytes())
                    if compute_ota_file_sha256(raw) == expected_sha256:
                        return raw
                except OSError:
                    continue
        return None

    def _download_verified_file(
        self,
        filename: str,
        expected_sha256: str,
        pinned_sha: Optional[str],
    ) -> Tuple[Optional[bytes], str]:
        local_hit = self._find_local_matching_file(filename, expected_sha256)
        if local_hit is not None:
            return local_hit, "local_reuse"

        last_reason = "network_unreachable"
        for url, mode in self._build_candidate_file_urls(filename, pinned_sha):
            try:
                raw = self._fetch_bytes_from_source(url, mode, timeout=15.0)
                if raw is None:
                    continue
                norm = normalize_ota_file_bytes(raw)
                actual_sha = compute_ota_file_sha256(norm)
                if actual_sha == expected_sha256:
                    return norm, url
                last_reason = f"sha256_mismatch_on_mirror(got={actual_sha[:10]},exp={expected_sha256[:10]})"
            except Exception as exc:
                last_reason = f"{type(exc).__name__}"
                continue
        return None, last_reason

    def _stage_and_activate_release(
        self,
        manifest: Dict[str, Any],
        pinned_sha: Optional[str],
    ) -> Tuple[bool, str]:
        remote_ver = str(manifest["latestVersion"])
        remote_code = int(manifest["latestVersionCode"])
        files_map = manifest.get("files")
        if not isinstance(files_map, dict) or "app.py" not in files_map:
            return False, "远端 tracker-version.json 缺少 files SHA-256 校验清单，已拒绝不安全更新"

        for fname, sha_val in files_map.items():
            if not is_safe_ota_filename(fname):
                return False, f"非法文件名被拦截: {fname}"
            if not _HEX_SHA256_RE.match(str(sha_val or "").strip().lower()):
                return False, f"文件 {fname} 缺少有效 64 位 SHA-256 摘要"

        releases_root = self.ota_root_dir / "releases"
        releases_root.mkdir(parents=True, exist_ok=True)
        staging_dir = self.ota_root_dir / f"staging_{remote_code}_{os.getpid()}"
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)
        staging_dir.mkdir(parents=True, exist_ok=True)

        try:
            for fname in sorted(files_map.keys()):
                exp_sha = str(files_map[fname]).strip().lower()
                content, src_info = self._download_verified_file(fname, exp_sha, pinned_sha)
                if content is None:
                    return False, f"拉取或校验文件 {fname} 失败（{src_info}），保留当前稳定版继续运行"
                (staging_dir / fname).write_bytes(content)

            # 全量 Python 源码预编译语法门禁（杜绝语法损坏或编码异常文件上线）
            for py_file in sorted(staging_dir.glob("*.py")):
                cfile = staging_dir / f".{py_file.stem}.ota_check.pyc"
                try:
                    py_compile.compile(str(py_file), cfile=str(cfile), doraise=True)
                finally:
                    if cfile.exists():
                        try:
                            cfile.unlink()
                        except OSError:
                            pass

            manifest_bytes = normalize_ota_file_bytes(
                (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            )
            (staging_dir / "tracker-version.json").write_bytes(manifest_bytes)

            ok_verify, verify_reason, _ = verify_release_directory_integrity(staging_dir, self.builtin_dir)
            if not ok_verify:
                return False, f"热更包完整性终检未通过: {verify_reason}"

            slot_name = f"v{remote_ver}_{remote_code}"
            final_slot_dir = releases_root / slot_name
            if final_slot_dir.exists():
                shutil.rmtree(final_slot_dir, ignore_errors=True)
            os.replace(str(staging_dir), str(final_slot_dir))

            _atomic_write_json(
                self.ota_root_dir / "active_release.json",
                {
                    "version": remote_ver,
                    "version_code": remote_code,
                    "slot_name": slot_name,
                    "activated_at_ms": now_epoch_ms(),
                },
            )
            save_ota_state(
                self.ota_root_dir,
                {
                    "last_updated_version": remote_ver,
                    "last_updated_version_code": remote_code,
                    "last_updated_ts_ms": now_epoch_ms(),
                },
            )
            return True, "ok"
        except Exception as exc:
            return False, f"部署热更包异常: {type(exc).__name__}: {str(exc)[:100]}"
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)

    def _trigger_restart_soon(self, target_version: str, delay_sec: float = 0.35) -> None:
        with self._lock:
            if self._restart_triggered or self._on_request_restart is None:
                return
            self._restart_triggered = True
            self._state = "restarting"
            self._pending_restart_version = target_version
            self._message = f"新版本 v{target_version} 校验就绪，正在 1 秒内无感热重启生效..."

        self._emit_diag("OTA_HOT_RESTART", f"from=v{self.current_version}->to=v{target_version}")

        def _fire() -> None:
            if delay_sec > 0:
                time.sleep(delay_sec)
            if self._on_request_restart is not None:
                self._on_request_restart()

        threading.Thread(target=_fire, name="leap-ota-restart-trigger", daemon=True).start()

    def check_and_apply(self, manual: bool = False, force_restart: bool = False) -> Dict[str, Any]:
        """执行一次 GitHub 远端版本对比与按需热更新（线程安全防重入）。"""
        if not self._check_lock.acquire(blocking=manual):
            return {**self.status_snapshot(), "ok": True, "action": "busy_checking"}

        try:
            check_ts = now_epoch_ms()
            with self._lock:
                auto_enabled = self._auto_update_enabled
                pending_target = self._pending_restart_version if self.supervised else ""
            if pending_target and (force_restart or not self._is_vehicle_busy()):
                self._trigger_restart_soon(pending_target, delay_sec=0.35 if manual else 0.0)
                return {**self.status_snapshot(), "ok": True, "action": "restarting", "target_version": pending_target}
            with self._lock:
                self._state = "checking"
                self._message = "正在从 GitHub 官方发布仓检查最新版本..."

            pinned_sha = self._resolve_latest_commit_sha()
            manifest, fetch_err = self._fetch_remote_manifest(pinned_sha)
            if manifest is None:
                with self._lock:
                    self._last_check_ms = check_ts
                    self._last_error = fetch_err
                    self._state = "check_error"
                    self._message = f"检查 GitHub 版本失败：{fetch_err}"
                return {**self.status_snapshot(), "ok": False, "action": "check_error", "error": fetch_err}

            remote_ver = str(manifest["latestVersion"])
            remote_code = int(manifest["latestVersionCode"])
            remote_sum = str(manifest.get("summary") or "")

            try:
                save_ota_state(
                    self.ota_root_dir,
                    {
                        "last_check_ms": check_ts,
                        "latest_remote_version": remote_ver,
                        "latest_remote_version_code": remote_code,
                        "latest_remote_summary": remote_sum,
                    },
                )
            except OSError:
                pass

            with self._lock:
                self._last_check_ms = check_ts
                self._last_error = ""
                self._remote_version = remote_ver
                self._remote_version_code = remote_code
                self._remote_summary = remote_sum

            if remote_code == self.current_version_code:
                with self._lock:
                    self._state = "up_to_date"
                    self._message = f"当前 v{self.current_version} 已是最新（与远端清单 v{remote_ver} 一致）"
                return {**self.status_snapshot(), "ok": True, "action": "up_to_date"}

            if remote_code < self.current_version_code:
                with self._lock:
                    self._state = "remote_manifest_stale"
                    self._message = f"远端清单缓存落后（读取到 v{remote_ver}，当前运行 v{self.current_version}），暂无法确认是否有更新版本"
                return {**self.status_snapshot(), "ok": True, "action": "remote_manifest_stale"}

            persisted = load_ota_state(self.ota_root_dir)
            blocked_codes = {int(x) for x in (persisted.get("blocked_version_codes") or []) if str(x).isdigit()}
            if remote_code in blocked_codes and not manual:
                with self._lock:
                    self._state = "blocked_bad_version"
                    self._message = f"远端 v{remote_ver} 曾触发启动保护回滚，已自动跳过等待下一修复版"
                return {**self.status_snapshot(), "ok": True, "action": "blocked_bad_version"}

            if not auto_enabled and not manual:
                with self._lock:
                    self._state = "update_available"
                    self._message = f"发现 GitHub 新版本 v{remote_ver}（自动热更新已关闭，可点击立即更新）"
                return {**self.status_snapshot(), "ok": True, "action": "update_available"}

            # 底层 Docker Python 依赖库变更门禁
            files_map = manifest.get("files") if isinstance(manifest.get("files"), dict) else {}
            builtin_req_path = self.builtin_dir / "requirements.txt"
            req_changed = False
            if builtin_req_path.is_file() and files_map.get("requirements.txt"):
                builtin_req_sha = compute_ota_file_sha256(builtin_req_path.read_bytes())
                req_changed = str(files_map["requirements.txt"]).strip().lower() != builtin_req_sha
            if manifest.get("requiresDockerRebuild") is True or req_changed:
                msg = f"发现新版本 v{remote_ver}，该版本新增了底层 Docker 依赖，需手动同步空间文件重新构建镜像"
                with self._lock:
                    self._state = "requires_docker_rebuild"
                    self._message = msg
                self._emit_diag("OTA_SKIP_DOCKER_DEPS", f"remote=v{remote_ver}")
                return {**self.status_snapshot(), "ok": True, "action": "requires_docker_rebuild"}

            with self._lock:
                self._state = "downloading"
                self._message = f"发现 GitHub 新版本 v{remote_ver}，正在拉取并校验 SHA-256..."

            ok_stage, stage_msg = self._stage_and_activate_release(manifest, pinned_sha)
            if not ok_stage:
                with self._lock:
                    self._state = "stage_error"
                    self._last_error = stage_msg
                    self._message = stage_msg
                self._emit_diag("OTA_STAGE_FAILED", f"v{remote_ver}:{stage_msg[:90]}")
                return {**self.status_snapshot(), "ok": False, "action": "stage_error", "error": stage_msg}

            self._emit_diag("OTA_STAGED", f"from=v{self.current_version}->to=v{remote_ver}")

            if not self.supervised or self._on_request_restart is None:
                with self._lock:
                    self._state = "staged_manual_restart"
                    self._pending_restart_version = remote_ver
                    self._message = f"新版本 v{remote_ver} 已下载校验就绪（当前非守护模式，重启容器/进程即生效）"
                return {
                    **self.status_snapshot(),
                    "ok": True,
                    "action": "staged_manual_restart",
                    "target_version": remote_ver,
                }

            if self._is_vehicle_busy() and not force_restart:
                with self._lock:
                    self._state = "staged_waiting_idle"
                    self._pending_restart_version = remote_ver
                    self._message = f"新版本 v{remote_ver} 已下载校验就绪，检测到行程进行中，将在停车结单后自动无感切换"
                return {
                    **self.status_snapshot(),
                    "ok": True,
                    "action": "staged_waiting_idle",
                    "target_version": remote_ver,
                }

            self._trigger_restart_soon(remote_ver, delay_sec=0.35 if manual else 0.0)
            return {
                **self.status_snapshot(),
                "ok": True,
                "action": "restarting",
                "target_version": remote_ver,
            }
        finally:
            self._check_lock.release()

    def _loop(self) -> None:
        # 容器启动后先静默让出 45 秒供健康检查与首轮车况采样完成，再执行首次 GitHub 版本巡检
        if self._wake_event.wait(timeout=45.0):
            self._wake_event.clear()
        while not self._stop_event.is_set():
            with self._lock:
                pending_v = self._pending_restart_version
                auto_on = self._auto_update_enabled

            if pending_v and self.supervised and not self._is_vehicle_busy():
                self._trigger_restart_soon(pending_v, delay_sec=0.0)
                return

            if auto_on and not pending_v:
                try:
                    self.check_and_apply(manual=False, force_restart=False)
                except Exception:
                    pass

            with self._lock:
                has_pending = bool(self._pending_restart_version)

            if has_pending:
                wait_sec = 20.0
            else:
                jitter = random.uniform(0.90, 1.10)
                wait_sec = max(60.0, float(self.check_interval_sec) * jitter)

            self._wake_event.wait(timeout=wait_sec)
            self._wake_event.clear()


def refresh_local_manifest_file_hashes(ms_dir: Path) -> Dict[str, Any]:
    """发版辅助函数：计算 lp-tracker-ms 受管运行文件的规范化 SHA-256 并写回 tracker-version.json。"""
    mpath = ms_dir / "tracker-version.json"
    data = json.loads(mpath.read_text(encoding="utf-8"))
    if "requiresDockerRebuild" not in data:
        data["requiresDockerRebuild"] = False
    data["files"] = compute_directory_manifest_hashes(ms_dir)
    raw = normalize_ota_file_bytes((json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    mpath.write_bytes(raw)
    return data


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="LeapAuto Cloud Tracker OTA Manifest Helper")
    parser.add_argument(
        "--refresh-manifest",
        action="store_true",
        help="Recompute normalized SHA-256 hashes for runtime files in tracker-version.json",
    )
    args = parser.parse_args()
    if args.refresh_manifest:
        here = Path(__file__).resolve().parent
        updated = refresh_local_manifest_file_hashes(here)
        print(
            f"Refreshed tracker-version.json v{updated.get('latestVersion')} "
            f"with {len(updated.get('files', {}))} verified runtime file hashes."
        )
