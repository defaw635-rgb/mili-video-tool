from __future__ import annotations

import json
import logging
import os
import re
import shutil
import threading
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Protocol

from .copywriting_tts import AVAILABLE_VOICES, QWEN_VOICES, EdgeTTSProvider, TTSProviderError
from .database import now_text
from .tts_config import ROOT, config_path, read_config
from .tts_audio import AudioProcessor
from . import tts_process


class TTSProvider(Protocol):
    def load(self) -> dict: ...
    def health(self) -> dict: ...
    def synthesize(self, text: str, voice_id: str, speed: float, output_wav: Path) -> Path: ...
    def clone_voice(self, user_id: int, name: str, reference: bytes, extension: str, text: str, tags: list, authorized: bool) -> dict: ...
    def list_voices(self, user_id: int) -> list[dict]: ...
    def delete_voice(self, user_id: int, voice_id: str) -> None: ...
    def preview(self, *args, **kwargs) -> Path: ...
    def unload(self) -> dict: ...


class CosyVoiceProvider:
    name = "CosyVoice 3"

    def __init__(self, ffmpeg_path: Path, root: Path = ROOT):
        self.root, self.ffmpeg_path = Path(root), Path(ffmpeg_path)
        self.config = read_config(self.root)
        self.voice_root = config_path(self.config, "voice_path", self.root)
        self.audio = AudioProcessor(ffmpeg_path, self.config["audio"])
        self.legacy = EdgeTTSProvider(ffmpeg_path)
        self.lock = threading.RLock()

    def _legacy_voice(self, voice_id):
        return next((item.to_dict() for item in (*QWEN_VOICES, *AVAILABLE_VOICES) if item.id == voice_id), None)

    def health(self):
        return tts_process.health(self.root)

    def info(self):
        result = self.health()
        legacy = self.legacy.info()
        return {**result, "name": "SmartCut 多引擎音色库",
                "available": bool(result.get("loaded") or legacy["available"]),
                "requires_network": legacy["requires_network"], "recommended_voice": legacy["recommended_voice"],
                "cosyvoice_available": bool(result.get("loaded")), "legacy": legacy,
                "message": f"克隆音色：{result.get('message', '未启动')}；原有音色：{legacy['message']}"}

    def load(self):
        result = tts_process.start(self.root)
        if result.get("status") in {"unloaded", "load_failed", "not_installed"}:
            try:
                return self._request("/load", {})
            except TTSProviderError:
                return result
        return result

    def unload(self):
        return self._request("/unload", {})

    def _request(self, route, body, binary=False):
        cfg = read_config(self.root)
        request = urllib.request.Request(f"http://127.0.0.1:{cfg['port']}{route}",
            data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "X-TTS-Token": cfg.get("token", "")}, method="POST")
        try:
            with urllib.request.urlopen(request, timeout=600) as response:
                data = response.read()
                return data if binary else json.loads(data)
        except urllib.error.HTTPError as exc:
            try:
                detail = json.loads(exc.read()).get("detail", "本地配音服务返回错误。")
            except Exception:
                detail = "本地配音服务返回错误。"
            if not isinstance(detail, str) or "Traceback" in detail:
                detail = "配音参数无效或服务发生错误，请查看本地日志。"
            raise TTSProviderError(detail) from None
        except (OSError, TimeoutError, urllib.error.URLError):
            raise TTSProviderError("本地配音服务不可用或超时，已生成片段仍保留。请启动服务后重试。") from None

    def _folder(self, voice_id):
        if not re.fullmatch(r"[a-f0-9]{32}", str(voice_id)):
            raise ValueError("请先选择一个已保存的克隆音色。")
        return self.voice_root / voice_id

    def profile(self, user_id: int, voice_id: str, include_deleted=False):
        legacy = self._legacy_voice(voice_id)
        if legacy:
            return {"voice_id": legacy["id"], "voice_name": legacy["name"], "user_id": user_id,
                    "tags": ["女声" if legacy["gender"] in ("女", "女声") else "男声", "内置音色"],
                    "engine": legacy["engine"], "model": "Qwen3-TTS-0.6B" if legacy["engine"] == "qwen" else "Edge TTS",
                    "built_in": True, "authorized": True, "deleted": False}
        try:
            data = json.loads((self._folder(voice_id) / "voice.json").read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            raise ValueError("音色不存在，请选择音色或创建克隆音色。") from None
        if int(data["user_id"]) != int(user_id) or (data.get("deleted") and not include_deleted):
            raise ValueError("音色不存在。")
        return data

    def list_voices(self, user_id: int):
        result = []
        for path in self.voice_root.glob("*/voice.json"):
            try:
                item = json.loads(path.read_text(encoding="utf-8"))
                if item["user_id"] == user_id and not item.get("deleted"):
                    item.update(id=item["voice_id"], name=item["voice_name"], gender=next((x for x in item["tags"] if x in ("女声", "男声")), "自定义"),
                                scene=" / ".join(item["tags"]), language="中文", engine="cosyvoice",
                                voice_type="cloned", editable=True, source_group="我的克隆音色")
                    result.append(item)
            except (OSError, ValueError, KeyError):
                continue
        cloned = sorted(result, key=lambda x: x["created_at"], reverse=True)
        built_in = []
        availability = self.legacy.info()
        for voice in (*QWEN_VOICES, *AVAILABLE_VOICES):
            item = voice.to_dict()
            gender = "女声" if item["gender"] in ("女", "女声") else "男声"
            built_in.append({**item, "tags": [gender, "内置音色", "本地真人感" if item["engine"] == "qwen" else "兼容备用"],
                             "voice_type": "built_in", "editable": False, "source_group": "原有内置音色",
                             "available": availability["qwen_available"] if item["engine"] == "qwen" else availability["edge_available"]})
        return built_in + cloned

    def voices(self):
        return []  # compatibility only; callers must use user-scoped list_voices.

    def _save_profile(self, profile):
        folder = self._folder(profile["voice_id"])
        temporary = folder / "voice.json.tmp"
        temporary.write_text(json.dumps(profile, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(temporary, folder / "voice.json")

    def _cloned_profile(self, user_id, voice_id):
        profile = self.profile(user_id, voice_id)
        if profile.get("built_in"):
            raise ValueError("原有内置音色由系统提供，不能重命名、复制或删除。")
        return profile

    def clone_voice(self, user_id, name, reference, extension, text, tags, authorized):
        if not authorized:
            raise ValueError("请确认拥有该声音的使用或克隆授权。")
        if not name.strip() or not text.strip():
            raise ValueError("请填写音色名称和参考音频原文。")
        if extension not in (".wav", ".mp3", ".m4a") or not 1 <= len(reference) <= 30*1024*1024:
            raise ValueError("请选择 30MB 以内的 WAV、MP3 或 M4A 参考音频。")
        voice_id = uuid.uuid4().hex
        folder = self._folder(voice_id)
        folder.mkdir(parents=True)
        original = folder / ("original" + extension)
        original.write_bytes(reference)
        try:
            self.audio.convert(original, folder / "reference.wav", 24000)
            inspection = self.audio.inspect_reference(folder / "reference.wav")
            profile = {"voice_id": voice_id, "voice_name": name.strip()[:80], "user_id": user_id,
                "reference_audio": str(folder / "reference.wav"), "original_audio": str(original), "reference_text": text.strip(),
                "tags": [str(x)[:30] for x in tags[:12]], "authorized": True, "authorized_at": now_text(),
                "created_at": now_text(), "model": self.config["model_id"], "engine": "cosyvoice", "inspection": inspection,
                "cache_status": "pending", "deleted": False}
            self._save_profile(profile)
            self._request(f"/clone/{voice_id}", {})
            profile["cache_status"] = "ready"
            self._save_profile(profile)
            return profile
        except Exception:
            # Keep original reference for recovery, but do not expose an incomplete voice as usable.
            if (folder / "voice.json").exists():
                profile["cache_status"] = "failed"
                self._save_profile(profile)
            raise

    def update_voice(self, user_id, voice_id, name, tags):
        with self.lock:
            profile = self._cloned_profile(user_id, voice_id)
            if not name.strip():
                raise ValueError("音色名称不能为空。")
            profile.update(voice_name=name.strip()[:80], tags=[str(x)[:30] for x in tags[:12]])
            self._save_profile(profile)
            return profile

    def delete_voice(self, user_id, voice_id):
        with self.lock:
            profile = self._cloned_profile(user_id, voice_id)
            profile.update(deleted=True, deleted_at=now_text())
            self._save_profile(profile)

    def copy_voice(self, user_id, voice_id):
        with self.lock:
            source = self._cloned_profile(user_id, voice_id)
            target = dict(source, voice_id=uuid.uuid4().hex, voice_name=source["voice_name"] + " 副本", created_at=now_text())
            folder = self._folder(target["voice_id"])
            folder.mkdir(parents=True)
            for path in self._folder(voice_id).iterdir():
                if path.name in {"reference.wav", "speaker.pt"} or path.stem == "original":
                    shutil.copy2(path, folder / path.name)
            target.update(reference_audio=str(folder / "reference.wav"), original_audio=str(folder / Path(source["original_audio"]).name))
            self._save_profile(target)
            return target

    def synthesize_raw(self, text, voice_id, speed, output, *, seed=42, instruct=""):
        if self._legacy_voice(voice_id):
            return self.legacy.synthesize(text, voice_id, speed, Path(output))
        data = self._request("/synthesize", {"text": text, "voice_id": voice_id, "speed": speed, "seed": seed, "instruct": instruct}, binary=True)
        output = Path(output)
        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = output.with_suffix(".pending.wav")
        temporary.write_bytes(data)
        os.replace(temporary, output)
        return output

    def synthesize(self, text, voice_id, speed, output_wav):
        raw = Path(output_wav).with_name(Path(output_wav).stem + ".raw.wav")
        self.synthesize_raw(text, voice_id, speed, raw)
        self.audio.process(raw, output_wav, self.config["default_gap_ms"])
        return Path(output_wav)

    def preview(self, *args, **kwargs):
        return self.synthesize(*args, **kwargs)

    def provider_name(self, voice_id):
        return self.legacy.provider_name(voice_id) if self._legacy_voice(voice_id) else self.name

    def provider_engine(self, voice_id):
        legacy = self._legacy_voice(voice_id)
        return legacy["engine"] if legacy else "cosyvoice"

    def model_name(self, voice_id):
        legacy = self._legacy_voice(voice_id)
        if legacy:
            return "Qwen3-TTS-0.6B-CustomVoice" if legacy["engine"] == "qwen" else "Microsoft Edge TTS"
        return self.config["model_id"]
