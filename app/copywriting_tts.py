from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import re
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any


class TTSProviderError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class Voice:
    id: str
    name: str
    gender: str
    scene: str
    language: str = "zh-CN"
    tier: str = "标准音色"
    engine: str = "edge"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


QWEN_VOICES = (
    Voice("qwen:Vivian", "Vivian 电商女声", "女", "真人感电商 · 明亮年轻 · 好物推荐", "普通话", "真人感推荐", "qwen"),
    Voice("qwen:Serena", "Serena 温柔女声", "女", "真人感电商 · 温暖柔和 · 生活分享", "普通话", "真人感推荐", "qwen"),
    Voice("qwen:Uncle_Fu", "傅叔沉稳男声", "男", "真人感电商 · 成熟醇厚 · 品牌讲解", "普通话", "真人感推荐", "qwen"),
    Voice("qwen:Dylan", "Dylan 北京男声", "男", "真人感电商 · 年轻利落 · 数码口播", "北京普通话", "真人感推荐", "qwen"),
    Voice("qwen:Eric", "Eric 成都男声", "男", "真人感电商 · 活泼有亲和力 · 达人种草", "成都普通话", "真人感推荐", "qwen"),
)


# Edge 当前稳定可用的普通话、粤语、台湾腔及多语言自然音色。
# 多语言音色可以直接朗读中文，用来提供更多年龄感、节奏和声线选择。
AVAILABLE_VOICES = (
    Voice("zh-CN-XiaoxiaoNeural", "晓晓", "女", "普通话 · 亲切自然"),
    Voice("zh-CN-XiaoyiNeural", "晓伊", "女", "普通话 · 年轻活力"),
    Voice("zh-CN-liaoning-XiaobeiNeural", "晓北", "女", "东北普通话 · 爽朗生活化", "zh-CN-辽宁"),
    Voice("zh-CN-shaanxi-XiaoniNeural", "晓妮", "女", "陕西普通话 · 亲切质朴", "zh-CN-陕西"),
    Voice("zh-CN-YunjianNeural", "云健", "男", "普通话 · 有力清晰"),
    Voice("zh-CN-YunxiNeural", "云希", "男", "普通话 · 年轻自然"),
    Voice("zh-CN-YunxiaNeural", "云夏", "男", "普通话 · 少年清新"),
    Voice("zh-CN-YunyangNeural", "云扬", "男", "普通话 · 专业沉稳"),
    Voice("zh-HK-HiuGaaiNeural", "晓佳", "女", "粤语 · 明亮自然", "zh-HK"),
    Voice("zh-HK-HiuMaanNeural", "晓曼", "女", "粤语 · 温柔自然", "zh-HK"),
    Voice("zh-HK-WanLungNeural", "云龙", "男", "粤语 · 稳重自然", "zh-HK"),
    Voice("zh-TW-HsiaoChenNeural", "晓臻", "女", "台湾腔 · 温和清晰", "zh-TW"),
    Voice("zh-TW-HsiaoYuNeural", "晓雨", "女", "台湾腔 · 轻快自然", "zh-TW"),
    Voice("zh-TW-YunJheNeural", "云哲", "男", "台湾腔 · 自然沉稳", "zh-TW"),
    Voice("en-US-AvaMultilingualNeural", "Ava 多语言", "女", "多语言 · 温暖清晰", "多语言"),
    Voice("en-US-EmmaMultilingualNeural", "Emma 多语言", "女", "多语言 · 轻松自然", "多语言"),
    Voice("fr-FR-VivienneMultilingualNeural", "Vivienne 多语言", "女", "多语言 · 成熟优雅", "多语言"),
    Voice("de-DE-SeraphinaMultilingualNeural", "Seraphina 多语言", "女", "多语言 · 柔和知性", "多语言"),
    Voice("pt-BR-ThalitaMultilingualNeural", "Thalita 多语言", "女", "多语言 · 明快热情", "多语言"),
    Voice("en-US-AndrewMultilingualNeural", "Andrew 多语言", "男", "多语言 · 稳重清晰", "多语言"),
    Voice("en-US-BrianMultilingualNeural", "Brian 多语言", "男", "多语言 · 成熟自然", "多语言"),
    Voice("en-AU-WilliamMultilingualNeural", "William 多语言", "男", "多语言 · 从容叙事", "多语言"),
    Voice("fr-FR-RemyMultilingualNeural", "Remy 多语言", "男", "多语言 · 温和磁性", "多语言"),
    Voice("de-DE-FlorianMultilingualNeural", "Florian 多语言", "男", "多语言 · 专业沉稳", "多语言"),
    Voice("it-IT-GiuseppeMultilingualNeural", "Giuseppe 多语言", "男", "多语言 · 活力表达", "多语言"),
    Voice("ko-KR-HyunsuMultilingualNeural", "Hyunsu 多语言", "男", "多语言 · 年轻清爽", "多语言"),
)


class EdgeTTSProvider:
    name = "SmartCut TTS"

    def __init__(self, ffmpeg_path: Path):
        self.ffmpeg_path = Path(ffmpeg_path)
        self.base_dir = self.ffmpeg_path.resolve().parent
        self.qwen_python = self.base_dir / ".venv_qwen_tts" / "Scripts" / "python.exe"
        self.qwen_script = self.base_dir / "scripts" / "qwen_tts_batch.py"
        self.qwen_cache = self.base_dir / "runtime_voice" / "hf_cache"
        self.qwen_snapshots = (
            self.qwen_cache / "hub" /
            "models--Qwen--Qwen3-TTS-12Hz-0.6B-CustomVoice" / "snapshots"
        )

    def _edge_available(self) -> bool:
        return importlib.util.find_spec("edge_tts") is not None and self.ffmpeg_path.is_file()

    def _qwen_available(self) -> bool:
        return (
            self.qwen_python.is_file()
            and self.qwen_script.is_file()
            and self.ffmpeg_path.is_file()
            and self._qwen_model_path() is not None
        )

    def _qwen_model_path(self) -> Path | None:
        if not self.qwen_snapshots.is_dir():
            return None
        return next(
            (path for path in sorted(self.qwen_snapshots.iterdir(), reverse=True) if (path / "config.json").is_file()),
            None,
        )

    def info(self) -> dict[str, Any]:
        qwen_available = self._qwen_available()
        edge_available = self._edge_available()
        return {
            "name": self.name,
            "available": qwen_available or edge_available,
            "message": (
                "5 个本地 Qwen3 真人感电商音色可用，另有 26 个兼容备用音色"
                if qwen_available
                else "真人感模型未安装，当前仅可使用兼容备用音色"
            ),
            "requires_network": edge_available,
            "recommended_voice": "qwen:Vivian" if qwen_available else "zh-CN-XiaoxiaoNeural",
            "qwen_available": qwen_available,
            "edge_available": edge_available,
        }

    def voices(self) -> list[dict[str, Any]]:
        voices = [*QWEN_VOICES, *AVAILABLE_VOICES] if self._qwen_available() else list(AVAILABLE_VOICES)
        return [voice.to_dict() for voice in voices]

    def provider_name(self, voice_id: str) -> str:
        return "Qwen3-TTS 0.6B（本地真人感）" if str(voice_id).startswith("qwen:") else "Edge TTS（兼容备用）"

    @staticmethod
    def _rate(speed: float) -> str:
        value = max(0.5, min(2.0, float(speed)))
        return f"{round((value - 1.0) * 100):+d}%"

    @staticmethod
    def _prepare_tts_text(text: str) -> str:
        """Keep the saved script untouched, but give TTS a complete sentence ending."""
        cleaned = re.sub(r"\s+", " ", str(text or "")).strip()
        if cleaned and not re.search(r"[。！？!?；;…]$", cleaned):
            cleaned += "。"
        return cleaned

    @staticmethod
    def _natural_trim_filter(speed: float = 1.0) -> str:
        filters: list[str] = []
        value = max(0.5, min(2.0, float(speed)))
        if abs(value - 1.0) > 0.001:
            filters.append(f"atempo={value:.3f}")
        filters.extend(
            [
                "silenceremove=start_periods=1:start_duration=0.06:start_threshold=-52dB:start_silence=0.03",
                "areverse",
                # 只压缩超过 0.30 秒的过长静音，保留自然收声；不裁切、不做极短淡出。
                "silenceremove=start_periods=1:start_duration=0.30:start_threshold=-42dB:start_silence=0.08",
                "areverse",
                # 不依赖模型自带空白，稳定补足 0.32 秒，连同原尾音形成正常句间气口。
                "apad=pad_dur=0.32",
            ]
        )
        return ",".join(filters)

    def _postprocess(self, source: Path, output_wav: Path, speed: float = 1.0) -> Path:
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        completed = subprocess.run(
            [
                str(self.ffmpeg_path), "-hide_banner", "-loglevel", "error", "-y",
                "-i", str(source), "-af", self._natural_trim_filter(speed),
                "-ac", "1", "-ar", "48000", str(output_wav),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=180,
        )
        if completed.returncode != 0 or not output_wav.is_file():
            raise RuntimeError(completed.stderr.strip() or "FFmpeg 未生成 WAV 文件")
        return output_wav

    def _synthesize_edge(self, text: str, voice_id: str, speed: float, output_wav: Path) -> Path:
        if not self._edge_available():
            raise TTSProviderError("兼容备用音色当前不可用。")
        cleaned = self._prepare_tts_text(text)
        if not cleaned:
            raise TTSProviderError("配音文案为空。")
        if voice_id not in {voice.id for voice in AVAILABLE_VOICES}:
            raise TTSProviderError("所选音色不在当前免费音色列表中。")
        output_wav = Path(output_wav)
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        output_mp3 = output_wav.with_suffix(".mp3")
        try:
            import edge_tts
            asyncio.run(edge_tts.Communicate(text=cleaned, voice=voice_id, rate=self._rate(speed)).save(str(output_mp3)))
            self._postprocess(output_mp3, output_wav, 1.0)
        except Exception as exc:
            output_wav.unlink(missing_ok=True)
            raise TTSProviderError(f"免费配音生成失败：{exc}") from exc
        finally:
            output_mp3.unlink(missing_ok=True)
        return output_wav

    def _synthesize_qwen_many(self, items: list[tuple[str, str, float, Path]]) -> None:
        model_path = self._qwen_model_path()
        if not self._qwen_available() or model_path is None:
            raise TTSProviderError("Qwen3 真人感电商音色尚未安装完成。")
        temp_root = self.base_dir / "temp_test"
        temp_root.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="qwen_tts_", dir=str(temp_root)) as temp_name:
            temp_dir = Path(temp_name)
            manifest_items = []
            raw_paths: list[Path] = []
            for index, (text, voice_id, _speed, output_wav) in enumerate(items):
                cleaned = self._prepare_tts_text(text)
                if not cleaned:
                    raise TTSProviderError("配音文案为空。")
                speaker = str(voice_id).split(":", 1)[-1]
                if voice_id not in {voice.id for voice in QWEN_VOICES}:
                    raise TTSProviderError("所选真人感音色不存在。")
                raw_output = temp_dir / f"raw_{index:04d}.wav"
                raw_paths.append(raw_output)
                manifest_items.append({"text": cleaned, "speaker": speaker, "raw_output": str(raw_output)})
            manifest = temp_dir / "manifest.json"
            manifest.write_text(json.dumps({"items": manifest_items}, ensure_ascii=False), encoding="utf-8")
            env = os.environ.copy()
            # 测试服务本身使用 cache_test；真人感模型必须始终指向独立的 runtime_voice，
            # 否则网页启动时继承 TRANSFORMERS_CACHE 会命中一份不完整的旧缓存。
            env.pop("TRANSFORMERS_CACHE", None)
            env.pop("HUGGINGFACE_HUB_CACHE", None)
            env["HF_HOME"] = str(self.qwen_cache)
            env["HF_HUB_CACHE"] = str(self.qwen_cache / "hub")
            env["HF_HUB_OFFLINE"] = "1"
            env["HF_HUB_DISABLE_SYMLINKS_WARNING"] = "1"
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) | getattr(subprocess, "BELOW_NORMAL_PRIORITY_CLASS", 0)
            completed = subprocess.run(
                [
                    str(self.qwen_python), str(self.qwen_script), "--manifest", str(manifest),
                    "--model", str(model_path), "--batch-size", "4",
                ],
                cwd=str(self.base_dir),
                env=env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=flags,
                timeout=1800,
            )
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout or "Qwen3-TTS 生成失败").strip()
                raise TTSProviderError(detail[-4000:])
            for raw_path, (_text, _voice_id, speed, output_wav) in zip(raw_paths, items):
                if not raw_path.is_file():
                    raise TTSProviderError(f"Qwen3-TTS 未生成音频：{raw_path.name}")
                self._postprocess(raw_path, Path(output_wav), speed)

    def synthesize_many(self, items: list[tuple[str, str, float, Path]]) -> dict[str, str]:
        errors: dict[str, str] = {}
        qwen_items = [item for item in items if str(item[1]).startswith("qwen:")]
        edge_items = [item for item in items if not str(item[1]).startswith("qwen:")]
        if qwen_items:
            try:
                self._synthesize_qwen_many(qwen_items)
            except Exception as exc:
                for _text, _voice_id, _speed, output in qwen_items:
                    Path(output).unlink(missing_ok=True)
                    errors[str(output)] = str(exc)
        for text, voice_id, speed, output in edge_items:
            try:
                self._synthesize_edge(text, voice_id, speed, Path(output))
            except Exception as exc:
                Path(output).unlink(missing_ok=True)
                errors[str(output)] = str(exc)
        return errors

    def synthesize(self, text: str, voice_id: str, speed: float, output_wav: Path) -> Path:
        output_wav = Path(output_wav)
        errors = self.synthesize_many([(text, voice_id, speed, output_wav)])
        if errors.get(str(output_wav)):
            raise TTSProviderError(errors[str(output_wav)])
        if not output_wav.is_file():
            raise TTSProviderError("配音文件未生成。")
        return output_wav
