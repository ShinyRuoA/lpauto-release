"""魔搭创空间 / Docker 容器守护启动器（Bootstrap Supervisor & Crash-Rollback Watchdog）。

职责：
1. 启动仲裁：对比镜像内置目录（`/home/user/app`）与持久化热更槽位（`/mnt/workspace/lp_ota/releases/...`）的版本号、
   逐文件 SHA-256 指纹与 `requirements.txt` 依赖兼容性，自动加载更高且完好的版本（容器重启或宿主机迁移永不回退旧版）；
2. 无感热切换：当子进程下载校验完 GitHub 新版本并以 `EXIT_CODE_OTA_RESTART (42)` 优雅退出（释放端口与 SQLite WAL 锁）后，
   0.1 秒内原地拉起新版本子进程并清理退役旧槽位；
3. 防变砖看门狗：若某个热更版本在启动 45 秒内未通过本地 `/health` 探针或启动初期异常崩溃，自动将该故障版本号加入隔离熔断表，
   秒级回滚至镜像内置保底稳定版，确保用户采集服务永不死机。
"""

from __future__ import annotations

import argparse
import os
import shutil
import signal
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

BUILTIN_DIR = Path(__file__).resolve().parent
if str(BUILTIN_DIR) not in sys.path:
    sys.path.insert(0, str(BUILTIN_DIR))

from ota_updater import (  # noqa: E402
    EXIT_CODE_OTA_RESTART,
    is_safe_ota_filename,
    load_ota_state,
    now_epoch_ms,
    read_local_manifest,
    resolve_ota_root_dir,
    save_ota_state,
    verify_release_directory_integrity,
)

DEFAULT_HEALTH_TIMEOUT_SEC = 45.0
DEFAULT_MIN_STABLE_UPTIME_SEC = 15.0


@dataclass(frozen=True)
class BootTarget:
    source: str  # "builtin" | "ota"
    app_dir: Path
    version: str
    version_code: int
    builtin_version: str
    builtin_version_code: int
    slot_name: str = ""


def _cleanup_unused_ota_slots(ota_root: Path, keep_slot_name: str = "") -> None:
    for item in ota_root.glob("staging_*"):
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
    releases_dir = ota_root / "releases"
    if not releases_dir.is_dir():
        return
    for slot in releases_dir.iterdir():
        if slot.is_dir() and slot.name != keep_slot_name:
            shutil.rmtree(slot, ignore_errors=True)


def select_boot_target(builtin_dir: Path, ota_root: Path, entry_script: str = "app.py") -> BootTarget:
    """仲裁本次应启动镜像内置版还是持久盘 OTA 热更版，并自动清理过期或损坏槽位。"""
    b_manifest = read_local_manifest(builtin_dir)
    b_ver = str(b_manifest.get("latestVersion") or "0.0.0")
    b_code = int(b_manifest.get("latestVersionCode") or 0)

    active_file = ota_root / "active_release.json"
    if not active_file.is_file():
        _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
        return BootTarget("builtin", builtin_dir, b_ver, b_code, b_ver, b_code)

    state = load_ota_state(ota_root)
    blocked = {int(x) for x in (state.get("blocked_version_codes") or []) if str(x).isdigit()}

    try:
        import json

        ptr = json.loads(active_file.read_text(encoding="utf-8"))
        slot_name = str(ptr.get("slot_name") or "").strip()
    except Exception:
        slot_name = ""

    if not slot_name or not is_safe_ota_filename(slot_name):
        try:
            active_file.unlink()
        except OSError:
            pass
        _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
        return BootTarget("builtin", builtin_dir, b_ver, b_code, b_ver, b_code)

    slot_dir = (ota_root / "releases" / slot_name).resolve()
    if not slot_dir.is_dir() or not (slot_dir / entry_script).is_file():
        try:
            active_file.unlink()
        except OSError:
            pass
        _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
        return BootTarget("builtin", builtin_dir, b_ver, b_code, b_ver, b_code)

    ok, reason, ota_manifest = verify_release_directory_integrity(slot_dir, builtin_dir)
    ota_ver = str(ota_manifest.get("latestVersion") or "0.0.0")
    ota_code = int(ota_manifest.get("latestVersionCode") or 0)

    # 若用户手动重新上传构建了更新（或相同）版本的 Docker 镜像，自动退役旧 OTA 槽位，直接使用新镜像
    if ota_code <= b_code:
        try:
            active_file.unlink()
        except OSError:
            pass
        _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
        return BootTarget("builtin", builtin_dir, b_ver, b_code, b_ver, b_code)

    if ota_code in blocked or not ok:
        try:
            active_file.unlink()
        except OSError:
            pass
        if not ok:
            save_ota_state(
                ota_root,
                {
                    "last_rollback_reason": f"热更目录 v{ota_ver} 校验未通过 ({reason})，已自动切回内置稳定版 v{b_ver}",
                    "last_rollback_ts_ms": now_epoch_ms(),
                },
            )
        _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
        return BootTarget("builtin", builtin_dir, b_ver, b_code, b_ver, b_code)

    _cleanup_unused_ota_slots(ota_root, keep_slot_name=slot_name)
    return BootTarget("ota", slot_dir, ota_ver, ota_code, b_ver, b_code, slot_name=slot_name)


def quarantine_and_rollback_ota(ota_root: Path, target: BootTarget, reason: str) -> None:
    """将启动失败的热更版本记入熔断名单并回滚至镜像内置稳定版。"""
    state = load_ota_state(ota_root)
    blocked = [int(x) for x in (state.get("blocked_version_codes") or []) if str(x).isdigit()]
    if target.version_code > 0 and target.version_code not in blocked:
        blocked.append(target.version_code)
    active_file = ota_root / "active_release.json"
    if active_file.exists():
        try:
            active_file.unlink()
        except OSError:
            pass
    _cleanup_unused_ota_slots(ota_root, keep_slot_name="")
    save_ota_state(
        ota_root,
        {
            "blocked_version_codes": blocked[-20:],
            "last_rollback_reason": reason,
            "last_rollback_ts_ms": now_epoch_ms(),
        },
    )
    print(f"[Bootstrap-Watchdog] {reason}", flush=True)


def probe_local_health(port: int, timeout_sec: float = 1.5) -> bool:
    url = f"http://127.0.0.1:{port}/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_sec) as resp:
            return int(getattr(resp, "status", 0)) == 200
    except Exception:
        return False


def _safe_resolve(path_str: str) -> Optional[Path]:
    try:
        return Path(path_str).resolve()
    except OSError:
        return None


def build_child_env(builtin_dir: Path, ota_root: Path, target: BootTarget) -> dict[str, str]:
    env = dict(os.environ)
    env["LP_OTA_SUPERVISED"] = "1"
    env["LP_OTA_BUILTIN_DIR"] = str(builtin_dir)
    env["LP_OTA_BUILTIN_VERSION"] = target.builtin_version
    env["LP_OTA_BUILTIN_VERSION_CODE"] = str(target.builtin_version_code)
    env["LP_OTA_ACTIVE_SOURCE"] = target.source
    env["LP_OTA_ROOT_DIR"] = str(ota_root)

    builtin_resolved = _safe_resolve(str(builtin_dir))
    existing_py_path = env.get("PYTHONPATH", "").strip()
    parts = [
        p
        for p in existing_py_path.split(os.pathsep)
        if p and (_safe_resolve(p) != builtin_resolved)
    ]
    parts.insert(0, str(target.app_dir))
    env["PYTHONPATH"] = os.pathsep.join(parts)
    return env


def run_supervisor(
    builtin_dir: Path = BUILTIN_DIR,
    ota_root: Optional[Path] = None,
    entry_script: str = "app.py",
    health_timeout_sec: float = DEFAULT_HEALTH_TIMEOUT_SEC,
    min_stable_uptime_sec: float = DEFAULT_MIN_STABLE_UPTIME_SEC,
    probe_fn=probe_local_health,
) -> int:
    resolved_builtin = builtin_dir.resolve()
    resolved_ota_root = (ota_root or resolve_ota_root_dir(resolved_builtin)).resolve()
    port = int(os.getenv("PORT") or os.getenv("GRADIO_SERVER_PORT") or "7860")
    raw_secret = os.getenv("API_SECRET", "").strip()
    try:
        from service import validate_api_secret_strength  # type: ignore

        has_valid_secret = validate_api_secret_strength(raw_secret) is None
    except Exception:
        has_valid_secret = len(raw_secret) >= 8

    shutting_down = False
    active_proc: Optional[subprocess.Popen] = None
    ota_late_crash_counts: dict[int, int] = {}

    def _handle_stop_signal(signum: int, _frame) -> None:
        nonlocal shutting_down
        shutting_down = True
        proc = active_proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass

    try:
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)
    except ValueError:
        # 非主线程单测调用时允许跳过信号注册
        pass

    while not shutting_down:
        target = select_boot_target(resolved_builtin, resolved_ota_root, entry_script=entry_script)
        script_path = target.app_dir / entry_script
        child_env = build_child_env(resolved_builtin, resolved_ota_root, target)
        print(
            f"[Bootstrap] 启动采集服务 v{target.version} (source={target.source}, dir={target.app_dir})",
            flush=True,
        )
        proc = subprocess.Popen(
            [sys.executable, "-u", str(script_path)],
            cwd=str(target.app_dir),
            env=child_env,
        )
        active_proc = proc
        started_monotonic = time.monotonic()

        if target.source == "ota" and has_valid_secret:
            healthy = False
            rollback_triggered = False
            deadline = started_monotonic + health_timeout_sec
            while time.monotonic() < deadline and not shutting_down:
                rc = proc.poll()
                if rc is not None:
                    if rc in (0, EXIT_CODE_OTA_RESTART):
                        break
                    quarantine_and_rollback_ota(
                        resolved_ota_root,
                        target,
                        f"热更版 v{target.version} 启动阶段异常退出 (code={rc})，已自动回滚至内置版 v{target.builtin_version}",
                    )
                    rollback_triggered = True
                    break
                if probe_fn(port):
                    healthy = True
                    break
                time.sleep(0.4)

            if rollback_triggered:
                active_proc = None
                continue

            if not healthy and proc.poll() is None and not shutting_down:
                try:
                    proc.terminate()
                    proc.wait(timeout=5.0)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
                quarantine_and_rollback_ota(
                    resolved_ota_root,
                    target,
                    f"热更版 v{target.version} 启动 {int(health_timeout_sec)}s 未通过 /health 自检，已自动回滚至内置版 v{target.builtin_version}",
                )
                active_proc = None
                continue

            # 通过 /health 后继续观察早期稳定窗口，防止启动后几秒内闪退循环
            if healthy and not shutting_down:
                stable_deadline = time.monotonic() + min_stable_uptime_sec
                while time.monotonic() < stable_deadline and not shutting_down:
                    rc = proc.poll()
                    if rc is not None:
                        if rc not in (0, EXIT_CODE_OTA_RESTART):
                            quarantine_and_rollback_ota(
                                resolved_ota_root,
                                target,
                                f"热更版 v{target.version} 启动早期闪退 (code={rc})，已自动回滚至内置版 v{target.builtin_version}",
                            )
                            rollback_triggered = True
                        break
                    time.sleep(0.4)
                if rollback_triggered:
                    active_proc = None
                    continue

        rc = proc.wait()
        active_proc = None

        if shutting_down:
            return 0 if rc in (0, -signal.SIGTERM, -signal.SIGINT, EXIT_CODE_OTA_RESTART) else int(rc)

        if rc == EXIT_CODE_OTA_RESTART:
            print("[Bootstrap] 收到 OTA 热更新切换指令 (code=42)，正在无缝切换至新版本...", flush=True)
            continue

        if target.source == "ota" and has_valid_secret and rc != 0:
            uptime_sec = time.monotonic() - started_monotonic
            crash_cnt = ota_late_crash_counts.get(target.version_code, 0) + 1
            ota_late_crash_counts[target.version_code] = crash_cnt
            if uptime_sec < 180.0 or crash_cnt >= 2:
                quarantine_and_rollback_ota(
                    resolved_ota_root,
                    target,
                    f"热更版 v{target.version} 运行异常退出 (code={rc}, uptime={int(uptime_sec)}s)，已自动回滚至内置版 v{target.builtin_version}",
                )
                continue
            print(f"[Bootstrap-Watchdog] 热更版 v{target.version} 意外退出 (code={rc})，正在原地拉起恢复...", flush=True)
            time.sleep(1.0)
            continue

        return int(rc)

    if active_proc is not None and active_proc.poll() is None:
        try:
            active_proc.terminate()
            active_proc.wait(timeout=8.0)
        except Exception:
            try:
                active_proc.kill()
            except Exception:
                pass
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="LeapAuto ModelScope OTA Supervisor")
    parser.add_argument("--entry", default="app.py", help="Target FastAPI entry script name")
    args = parser.parse_args()
    sys.exit(run_supervisor(entry_script=args.entry))


if __name__ == "__main__":
    main()
