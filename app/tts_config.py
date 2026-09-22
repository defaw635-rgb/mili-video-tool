from __future__ import annotations

import json
import os
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULTS = {
    "engine": "cosyvoice", "port": 18082, "device": "auto", "fp16": True,
    "model_id": "FunAudioLLM/Fun-CosyVoice3-0.5B-2512",
    "model_path": "models/cosyvoice/Fun-CosyVoice3-0.5B",
    "python_path": "runtime_voice/smartcut-cosyvoice/Scripts/python.exe",
    "source_path": "runtime_voice/CosyVoice", "voice_path": "data_test/tts/voices",
    "log_path": "logs_test/tts", "runtime_path": "runtime_voice/service",
    "default_style": "douyin_ecommerce_natural", "default_speed": 1.0,
    "default_gap_ms": 150, "concurrency": 1,
    "audio": {"sample_rate": 48000, "silence_db": -55, "natural_release_ms": 180,
              "target_rms_db": -20, "max_gain_db": 6, "peak_db": -1},
}


def read_config(root: Path = ROOT) -> dict:
    path = root / "tts_config.json"
    config = {**DEFAULTS, "audio": dict(DEFAULTS["audio"])}
    if path.is_file():
        saved = json.loads(path.read_text(encoding="utf-8-sig"))
        config.update(saved)
        config["audio"] = {**DEFAULTS["audio"], **saved.get("audio", {})}
    if int(config["port"]) in (8000, 18081) or not 1024 <= int(config["port"]) <= 65535:
        raise ValueError("TTS 端口必须独立于 8000 / 18081。")
    return config


def save_config(config: dict, root: Path = ROOT) -> None:
    path = root / "tts_config.json"
    temp = path.with_suffix(".json.tmp")
    temp.write_text(json.dumps(config, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, path)


def ensure_config(root: Path = ROOT) -> dict:
    config = read_config(root)
    if not config.get("token"):
        config["token"] = secrets.token_urlsafe(32)
        save_config(config, root)
    return config


def config_path(config: dict, key: str, root: Path = ROOT) -> Path:
    return (root / config[key]).resolve()
