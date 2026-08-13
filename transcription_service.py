# -*- coding: utf-8 -*-
"""仅使用 faster-whisper 的本地视频口播转写服务。

UI 只依赖 TranscriptionService；模型、音频诊断、VAD、关键词提示和
质量检查集中在本模块中。不会下载模型，也不存在备用识别分支。
"""
from __future__ import annotations

import json
import math
import re
import shutil
import threading
import time
import wave
import gc
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Protocol

from material_services import (
    FFmpegMaterialProcessor,
    TranscriptSegment,
    format_transcript_display,
)


DEFAULT_LANGUAGE = "zh"
DEFAULT_MODEL = "small"
DEFAULT_COMPUTE_TYPE = "int8"
DEFAULT_BEAM_SIZE = 5
ENABLE_VAD = True
ENABLE_WORD_TIMESTAMPS = True
MAX_KEYWORDS = 30

ENGINE_WHISPER = "Whisper本地识别"
MODE_SPEED = "速度优先"
MODE_BALANCED = "均衡模式"
MODE_ACCURATE = "准确率优先"
SUPPORTED_MODELS = ("base", "small", "medium")


@dataclass(slots=True)
class TranscriptionConfig:
    mode: str = MODE_BALANCED
    selected_model: str = ""
    language: str = DEFAULT_LANGUAGE
    model_paths: dict[str, str] = field(default_factory=dict)
    device: str = "cpu"
    compute_type: str = DEFAULT_COMPUTE_TYPE
    vad_enabled: bool = ENABLE_VAD
    add_punctuation: bool = True
    merge_short_segments: bool = True
    remove_fillers: bool = False
    keywords: list[str] = field(default_factory=list)

    @property
    def recommended_model(self) -> str:
        if self.mode == MODE_SPEED:
            return "base"
        if self.mode == MODE_ACCURATE:
            return "medium"
        return DEFAULT_MODEL

    @property
    def model_name(self) -> str:
        return (
            self.selected_model
            if self.selected_model in SUPPORTED_MODELS
            else self.recommended_model
        )

    @property
    def beam_size(self) -> int:
        return 1 if self.mode == MODE_SPEED else DEFAULT_BEAM_SIZE

    @property
    def model_path(self) -> str:
        return str(self.model_paths.get(self.model_name, "") or "")


@dataclass(slots=True)
class DetailedSegment:
    start: float
    end: float
    text: str
    avg_logprob: float | None = None
    no_speech_prob: float | None = None
    compression_ratio: float | None = None
    word_count: int = 0
    words: list[dict[str, Any]] = field(default_factory=list)


@dataclass(slots=True)
class AudioDiagnostics:
    duration: float = 0.0
    mean_volume_db: float | None = None
    peak_volume_db: float | None = None
    speech_duration: float = 0.0
    voice_ratio: float = 0.0
    low_voice: bool = False
    warnings: list[str] = field(default_factory=list)


@dataclass(slots=True)
class TranscriptionResult:
    engine: str
    model: str
    language: str
    device: str
    compute_type: str
    vad_enabled: bool
    prompt: str
    keywords: list[str]
    segments: list[DetailedSegment]
    raw_text: str
    display_text: str
    audio_diagnostics: AudioDiagnostics
    quality: str
    quality_messages: list[str]
    elapsed_seconds: float
    reprocessed_segments: list[int] = field(default_factory=list)

    def to_record(self) -> dict[str, Any]:
        return asdict(self)


class RuntimeProtocol(Protocol):
    def check_cancelled(self) -> None: ...
    def update(self, progress: float, message: str = "") -> None: ...
    def log(self, message: str) -> None: ...
    def run_process(self, command: list[str], log=None, show_command: bool = True) -> str: ...


def parse_keywords(text_or_items: str | list[str], limit: int = MAX_KEYWORDS) -> list[str]:
    if isinstance(text_or_items, list):
        raw_items = text_or_items
    else:
        raw_items = re.split(r"[,，、;\n\r]+", str(text_or_items or ""))
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_items:
        value = re.sub(r"\s+", " ", str(raw)).strip()
        if not value:
            continue
        value = value[:40]
        key = value.casefold()
        if key in seen:
            continue
        seen.add(key)
        result.append(value)
        if len(result) >= max(1, int(limit)):
            break
    return result


def build_initial_prompt(keywords: list[str]) -> str:
    cleaned = parse_keywords(keywords)
    base = "这是一段中文电商短视频口播。请忠实转写实际说话内容，不要改写，不要补充没有说过的信息。"
    if not cleaned:
        return base
    return (
        "这是一段中文电商短视频口播，内容可能涉及"
        + "、".join(cleaned)
        + "。请忠实转写实际说话内容，不要改写，不要补充没有说过的信息。"
    )


def detect_whisper_model_type(path: str | Path) -> str:
    """根据 CTranslate2 配置判断 base/small/medium，不依赖目录命名。"""
    folder = Path(path)
    config_file = folder / "config.json"
    if not config_file.is_file():
        return ""
    try:
        payload = json.loads(config_file.read_text(encoding="utf-8"))
    except Exception:
        return ""
    layers = payload.get("num_layers", payload.get("encoder_layers"))
    model_width = payload.get("d_model", payload.get("model_dim"))
    if layers is not None:
        try:
            layer_count = int(layers)
            if layer_count == 6:
                return "base"
            if layer_count == 12:
                return "small"
            if layer_count == 24:
                return "medium"
        except (TypeError, ValueError):
            pass
    if model_width is not None:
        try:
            width = int(model_width)
            return {512: "base", 768: "small", 1024: "medium"}.get(width, "")
        except (TypeError, ValueError):
            pass
    lowered = folder.name.casefold()
    return next((name for name in SUPPORTED_MODELS if name in lowered), "")


class FasterWhisperAdapter:
    name = "faster-whisper"
    _cached_key: tuple[str, str, str] | None = None
    _cached_model: Any = None
    _cache_lock = threading.RLock()

    def __init__(self, config: TranscriptionConfig):
        self.config = config

    def validate(self) -> None:
        path = Path(self.config.model_path)
        if not self.config.model_path:
            recommendation = {
                MODE_SPEED: "推荐使用 faster-whisper-base，也可以使用 small 模型。",
                MODE_BALANCED: "推荐使用 faster-whisper-small 模型。",
                MODE_ACCURATE: "推荐使用 faster-whisper-medium 模型。",
            }.get(self.config.mode, "")
            raise RuntimeError(
                "尚未配置Whisper本地模型，请先选择已有模型目录或下载模型。"
                + recommendation
            )
        if not path.is_dir():
            raise RuntimeError("模型目录无效或文件不完整，请重新选择。")
        missing = [name for name in ("model.bin", "config.json") if not (path / name).exists()]
        if missing:
            raise RuntimeError("模型目录无效或文件不完整，请重新选择。")
        actual_model = detect_whisper_model_type(path)
        if actual_model and actual_model != self.config.model_name:
            raise RuntimeError(
                f"模型配置不一致：当前选择 {self.config.model_name}，"
                f"但目录实际是 {actual_model} 模型。请在模型管理中重新配置。"
            )
        try:
            import faster_whisper  # noqa: F401
        except Exception as exc:
            raise RuntimeError(
                "尚未安装 faster-whisper 运行依赖，请先按照安装说明完成依赖安装。"
            ) from exc

    def _get_model(self, runtime: RuntimeProtocol):
        self.validate()
        key = (
            str(Path(self.config.model_path).resolve()),
            self.config.device,
            self.config.compute_type,
        )
        with self._cache_lock:
            if key == self._cached_key and self._cached_model is not None:
                runtime.log(f"复用已加载模型：{self.config.model_name}")
                return self._cached_model
            if self._cached_model is not None:
                runtime.log("释放上一识别模型，避免多个模型同时占用内存")
                self.__class__._cached_model = None
                self.__class__._cached_key = None
                gc.collect()
            runtime.update(0.34, f"正在加载 {self.config.model_name} 模型")
            runtime.log(f"开始加载本地模型：{self.config.model_name}")
            from faster_whisper import WhisperModel

            try:
                model = WhisperModel(
                    key[0],
                    device=self.config.device,
                    compute_type=self.config.compute_type,
                )
            except Exception as exc:
                message = str(exc).casefold()
                if "memory" in message or "allocate" in message or "bad_alloc" in message:
                    raise RuntimeError(
                        "模型加载失败，可能是可用内存不足。建议关闭其他程序或切换small模型。"
                    ) from exc
                raise RuntimeError(f"Whisper模型加载失败：{exc}") from exc
            self.__class__._cached_key = key
            self.__class__._cached_model = model
            runtime.log(f"模型加载完成：{self.config.model_name}")
            return model

    def transcribe(
        self,
        audio_path: Path,
        runtime: RuntimeProtocol,
        prompt: str,
    ) -> list[DetailedSegment]:
        model = self._get_model(runtime)
        runtime.check_cancelled()
        runtime.update(0.46, "正在使用 Whisper 识别中文口播")
        vad_parameters = {
            "min_silence_duration_ms": 500,
            "speech_pad_ms": 250,
            "threshold": 0.45,
        }
        raw_segments, _info = model.transcribe(
            str(audio_path),
            language=DEFAULT_LANGUAGE,
            task="transcribe",
            beam_size=self.config.beam_size,
            temperature=0,
            vad_filter=self.config.vad_enabled,
            vad_parameters=vad_parameters if self.config.vad_enabled else None,
            word_timestamps=ENABLE_WORD_TIMESTAMPS,
            initial_prompt=prompt,
            condition_on_previous_text=True,
        )
        result: list[DetailedSegment] = []
        for item in raw_segments:
            runtime.check_cancelled()
            text = str(item.text or "").strip()
            if not text:
                continue
            words = list(getattr(item, "words", None) or [])
            word_records = [
                {
                    "start": _safe_float(getattr(word, "start", None)),
                    "end": _safe_float(getattr(word, "end", None)),
                    "word": str(getattr(word, "word", "") or ""),
                    "probability": _safe_float(getattr(word, "probability", None)),
                }
                for word in words
            ]
            result.append(
                DetailedSegment(
                    start=float(item.start),
                    end=float(item.end),
                    text=text,
                    avg_logprob=_safe_float(getattr(item, "avg_logprob", None)),
                    no_speech_prob=_safe_float(getattr(item, "no_speech_prob", None)),
                    compression_ratio=_safe_float(getattr(item, "compression_ratio", None)),
                    word_count=len(words),
                    words=word_records,
                )
            )
        return result


def _safe_float(value) -> float | None:
    try:
        number = float(value)
        return number if math.isfinite(number) else None
    except Exception:
        return None


class TranscriptionService:
    def __init__(self, ffmpeg: str, ffprobe: str, config: TranscriptionConfig):
        self.processor = FFmpegMaterialProcessor(ffmpeg, ffprobe)
        self.ffmpeg = str(ffmpeg)
        self.config = config

    def transcribe_video(
        self,
        source: Path,
        temp_audio: Path,
        video_duration: float,
        runtime: RuntimeProtocol,
    ) -> TranscriptionResult:
        started = time.monotonic()
        prompt = build_initial_prompt(self.config.keywords)
        adapter = FasterWhisperAdapter(self.config)
        adapter.validate()
        engine_name = adapter.name
        model_name = self.config.model_name

        runtime.log("开始提取音频")
        runtime.update(0.06, "正在提取 16kHz 单声道音频")
        self.processor.extract_audio(source, temp_audio, runtime)
        runtime.log("音频提取完成")
        runtime.update(0.22, "正在检查音量和有效语音")
        diagnostics = self.analyze_audio(temp_audio, runtime)
        runtime.check_cancelled()

        runtime.log(
            f"开始识别：引擎={engine_name}，模型={model_name}，中文，"
            f"VAD={'开启' if self.config.vad_enabled else '关闭'}，关键词={len(self.config.keywords)}"
        )
        segments = adapter.transcribe(temp_audio, runtime, prompt)
        runtime.update(0.87, "正在检查识别质量")
        raw_text = "".join(item.text for item in segments).strip()
        display_text = self._format_display(segments)
        quality, messages = evaluate_quality(
            segments,
            diagnostics,
            video_duration=max(video_duration, diagnostics.duration),
            text=display_text,
        )
        if not display_text:
            raise RuntimeError("没有识别到可显示的口播文案。")
        elapsed = time.monotonic() - started
        result = TranscriptionResult(
            engine=engine_name,
            model=model_name,
            language=DEFAULT_LANGUAGE,
            device=self.config.device,
            compute_type=self.config.compute_type,
            vad_enabled=self.config.vad_enabled,
            prompt=prompt,
            keywords=list(self.config.keywords),
            segments=segments,
            raw_text=raw_text,
            display_text=display_text,
            audio_diagnostics=diagnostics,
            quality=quality,
            quality_messages=messages,
            elapsed_seconds=elapsed,
        )
        self._write_diagnostic_log(runtime, source, result)
        runtime.update(0.98, "文案已显示到文本框")
        runtime.log(f"识别完成：{len(segments)} 段，质量={quality}")
        return result

    def analyze_audio(self, audio_path: Path, runtime: RuntimeProtocol) -> AudioDiagnostics:
        duration = 0.0
        try:
            with wave.open(str(audio_path), "rb") as handle:
                duration = handle.getnframes() / max(1, handle.getframerate())
        except Exception:
            pass
        null_output = "NUL" if shutil.which("cmd.exe") else "/dev/null"
        output = runtime.run_process(
            [
                self.ffmpeg,
                "-hide_banner",
                "-nostdin",
                "-i",
                str(audio_path),
                "-af",
                "volumedetect,silencedetect=noise=-38dB:d=0.35",
                "-f",
                "null",
                null_output,
            ],
            show_command=False,
        )
        mean_match = re.search(r"mean_volume:\s*(-?[\d.]+)\s*dB", output)
        peak_match = re.search(r"max_volume:\s*(-?[\d.]+)\s*dB", output)
        mean_db = float(mean_match.group(1)) if mean_match else None
        peak_db = float(peak_match.group(1)) if peak_match else None
        silence = _silence_duration(output, duration)
        speech_duration = max(0.0, duration - silence)
        ratio = speech_duration / duration if duration > 0 else 0.0
        warnings: list[str] = []
        low_voice = mean_db is not None and mean_db < -30
        if low_voice:
            warnings.append("检测到人声音量较低，当前识别结果可能不准确。")
        if duration > 1 and ratio < 0.1:
            warnings.append("检测到的有效语音很少，视频可能以静音或纯音乐为主。")
        return AudioDiagnostics(
            duration=duration,
            mean_volume_db=mean_db,
            peak_volume_db=peak_db,
            speech_duration=speech_duration,
            voice_ratio=ratio,
            low_voice=low_voice,
            warnings=warnings,
        )

    def _format_display(self, segments: list[DetailedSegment]) -> str:
        basic = [TranscriptSegment(x.start, x.end, x.text) for x in segments]
        if self.config.merge_short_segments or self.config.add_punctuation:
            text = format_transcript_display(basic)
        else:
            text = "\n".join(x.text.strip() for x in basic if x.text.strip())
        text = re.sub(r"[ \t]+", " ", text).strip()
        if self.config.remove_fillers:
            text = re.sub(r"(?<!\w)(嗯+|啊+|呃+)(?!\w)[，,。.!！?？]?", "", text)
        return text

    @staticmethod
    def _write_diagnostic_log(runtime: RuntimeProtocol, source: Path, result: TranscriptionResult):
        owner = getattr(runtime, "owner", None)
        write_detail = getattr(owner, "_write_detail", None)
        if not write_detail:
            return
        payload = {
            "video": source.name,
            "engine": result.engine,
            "model": result.model,
            "language": result.language,
            "device": result.device,
            "compute_type": result.compute_type,
            "vad_enabled": result.vad_enabled,
            "keyword_count": len(result.keywords),
            "segment_count": len(result.segments),
            "audio": asdict(result.audio_diagnostics),
            "elapsed_seconds": round(result.elapsed_seconds, 3),
            "quality": result.quality,
            "quality_messages": result.quality_messages,
            "reprocessed_segments": result.reprocessed_segments,
        }
        write_detail(runtime.task_id, json.dumps(payload, ensure_ascii=False, indent=2))


def _silence_duration(output: str, duration: float) -> float:
    starts = [float(value) for value in re.findall(r"silence_start:\s*([\d.]+)", output)]
    ends = [
        (float(end), float(length))
        for end, length in re.findall(r"silence_end:\s*([\d.]+)\s*\|\s*silence_duration:\s*([\d.]+)", output)
    ]
    total = sum(length for _end, length in ends)
    if len(starts) > len(ends) and starts:
        total += max(0.0, duration - starts[-1])
    return min(max(0.0, total), max(0.0, duration))


def evaluate_quality(
    segments: list[DetailedSegment],
    diagnostics: AudioDiagnostics,
    video_duration: float,
    text: str,
) -> tuple[str, list[str]]:
    messages = list(diagnostics.warnings)
    if not text.strip():
        return "失败", [*messages, "识别结果为空。"]
    speech_duration = diagnostics.speech_duration or video_duration
    if speech_duration >= 5 and len(text.strip()) < max(8, speech_duration * 0.8):
        messages.append("语音时长较长，但识别文字明显过短。")
    normalized = [re.sub(r"\s+", "", item.text) for item in segments if item.text.strip()]
    if normalized:
        duplicate_count = len(normalized) - len(set(normalized))
        if duplicate_count / len(normalized) > 0.35:
            messages.append("识别结果包含较多重复片段。")
        single_count = sum(1 for value in normalized if len(value) <= 1)
        if single_count / len(normalized) > 0.5:
            messages.append("识别结果包含大量单字片段。")
    low_confidence = [
        item for item in segments
        if (item.avg_logprob is not None and item.avg_logprob < -1.0)
        or (item.no_speech_prob is not None and item.no_speech_prob > 0.6)
        or (item.compression_ratio is not None and item.compression_ratio > 2.4)
    ]
    if segments and len(low_confidence) / len(segments) > 0.3:
        messages.append("较多片段置信度偏低。")
    previous_end = -1.0
    for item in segments:
        if item.start < previous_end - 0.05:
            messages.append("识别分段时间码存在倒序。")
            break
        if item.end > video_duration + 1.0:
            messages.append("识别分段超过视频总时长。")
            break
        previous_end = max(previous_end, item.end)
    meaningful = len(re.findall(r"[\u4e00-\u9fffA-Za-z0-9]", text))
    if meaningful / max(1, len(text)) < 0.45:
        messages.append("识别结果包含较多无意义字符。")
    return ("可能较低" if messages else "正常"), messages
