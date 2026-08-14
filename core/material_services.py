# -*- coding: utf-8 -*-
"""素材处理工作台的领域服务。

本模块不依赖界面，负责媒体探测、分享文本解析、转写导出、FFmpeg
处理和向混剪章节导入素材，便于单独测试和后续替换下载/ASR适配器。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable, Iterable, Protocol
from urllib.parse import urlparse


VIDEO_EXTENSIONS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".ts"}
URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。！？、]+", re.IGNORECASE)


def _creation_flags() -> int:
    return getattr(subprocess, "CREATE_NO_WINDOW", 0)


def safe_name(value: str, fallback: str = "素材") -> str:
    text = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(value or "")).strip(" .")
    return (text[:100] or fallback)


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    for index in range(1, 10000):
        candidate = path.with_name(f"{path.stem}_{index}{path.suffix}")
        if not candidate.exists():
            return candidate
    raise RuntimeError(f"无法为文件生成不重复名称：{path}")


def normalize_media_path(path: Path) -> str:
    """Windows 路径去重键：统一绝对路径、斜杠与大小写。"""
    return os.path.normcase(os.path.normpath(str(Path(path).resolve())))


@dataclass(slots=True)
class MediaMetadata:
    path: str
    name: str
    duration: float
    width: int
    height: int
    fps: float
    size: int
    codec: str
    has_audio: bool
    audio_codec: str = ""
    modified_time: float = 0.0
    display_width: float = 0.0
    display_height: float = 0.0
    rotation: int = 0
    sample_aspect_ratio: str = ""
    display_aspect_ratio: str = ""

    @property
    def resolution(self) -> str:
        return f"{self.width}×{self.height}" if self.width and self.height else "未知"

    @property
    def preview_size(self) -> tuple[float, float]:
        return (
            self.display_width or float(self.width),
            self.display_height or float(self.height),
        )


def parse_media_ratio(value: str) -> float:
    text = str(value or "").strip()
    if not text or text in {"0:1", "N/A"}:
        return 0.0
    try:
        if ":" in text:
            numerator, denominator = text.split(":", 1)
        elif "/" in text:
            numerator, denominator = text.split("/", 1)
        else:
            return float(text)
        denominator_value = float(denominator)
        return float(numerator) / denominator_value if denominator_value else 0.0
    except Exception:
        return 0.0


def calculate_display_dimensions(
    width: int,
    height: int,
    sample_aspect_ratio: str = "",
    display_aspect_ratio: str = "",
    rotation: int = 0,
) -> tuple[float, float]:
    """计算视频真实显示尺寸，兼顾非方形像素、DAR 和旋转元数据。"""
    width_value = max(1.0, float(width or 1))
    height_value = max(1.0, float(height or 1))
    dar = parse_media_ratio(display_aspect_ratio)
    sar = parse_media_ratio(sample_aspect_ratio)
    if dar > 0:
        display_width = height_value * dar
        display_height = height_value
    elif sar > 0:
        display_width = width_value * sar
        display_height = height_value
    else:
        display_width, display_height = width_value, height_value
    if abs(int(rotation or 0)) % 180 == 90:
        display_width, display_height = display_height, display_width
    return display_width, display_height


def calculate_contain_rect(
    container_width: int,
    container_height: int,
    source_width: float,
    source_height: float,
) -> tuple[int, int, int, int]:
    """将任意显示比例完整、等比、居中放入容器。"""
    container_width = max(1, int(container_width))
    container_height = max(1, int(container_height))
    source_width = max(1.0, float(source_width))
    source_height = max(1.0, float(source_height))
    scale = min(container_width / source_width, container_height / source_height)
    display_width = max(1, min(container_width, round(source_width * scale)))
    display_height = max(1, min(container_height, round(source_height * scale)))
    x = (container_width - display_width) // 2
    y = (container_height - display_height) // 2
    return x, y, display_width, display_height


@dataclass(slots=True)
class TranscriptSegment:
    start: float
    end: float
    text: str


@dataclass(slots=True)
class SubtitleRegion:
    """基于原视频像素的字幕区域。"""

    x: int
    y: int
    width: int
    height: int

    def clamped(self, video_width: int, video_height: int) -> "SubtitleRegion":
        x = max(0, min(int(self.x), max(0, video_width - 1)))
        y = max(0, min(int(self.y), max(0, video_height - 1)))
        width = max(1, min(int(self.width), max(1, video_width - x)))
        height = max(1, min(int(self.height), max(1, video_height - y)))
        return SubtitleRegion(x, y, width, height)


class TaskRuntime(Protocol):
    def run_process(
        self,
        command: list[str],
        log: Callable[[str], None] | None = None,
        show_command: bool = True,
    ) -> str: ...

    def check_cancelled(self) -> None: ...


class DownloadAdapter(Protocol):
    name: str

    def supports(self, url: str) -> bool: ...

    def download(self, url: str, output_dir: Path, runtime: TaskRuntime) -> Path: ...


class LocalBindingDownloadAdapter:
    """阶段一的稳定兜底：链接任务允许绑定用户已合法取得的本地文件。"""

    name = "本地文件绑定"

    def supports(self, url: str) -> bool:
        return bool(url)

    def download(self, url: str, output_dir: Path, runtime: TaskRuntime) -> Path:
        raise RuntimeError("当前链接尚未绑定本地视频。请在链接任务中选择“绑定本地文件”。")


class FasterWhisperAdapter:
    """可替换的本地 faster-whisper 适配器，不调用云端。"""

    name = "faster-whisper（本地）"

    def __init__(self, model_path: str = "", device: str = "cpu", compute_type: str = "int8"):
        self.model_path = str(model_path or "").strip()
        self.device = device
        self.compute_type = compute_type

    def available(self) -> tuple[bool, str]:
        if not self.model_path:
            return False, "未配置本地语音模型目录，请到“全局设置”中选择模型。"
        if not Path(self.model_path).exists():
            return False, f"本地语音模型目录不存在：{self.model_path}"
        try:
            import faster_whisper  # noqa: F401
        except Exception:
            return False, "当前运行环境未安装 faster-whisper，无法进行本地识别。"
        return True, ""

    def transcribe(
        self,
        audio_path: Path,
        language: str = "zh",
        runtime: TaskRuntime | None = None,
    ) -> list[TranscriptSegment]:
        ready, reason = self.available()
        if not ready:
            raise RuntimeError(reason)
        if runtime:
            runtime.check_cancelled()
        from faster_whisper import WhisperModel

        model = WhisperModel(self.model_path, device=self.device, compute_type=self.compute_type)
        raw_segments, _info = model.transcribe(
            str(audio_path),
            language=language or "zh",
            vad_filter=True,
            beam_size=5,
        )
        result: list[TranscriptSegment] = []
        for item in raw_segments:
            if runtime:
                runtime.check_cancelled()
            text = str(item.text or "").strip()
            if text:
                result.append(TranscriptSegment(float(item.start), float(item.end), text))
        return result


def format_transcript_display(segments: list[TranscriptSegment]) -> str:
    """保留原话术，仅整理空白、基础标点和过短断句。"""
    phrases = [re.sub(r"\s+", " ", item.text).strip() for item in segments if item.text.strip()]
    if not phrases:
        return ""
    paragraphs: list[str] = []
    current = ""
    sentence_end = "。！？!?"
    soft_end = "，,；;：:"
    for phrase in phrases:
        if current:
            if current[-1] not in sentence_end + soft_end and phrase[0] not in sentence_end + soft_end:
                current += "，"
        current += phrase
        if current[-1] in sentence_end or len(current) >= 90:
            if current[-1] not in sentence_end:
                current = current.rstrip(soft_end) + "。"
            paragraphs.append(current)
            current = ""
    if current:
        paragraphs.append(current.rstrip(soft_end) + ("" if current[-1] in sentence_end else "。"))
    return "\n".join(paragraphs)


def extract_share_urls(text: str) -> list[str]:
    """从抖音分享文案等混合文本中提取并去重 HTTP(S) 链接。"""
    seen: set[str] = set()
    result: list[str] = []
    for raw in URL_PATTERN.findall(str(text or "")):
        url = raw.rstrip(").]}")
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            continue
        key = url.lower()
        if key not in seen:
            seen.add(key)
            result.append(url)
    return result


def probe_media(ffprobe: str, media: Path, runtime: TaskRuntime | None = None) -> MediaMetadata:
    media = Path(media)
    if not media.is_file():
        raise FileNotFoundError(f"文件不存在：{media}")
    if media.suffix.lower() not in VIDEO_EXTENSIONS:
        raise ValueError(f"不支持的视频格式：{media.suffix or '无扩展名'}")
    if not ffprobe or not Path(ffprobe).exists():
        raise RuntimeError("未找到 ffprobe，请在全局设置中配置 FFmpeg。")
    command = [
        str(ffprobe), "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(media),
    ]
    if runtime:
        output = runtime.run_process(command)
    else:
        process = subprocess.run(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=_creation_flags(),
        )
        if process.returncode:
            message = process.stderr.decode("utf-8", errors="replace").strip()
            raise RuntimeError(f"无法读取视频信息：{message[-1200:]}")
        output = process.stdout.decode("utf-8", errors="replace")
    payload = json.loads(output or "{}")
    video = next((x for x in payload.get("streams", []) if x.get("codec_type") == "video"), None)
    if not video:
        raise ValueError("文件中没有可用的视频流。")
    rate = str(video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/1")
    try:
        numerator, denominator = rate.split("/", 1)
        fps = float(numerator) / float(denominator) if float(denominator) else 0.0
    except Exception:
        fps = 0.0
    format_info = payload.get("format", {})
    audio = next((x for x in payload.get("streams", []) if x.get("codec_type") == "audio"), None)
    rotation = 0
    try:
        rotation = int(round(float((video.get("tags") or {}).get("rotate") or 0)))
    except Exception:
        rotation = 0
    for side_data in video.get("side_data_list") or []:
        if side_data.get("rotation") is not None:
            try:
                rotation = int(round(float(side_data.get("rotation"))))
            except Exception:
                pass
            break
    sar = str(video.get("sample_aspect_ratio") or "")
    dar = str(video.get("display_aspect_ratio") or "")
    display_width, display_height = calculate_display_dimensions(
        int(video.get("width") or 0),
        int(video.get("height") or 0),
        sar,
        dar,
        rotation,
    )
    return MediaMetadata(
        path=str(media.resolve()),
        name=media.name,
        duration=float(format_info.get("duration") or video.get("duration") or 0),
        width=int(video.get("width") or 0),
        height=int(video.get("height") or 0),
        fps=round(fps, 3),
        size=int(format_info.get("size") or media.stat().st_size),
        codec=str(video.get("codec_name") or "未知"),
        has_audio=bool(audio),
        audio_codec=str((audio or {}).get("codec_name") or ""),
        modified_time=media.stat().st_mtime,
        display_width=display_width,
        display_height=display_height,
        rotation=rotation,
        sample_aspect_ratio=sar,
        display_aspect_ratio=dar,
    )


def collect_video_files(paths: Iterable[Path]) -> tuple[list[Path], list[str]]:
    """递归收集视频，按规范化绝对路径去重，错误彼此隔离。"""
    found: list[Path] = []
    errors: list[str] = []
    seen: set[str] = set()
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            candidates = (
                item
                for item in path.rglob("*")
                if not any(
                    part.lower() in {
                        "node_modules", ".git", "输出视频", "mixed_outputs",
                        "material_outputs", "cache", ".cache", "__pycache__",
                    }
                    or part.lower().startswith("备份")
                    or "语音模型" in part
                    for part in item.relative_to(path).parts[:-1]
                )
            )
        else:
            candidates = [path]
        for item in candidates:
            try:
                if not item.is_file() or item.suffix.lower() not in VIDEO_EXTENSIONS:
                    continue
                key = os.path.normcase(str(item.resolve()))
                if key in seen:
                    continue
                seen.add(key)
                found.append(item.resolve())
            except Exception as exc:
                errors.append(f"{item}：{exc}")
    return found, errors


class OutputWorkspace:
    def __init__(self, root: Path):
        self.root = Path(root)

    def item_dir(self, source: Path) -> Path:
        stamp = datetime.now().strftime("%Y-%m-%d")
        digest = hashlib.sha1(str(Path(source).resolve()).encode("utf-8")).hexdigest()[:8]
        folder = self.root / stamp / f"{safe_name(Path(source).stem)}_{digest}"
        folder.mkdir(parents=True, exist_ok=True)
        return folder

    def write_source_record(self, folder: Path, source: Path, **extra) -> Path:
        record = {
            "source": str(Path(source).resolve()),
            "created_at": datetime.now().isoformat(timespec="seconds"),
            **extra,
        }
        path = Path(folder) / "source.json"
        path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
        return path


def format_srt_time(seconds: float) -> str:
    milliseconds = max(0, round(float(seconds) * 1000))
    hours, remain = divmod(milliseconds, 3_600_000)
    minutes, remain = divmod(remain, 60_000)
    secs, millis = divmod(remain, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def export_transcript(
    segments: list[TranscriptSegment],
    output_dir: Path,
    stem: str,
) -> dict[str, Path]:
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = safe_name(stem, "文案")
    txt_path = unique_path(output_dir / f"{stem}.txt")
    srt_path = unique_path(output_dir / f"{stem}.srt")
    json_path = unique_path(output_dir / f"{stem}.json")
    txt_path.write_text("\n".join(x.text.strip() for x in segments if x.text.strip()), encoding="utf-8")
    srt_blocks = [
        f"{index}\n{format_srt_time(item.start)} --> {format_srt_time(max(item.end, item.start + 0.05))}\n{item.text.strip()}"
        for index, item in enumerate(segments, start=1)
        if item.text.strip()
    ]
    srt_path.write_text("\n\n".join(srt_blocks) + ("\n" if srt_blocks else ""), encoding="utf-8")
    json_path.write_text(
        json.dumps([asdict(x) for x in segments], ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return {"txt": txt_path, "srt": srt_path, "json": json_path}


class FFmpegMaterialProcessor:
    def __init__(self, ffmpeg: str, ffprobe: str):
        self.ffmpeg = str(ffmpeg or "")
        self.ffprobe = str(ffprobe or "")

    def _require(self) -> None:
        if not self.ffmpeg or not Path(self.ffmpeg).exists():
            raise RuntimeError("未找到 FFmpeg，请在全局设置中配置。")

    def extract_audio(self, source: Path, output: Path, runtime: TaskRuntime) -> Path:
        self._require()
        output.parent.mkdir(parents=True, exist_ok=True)
        command = [
            self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-i", str(source),
            "-vn", "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le", str(output),
        ]
        runtime.run_process(command, show_command=False)
        if not output.exists() or output.stat().st_size <= 44:
            raise RuntimeError("音频提取失败，未生成有效 WAV 文件。")
        return output

    def snapshot(self, source: Path, seconds: float, output: Path, runtime: TaskRuntime) -> Path:
        self._require()
        output.parent.mkdir(parents=True, exist_ok=True)
        runtime.run_process([
            self.ffmpeg, "-hide_banner", "-nostdin", "-y", "-ss", f"{max(0, seconds):.3f}",
            "-i", str(source), "-frames:v", "1", "-q:v", "2", str(output),
        ])
        return output

    @staticmethod
    def build_filter(
        metadata: MediaMetadata,
        region: SubtitleRegion | None,
        mode: str,
        target_width: int,
        target_height: int,
        overlay_path: str = "",
    ) -> tuple[str, list[str]]:
        base = f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,crop={target_width}:{target_height}"
        extra_inputs: list[str] = []
        if not region:
            return base, extra_inputs
        region = region.clamped(metadata.width, metadata.height)
        sx = target_width / max(1, metadata.width)
        sy = target_height / max(1, metadata.height)
        x, y = round(region.x * sx), round(region.y * sy)
        w, h = max(2, round(region.width * sx)), max(2, round(region.height * sy))
        x = max(0, min(x, target_width - 2))
        y = max(0, min(y, target_height - 2))
        w = max(2, min(w, target_width - x))
        h = max(2, min(h, target_height - y))
        if mode == "裁切并缩放":
            crop_h = max(2, region.y)
            return (
                f"crop={metadata.width}:{crop_h}:0:0,"
                f"scale={target_width}:{target_height}:force_original_aspect_ratio=increase,"
                f"crop={target_width}:{target_height}",
                extra_inputs,
            )
        if mode == "纯色遮盖":
            return f"{base},drawbox=x={x}:y={y}:w={w}:h={h}:color=black@1:t=fill", extra_inputs
        if mode == "叠加素材" and overlay_path:
            extra_inputs = ["-i", overlay_path]
            return (
                f"[0:v]{base}[base];[1:v]scale={w}:{h}[cover];"
                f"[base][cover]overlay={x}:{y}:shortest=1[v]",
                extra_inputs,
            )
        return (
            f"[0:v]{base},split=2[main][tmp];"
            f"[tmp]crop={w}:{h}:{x}:{y},boxblur=20:2[blur];"
            f"[main][blur]overlay={x}:{y}[v]",
            extra_inputs,
        )

    def process(
        self,
        source: Path,
        output: Path,
        metadata: MediaMetadata,
        runtime: TaskRuntime,
        *,
        region: SubtitleRegion | None,
        mode: str = "区域模糊",
        target_width: int = 1080,
        target_height: int = 1920,
        start: float = 0,
        duration: float | None = None,
        overlay_path: str = "",
        crf: int = 18,
    ) -> Path:
        self._require()
        output = unique_path(Path(output))
        output.parent.mkdir(parents=True, exist_ok=True)
        filter_graph, extra_inputs = self.build_filter(
            metadata, region, mode, target_width, target_height, overlay_path
        )
        command = [self.ffmpeg, "-hide_banner", "-nostdin", "-y"]
        if start > 0:
            command += ["-ss", f"{start:.3f}"]
        command += ["-i", str(source), *extra_inputs]
        if duration is not None and duration > 0:
            command += ["-t", f"{duration:.3f}"]
        complex_graph = "[v]" in filter_graph
        command += ["-filter_complex" if complex_graph else "-vf", filter_graph]
        if complex_graph:
            command += ["-map", "[v]", "-map", "0:a?"]
        command += [
            "-c:v", "libx264", "-preset", "veryfast", "-crf", str(max(0, int(crf))),
            "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k",
            "-movflags", "+faststart", "-shortest", str(output),
        ]
        runtime.run_process(command)
        if not output.exists() or output.stat().st_size <= 0:
            raise RuntimeError("处理失败，未生成有效视频。")
        return output


def import_to_chapter(
    source: Path,
    chapter_dir: Path,
    *,
    move: bool = False,
    source_record: dict | None = None,
) -> tuple[Path, Path]:
    source = Path(source)
    chapter_dir = Path(chapter_dir)
    if not source.is_file():
        raise FileNotFoundError(f"待导入视频不存在：{source}")
    chapter_dir.mkdir(parents=True, exist_ok=True)
    target = unique_path(chapter_dir / source.name)
    if move:
        shutil.move(str(source), str(target))
    else:
        shutil.copy2(source, target)
    record_path = target.with_suffix(target.suffix + ".source.json")
    record_path.write_text(
        json.dumps(
            {
                "source": str(source.resolve()),
                "imported_to": str(target.resolve()),
                "mode": "move" if move else "copy",
                "created_at": datetime.now().isoformat(timespec="seconds"),
                **(source_record or {}),
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )
    return target, record_path
