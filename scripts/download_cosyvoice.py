from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from app.tts_config import ensure_config, config_path


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", choices=["huggingface", "modelscope"], default="huggingface")
    args = parser.parse_args()
    config = ensure_config()
    runtime = config_path(config, "runtime_path")
    runtime.mkdir(parents=True, exist_ok=True)
    status_file = runtime / "download.json"
    os.environ["HF_HOME"] = str(ROOT / "runtime_voice" / "cosyvoice_download_cache")
    os.environ["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
    os.environ["HF_HUB_DISABLE_XET"] = "1"
    os.environ["HF_HUB_DOWNLOAD_TIMEOUT"] = "120"
    target = config_path(config, "model_path")

    def status(state, message):
        status_file.write_text(json.dumps({"status": state, "message": message, "pid": os.getpid(), "updated_at": datetime.now().isoformat()}, ensure_ascii=False), encoding="utf-8")
        print(message, flush=True)

    status("downloading", "正在下载 CosyVoice 3 模型，支持续传。")
    errors = []
    for source in [args.source, "modelscope" if args.source == "huggingface" else "huggingface"]:
        try:
            if source == "huggingface":
                from huggingface_hub import snapshot_download
                snapshot_download(config["model_id"], local_dir=str(target), max_workers=3,
                                  ignore_patterns=["*.zip", "*.engine", "*.plan", "*.tar", "*.trt", "*.png", "*.jpg", "llm.rl.pt", "*.batch.onnx", "flow.decoder.*"])
            else:
                from modelscope import snapshot_download
                snapshot_download(config["model_id"], local_dir=str(target), ignore_file_pattern=[r".*\.zip", r".*\.plan"])
            required = ["cosyvoice3.yaml", "llm.pt", "flow.pt", "hift.pt", "campplus.onnx", "speech_tokenizer_v3.onnx", "CosyVoice-BlankEN/config.json"]
            if not all((target / name).is_file() for name in required):
                raise RuntimeError("模型文件不完整")
            status("available", "CosyVoice 3 模型下载完成。")
            # First install should become usable without a second terminal or manual command.
            from app.tts_process import start
            start(ROOT)
            return 0
        except Exception as exc:
            errors.append(f"{source}: {type(exc).__name__}")
            print(f"{source} 下载未完成，将尝试备用下载源：{type(exc).__name__}", flush=True)
    status("failed", "模型下载失败，可重新下载续传。" + " / ".join(errors))
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
