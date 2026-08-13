# -*- coding: utf-8 -*-
"""运行期保险：防止 ffmpeg/ffprobe 卡死、磁盘不足、残留进程和半成品覆盖。"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

PROBE_TIMEOUT_SECONDS = 20
MIN_COMMAND_TIMEOUT_SECONDS = 180
MAX_COMMAND_TIMEOUT_SECONDS = 7200
COMMAND_TIMEOUT_PER_OUTPUT_SECOND = 15
POLL_INTERVAL_SECONDS = 0.25
MIN_FREE_BYTES = 1024 * 1024 * 1024  # 1 GB


def infer_media_seconds(cmd: list[str]) -> float:
    """从 ffmpeg 参数里的 -t 粗略推断本步骤输出时长。"""
    best = 0.0
    for index, value in enumerate(cmd[:-1]):
        if value != "-t":
            continue
        try:
            best = max(best, float(cmd[index + 1]))
        except Exception:
            pass
    return best


def infer_command_timeout(cmd: list[str]) -> float:
    seconds = infer_media_seconds(cmd)
    if seconds <= 0:
        return float(MIN_COMMAND_TIMEOUT_SECONDS)
    return float(
        max(
            MIN_COMMAND_TIMEOUT_SECONDS,
            min(MAX_COMMAND_TIMEOUT_SECONDS, 60 + seconds * COMMAND_TIMEOUT_PER_OUTPUT_SECOND),
        )
    )


def kill_process_tree(process: subprocess.Popen) -> None:
    """尽量终止整个 ffmpeg 子进程树，避免取消后后台仍占用 CPU。"""
    if process.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                timeout=10,
            )
        else:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
    except Exception:
        try:
            process.kill()
        except Exception:
            pass
    try:
        process.wait(timeout=10)
    except Exception:
        pass


def run_process_safe(
    cmd: list[str],
    *,
    env: dict[str, str] | None = None,
    cancel_event=None,
    timeout: float | None = None,
) -> tuple[int, str]:
    """运行外部命令，并提供超时、取消、进程树清理和有限日志缓存。"""
    cmd = [str(item) for item in cmd]
    timeout = float(timeout or infer_command_timeout(cmd))
    started = time.monotonic()
    log_file = tempfile.NamedTemporaryFile(prefix="mix_cmd_", suffix=".log", delete=False)
    log_path = Path(log_file.name)
    log_file.close()
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    popen_kwargs = {}
    if os.name == "nt":
        creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    else:
        popen_kwargs["start_new_session"] = True

    try:
        with log_path.open("wb") as stream:
            process = subprocess.Popen(
                cmd,
                stdout=stream,
                stderr=subprocess.STDOUT,
                env=env,
                creationflags=creationflags,
                **popen_kwargs,
            )
            while process.poll() is None:
                if cancel_event is not None and cancel_event.is_set():
                    kill_process_tree(process)
                    raise RuntimeError("用户已取消导出，已终止当前 FFmpeg 进程。")
                elapsed = time.monotonic() - started
                if elapsed > timeout:
                    kill_process_tree(process)
                    raise TimeoutError(
                        f"外部处理超过 {int(timeout)} 秒仍未结束，已自动终止，防止工具一直卡住。"
                    )
                time.sleep(POLL_INTERVAL_SECONDS)
            return_code = int(process.returncode or 0)

        try:
            data = log_path.read_bytes()
        except Exception:
            data = b""
        # 只保留末尾日志，避免异常输出占满内存。
        data = data[-200_000:]
        for encoding in ("utf-8", "gb18030", "mbcs"):
            try:
                output = data.decode(encoding)
                break
            except Exception:
                output = ""
        if not output and data:
            output = data.decode("utf-8", errors="replace")
        return return_code, output
    finally:
        try:
            log_path.unlink(missing_ok=True)
        except Exception:
            pass


def ensure_writable_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    probe = path / f".mix_write_test_{os.getpid()}_{int(time.time() * 1000)}.tmp"
    try:
        probe.write_bytes(b"ok")
        probe.unlink()
    except Exception as exc:
        raise RuntimeError(f"输出文件夹不可写：{path}\n{exc}") from exc


def free_bytes(path: Path) -> int:
    target = path
    while not target.exists() and target.parent != target:
        target = target.parent
    return int(shutil.disk_usage(target).free)


def ensure_free_space(path: Path, required_bytes: int = MIN_FREE_BYTES) -> int:
    free = free_bytes(path)
    if free < max(MIN_FREE_BYTES, int(required_bytes)):
        required_gb = max(MIN_FREE_BYTES, int(required_bytes)) / (1024 ** 3)
        free_gb = free / (1024 ** 3)
        raise RuntimeError(
            f"磁盘剩余空间不足：当前约 {free_gb:.2f} GB，建议至少保留 {required_gb:.2f} GB。"
        )
    return free


def validate_media_file(ffprobe: str, path: Path, timeout: int = PROBE_TIMEOUT_SECONDS) -> float:
    """验证输出文件存在、非空、可被 ffprobe 读取并返回时长。"""
    if not path.exists() or path.stat().st_size < 1024:
        raise RuntimeError(f"输出文件为空或不完整：{path}")
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration",
                "-of",
                "default=noprint_wrappers=1:nokey=1",
                str(path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=timeout,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"验证输出视频超时：{path.name}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "ffprobe 无法读取文件").strip()[-1000:]
        raise RuntimeError(f"输出视频校验失败：{path.name}\n{detail}")
    try:
        duration = float((result.stdout or "0").strip())
    except Exception:
        duration = 0.0
    if duration <= 0:
        raise RuntimeError(f"输出视频时长无效：{path.name}")
    return duration


def cleanup_stale_temp_dirs(parent: Path, prefix: str = ".mix_tmp_", older_than_hours: int = 24) -> int:
    """清理超过指定时间的历史临时目录，不碰本次任务目录。"""
    if not parent.exists():
        return 0
    cutoff = time.time() - max(1, older_than_hours) * 3600
    removed = 0
    for item in parent.glob(prefix + "*"):
        try:
            if item.stat().st_mtime >= cutoff:
                continue
            if item.is_dir():
                shutil.rmtree(item, ignore_errors=True)
            else:
                item.unlink(missing_ok=True)
            removed += 1
        except Exception:
            pass
    return removed
