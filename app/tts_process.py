from __future__ import annotations

import json
import os
import socket
import subprocess
import threading
import urllib.request
from pathlib import Path

from .tts_config import ROOT, config_path, ensure_config, read_config, save_config

_lock = threading.Lock()


def _owned_process(root: Path, cfg: dict):
    """Return only the PID whose command line belongs to this exact test copy."""
    import psutil
    pid_file = config_path(cfg, "runtime_path", root) / "server.pid"
    try:
        process = psutil.Process(int(pid_file.read_text(encoding="ascii")))
        expected = str(root / "scripts" / "cosyvoice_server.py").casefold()
        return process if expected in [part.casefold() for part in process.cmdline()] else None
    except (OSError, ValueError, psutil.Error):
        return None


def stop(root: Path = ROOT) -> bool:
    """Stop this test copy's verified TTS process without touching services by name or port."""
    import psutil
    cfg = read_config(root)
    process = _owned_process(root, cfg)
    if process is None:
        return False
    processes = process.children(recursive=True) + [process]
    for item in reversed(processes):
        try:
            item.terminate()
        except psutil.Error:
            pass
    _, alive = psutil.wait_procs(processes, timeout=5)
    for item in alive:
        try:
            item.kill()
        except psutil.Error:
            pass
    (config_path(cfg, "runtime_path", root) / "server.pid").unlink(missing_ok=True)
    return True


def health(root: Path = ROOT) -> dict:
    cfg = read_config(root)
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{cfg['port']}/health", timeout=2) as response:
            result = json.load(response)
        if result.get("engine") != "cosyvoice" or result.get("instance") != str(root.resolve()):
            raise ValueError("port belongs to another service")
        return result
    except Exception:
        status = {"status": "unavailable", "loaded": False, "engine": "cosyvoice", "model": cfg["model_id"],
                  "device": "—", "cuda": False, "port": cfg["port"], "message": "本地配音服务未运行，请点击启动服务。"}
        if _owned_process(root, cfg) is not None:
            status.update(status="loading", message="CosyVoice 3 服务正在启动…")
        download = config_path(cfg, "runtime_path", root) / "download.json"
        if download.is_file():
            try:
                data = json.loads(download.read_text(encoding="utf-8"))
                if data.get("status") == "downloading":
                    import psutil
                    if psutil.pid_exists(int(data.get("pid", 0))):
                        status.update(status="downloading", message="正在下载模型，可继续编辑文案。")
                    else:
                        status.update(status="failed", message="模型下载已中断，可点击下载继续。")
                elif data.get("status") == "failed":
                    status.update(status="failed", message=data["message"])
            except (OSError, ValueError):
                pass
        return status


def start(root: Path = ROOT) -> dict:
    with _lock:
        current = health(root)
        if current["status"] in {"ready", "loading", "busy", "not_installed", "load_failed", "unloaded"}:
            return current
        cfg = ensure_config(root)
        if _owned_process(root, cfg) is not None:
            return current
        python = config_path(cfg, "python_path", root)
        if not python.is_file():
            return {**current, "status": "not_installed", "message": "CosyVoice 环境未安装，请运行 scripts/setup_cosyvoice.ps1。"}
        port = int(cfg["port"])
        for candidate in range(port, min(port + 100, 65536)):
            if candidate in (8000, 18081):
                continue
            with socket.socket() as sock:
                try:
                    sock.bind(("127.0.0.1", candidate))
                except OSError:
                    continue
                port = candidate
                break
        else:
            raise RuntimeError("没有找到可用的独立配音端口。")
        cfg["port"] = port
        save_config(cfg, root)
        logs = config_path(cfg, "log_path", root)
        logs.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env.update(PYTHONUTF8="1", HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", OMP_NUM_THREADS="4")
        with (logs / "service.log").open("a", encoding="utf-8") as output:
            process = subprocess.Popen([str(python), str(root / "scripts" / "cosyvoice_server.py")],
                cwd=str(root), env=env, stdin=subprocess.DEVNULL, stdout=output, stderr=output,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0))
        runtime = config_path(cfg, "runtime_path", root)
        runtime.mkdir(parents=True, exist_ok=True)
        (runtime / "server.pid").write_text(str(process.pid), encoding="ascii")
        return {**current, "status": "loading", "port": port, "message": "CosyVoice 3 服务启动中…"}


def download(root: Path = ROOT) -> dict:
    with _lock:
        current = health(root)
        if current.get("status") == "downloading":
            return current
        cfg = ensure_config(root)
        python = config_path(cfg, "python_path", root)
        if not python.is_file():
            raise RuntimeError("请先运行 scripts/setup_cosyvoice.ps1 安装独立环境。")
        logs = config_path(cfg, "log_path", root)
        logs.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env.pop("HF_HUB_OFFLINE", None)
        env.pop("TRANSFORMERS_OFFLINE", None)
        with (logs / "download.log").open("a", encoding="utf-8") as output:
            subprocess.Popen([str(python), str(root / "scripts" / "download_cosyvoice.py")], cwd=str(root),
                env=env, stdout=output, stderr=output, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return {"status": "downloading", "message": "模型开始下载，可继续编辑文案。"}
