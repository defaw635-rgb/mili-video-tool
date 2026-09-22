from __future__ import annotations

import sys
from pathlib import Path

import psutil


ROOT = Path(__file__).resolve().parent.parent
PID_FILE = ROOT / "runtime_test" / "server.pid"


def main() -> int:
    sys.path.insert(0, str(ROOT))
    from app.tts_process import stop as stop_tts
    stop_tts(ROOT)
    if not PID_FILE.exists():
        print("SmartCut 测试版当前没有运行。")
        return 0
    try:
        pid = int(PID_FILE.read_text(encoding="ascii").strip())
        process = psutil.Process(pid)
    except (ValueError, OSError, psutil.Error):
        PID_FILE.unlink(missing_ok=True)
        print("测试版 PID 已失效，已清理。")
        return 0

    command_parts = process.cmdline()
    command = " ".join(command_parts).casefold()
    expected_script = str(ROOT / "scripts" / "test_background_server.py").casefold()
    relative_script = str(Path("scripts") / "test_background_server.py").casefold()
    try:
        process_root = Path(process.cwd()).resolve()
    except (OSError, psutil.Error):
        process_root = Path()
    relative_match = relative_script in command and process_root == ROOT.resolve()
    if expected_script not in command and not relative_match:
        print("安全检查未通过：PID 不属于 SmartCut-Test，拒绝停止。", file=sys.stderr)
        return 2

    processes = process.children(recursive=True) + [process]
    for item in reversed(processes):
        try:
            item.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(processes, timeout=8)
    for item in alive:
        try:
            item.kill()
        except psutil.Error:
            pass
    PID_FILE.unlink(missing_ok=True)
    print("SmartCut 测试版已停止；正式版未受影响。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
