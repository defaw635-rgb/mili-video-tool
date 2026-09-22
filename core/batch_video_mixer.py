# -*- coding: utf-8 -*-
import json
import math
import os
import queue
import random
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path
from tkinter import filedialog, messagebox
import tkinter as tk

from batch_diversity import (
    AUTO_RELAX_ASSET_USAGE_LIMIT,
    ENABLE_BATCH_DIVERSITY,
    MAX_ASSET_USAGE_PER_BATCH,
    MAX_DIVERSITY_RETRY_COUNT,
    MAX_DURATION_WEIGHTED_OVERLAP,
    MIN_DIFFERENT_VARIABLE_CHAPTER_RATIO,
    PREFER_UNUSED_ASSETS,
    TOP_CANDIDATE_RANDOM_POOL,
    BatchDiversitySettings,
    BatchUsageTracker,
    build_strict_balanced_schedule,
    build_strict_balanced_timeline,
    OverlapMetrics,
    VersionTimeline,
    derive_version_seed,
    normalize_asset_path,
    validate_batch_asset_capacity,
)
from smart_duration import (
    MIN_PLAYBACK_SPEED,
    MIN_VALID_ASSET_SECONDS,
    SMART_DURATION_MATCHING,
    MatchResult,
    TimelineItem,
    VideoAsset,
    build_balanced_fallback_timeline,
    find_safe_duration_candidates,
    quantize_timeline_to_frames,
    select_best_duration_combination,
)
from material_tasks import BackgroundTaskQueue
from runtime_safety import (
    MIN_FREE_BYTES,
    PROBE_TIMEOUT_SECONDS,
    cleanup_stale_temp_dirs,
    ensure_free_space,
    ensure_writable_directory,
    run_process_safe,
    validate_media_file,
)

try:
    import customtkinter as ctk
except Exception:
    ctk = None

if ctk:
    from material_workbench import MaterialWorkbenchPage, TaskHistoryPage


APP_TITLE = "批量混剪工作台"
CONFIG_FILE = Path(__file__).with_name("chapter_mixer_config.json")

AUDIO_EXTS = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".wma"}
VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".m4v", ".webm", ".ts"}
IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp"}

MODE_FILL = "为配音填充画面"
MODE_FIXED = "无配音 固定素材数"
MODES = [MODE_FILL, MODE_FIXED]

DISTRIBUTION_SMART = "智能降重"
DISTRIBUTION_BALANCED = "严格均衡"
DISTRIBUTION_MODES = [DISTRIBUTION_SMART, DISTRIBUTION_BALANCED]

DEFAULT_WIDTH = 1080
DEFAULT_HEIGHT = 1920
ASPECT_RATIOS = {
    "9:16（1080×1920）": (1080, 1920),
    "3:4（1080×1440）": (1080, 1440),
}
DEFAULT_FPS = 30
DEFAULT_CRF = 6
ENCODE_PRESET = "veryfast"
AUDIO_BITRATE = "320k"
DEFAULT_IMAGE_DURATION = 3.0

UI_BG = "#F5F5F7"
UI_CARD = "#FFFFFF"
UI_SOFT = "#F7F7FA"
UI_TEXT = "#1D1D1F"
UI_MUTED = "#6E6E73"
UI_ACCENT = "#007AFF"
UI_ACCENT_DARK = "#0066D6"
UI_SELECTED = "#E8F2FF"
UI_SUCCESS = "#EAF7EF"

# 可滚动页面不会自动把较短内容撑到视口底部，因此工作区需要动态最小高度。
WORKSPACE_MIN_HEIGHT = 820
PAGE_CHROME_HEIGHT = 196

# 运行期保险：所有搜索、渲染和外部命令都有退出条件。
PLAN_VERSION_TIMEOUT_SECONDS = 45.0
PLAN_CHAPTER_TIMEOUT_SECONDS = 8.0
MAX_EFFECTIVE_DIVERSITY_RETRIES = 80
MAX_LEGACY_SEGMENTS = 400
MAX_VERSION_RENDER_ATTEMPTS = 2
MIN_OUTPUT_FILE_BYTES = 1024
SMART_SEQUENCE_MIN_SHOT_SECONDS = 0.80


def natural_key(value: str):
    return [int(part) if part.isdigit() else part.lower() for part in re.split(r"(\d+)", str(value))]


def load_config():
    try:
        if CONFIG_FILE.exists():
            return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return {}


def save_config(data):
    """原子保存配置，避免断电或强退后 JSON 只写了一半。"""
    temp = CONFIG_FILE.with_suffix(CONFIG_FILE.suffix + ".tmp")
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temp, CONFIG_FILE)


def normalize_mode(value: str):
    text = str(value or "").replace(" ", "")
    if "无配音" in text or "固定素材" in text:
        return MODE_FIXED
    return MODE_FILL


def normalize_distribution_mode(value: str):
    text = str(value or "").strip()
    if "严格" in text or text.casefold() in {"balanced", "strict", "strict_balance"}:
        return DISTRIBUTION_BALANCED
    return DISTRIBUTION_SMART


def is_strict_balance(rule):
    return normalize_distribution_mode(getattr(rule, "distribution_mode", DISTRIBUTION_SMART)) == DISTRIBUTION_BALANCED


def is_smart_dedup(rule):
    return not is_strict_balance(rule)


def format_count(value: int):
    return f"{max(0, int(value)):,}"


def find_ffmpeg(custom_path: str = ""):
    here = Path(__file__).resolve().parent
    candidates = []
    if custom_path:
        candidates.append(Path(custom_path))
    candidates.extend([here / "ffmpeg.exe", here / "bin" / "ffmpeg.exe"])
    from_path = shutil.which("ffmpeg")
    if from_path:
        candidates.append(Path(from_path))
    for item in candidates:
        if item and item.exists():
            return str(item)
    return ""


def ffprobe_from_ffmpeg(ffmpeg_path: str):
    if not ffmpeg_path:
        return ""
    sibling = Path(ffmpeg_path).with_name("ffprobe.exe")
    if sibling.exists():
        return str(sibling)
    return shutil.which("ffprobe") or ""


def decode_output(data: bytes):
    for enc in ("utf-8", "gb18030", "mbcs"):
        try:
            return data.decode(enc)
        except Exception:
            pass
    return data.decode("utf-8", errors="replace")


def run_command(cmd, log, cancel_event=None, timeout=None):
    """安全运行 ffmpeg：支持取消、超时、进程树清理和有限日志缓存。"""
    cmd = [str(x) for x in cmd]
    if Path(cmd[0]).name.lower().startswith("ffmpeg"):
        extras = ["-hide_banner", "-nostdin", "-loglevel", "warning"]
        cmd[1:1] = extras
        if "libx264" in cmd and "-threads" not in cmd:
            cmd[-1:-1] = ["-threads", "0"]
    log("执行：" + " ".join(cmd))
    env = os.environ.copy()
    env["PATH"] = str(Path(cmd[0]).resolve().parent) + os.pathsep + env.get("PATH", "")
    return_code, output = run_process_safe(
        cmd,
        env=env,
        cancel_event=cancel_event,
        timeout=timeout,
    )
    if return_code != 0:
        tail = (output.strip() or "ffmpeg 没有返回错误文本，请检查路径、文件占用或磁盘空间。")[-5000:]
        raise RuntimeError(f"命令失败，返回码 {return_code}\n{tail}")
    return output

def probe_duration(ffprobe: str, media: Path):
    if not ffprobe or not media:
        return 0.0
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
                str(media),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        return float(result.stdout.strip())
    except Exception:
        return 0.0


def has_audio_stream(ffprobe: str, media: Path):
    if not ffprobe or media.suffix.lower() in IMAGE_EXTS:
        return False
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-select_streams",
                "a",
                "-show_entries",
                "stream=index",
                "-of",
                "csv=p=0",
                str(media),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        return bool(result.stdout.strip())
    except Exception:
        return False


def parse_frame_rate(value: str) -> float:
    try:
        numerator, denominator = str(value or "0/1").split("/", 1)
        denominator_value = float(denominator)
        return float(numerator) / denominator_value if denominator_value else 0.0
    except Exception:
        try:
            return float(value)
        except Exception:
            return 0.0


def probe_media_metadata(ffprobe: str, media: Path) -> VideoAsset:
    """单次 ffprobe 同时读取时长、帧率、分辨率和音频流。"""
    is_image = media.suffix.lower() in IMAGE_EXTS
    if not ffprobe:
        return VideoAsset(
            path=media,
            duration=DEFAULT_IMAGE_DURATION if is_image else 0.0,
            is_image=is_image,
            can_randomize=is_image,
            probe_error="未找到 ffprobe",
        )
    try:
        result = subprocess.run(
            [
                ffprobe,
                "-v",
                "error",
                "-show_entries",
                "format=duration:stream=codec_type,width,height,avg_frame_rate,r_frame_rate,duration",
                "-of",
                "json",
                str(media),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=PROBE_TIMEOUT_SECONDS,
        )
        if result.returncode != 0:
            error = (result.stderr or "ffprobe 读取失败").strip()[-1000:]
            return VideoAsset(
                path=media,
                duration=DEFAULT_IMAGE_DURATION if is_image else 0.0,
                is_image=is_image,
                can_randomize=is_image,
                probe_error=error,
            )
        data = json.loads(result.stdout or "{}")
        streams = data.get("streams") or []
        video_stream = next((stream for stream in streams if stream.get("codec_type") == "video"), {})
        duration_values = [
            (data.get("format") or {}).get("duration"),
            video_stream.get("duration"),
        ]
        duration = 0.0
        for value in duration_values:
            try:
                duration = float(value)
            except Exception:
                continue
            if duration > 0:
                break
        if is_image:
            duration = DEFAULT_IMAGE_DURATION
        fps = parse_frame_rate(video_stream.get("avg_frame_rate") or video_stream.get("r_frame_rate") or "0/1")
        has_audio = any(stream.get("codec_type") == "audio" for stream in streams)
        error = "" if duration > 0 else "媒体时长为 0 或无法读取"
        return VideoAsset(
            path=media,
            duration=max(0.0, duration),
            fps=max(0.0, fps),
            width=int(video_stream.get("width") or 0),
            height=int(video_stream.get("height") or 0),
            has_audio=has_audio,
            is_fixed=False,
            can_randomize=duration > 0,
            is_image=is_image,
            probe_error=error,
        )
    except Exception as exc:
        return VideoAsset(
            path=media,
            duration=DEFAULT_IMAGE_DURATION if is_image else 0.0,
            is_image=is_image,
            can_randomize=is_image,
            probe_error=str(exc),
        )


class MediaProbeCache:
    """任务级媒体信息缓存，批量生成时同一文件只探测一次。"""

    def __init__(self, ffprobe: str, log=None):
        self.ffprobe = ffprobe
        self.log = log or (lambda _text: None)
        self._cache: dict[Path, VideoAsset] = {}
        self._lock = threading.Lock()

    def get(self, media: Path) -> VideoAsset:
        key = media.resolve()
        with self._lock:
            cached = self._cache.get(key)
        if cached is not None:
            return cached
        metadata = probe_media_metadata(self.ffprobe, media)
        with self._lock:
            self._cache[key] = metadata
        if metadata.probe_error:
            self.log(f"素材探测警告：{media.name} / {metadata.probe_error}")
        return metadata

    def duration(self, media: Path) -> float:
        return self.get(media).duration

    def has_audio(self, media: Path) -> bool:
        return self.get(media).has_audio


def concat_line(path: Path):
    safe = path.resolve().as_posix().replace("'", "'\\''")
    return f"file '{safe}'"


def write_concat_file(path: Path, clips: list[Path]):
    path.write_text("\n".join(concat_line(clip) for clip in clips), encoding="utf-8")


@dataclass
class Chapter:
    folder: Path
    audios: list[Path]
    videos: list[Path]
    assets: list[VideoAsset] = field(default_factory=list)


@dataclass
class Project:
    root: Path
    chapters: list[Chapter]
    bgms: list[Path]


@dataclass
class ChapterRule:
    mode: str = MODE_FILL
    distribution_mode: str = DISTRIBUTION_SMART
    pick_count: int = 1
    material_usage_rate: int = 100
    remove_original_audio: bool = True
    smart_duration_matching: bool = SMART_DURATION_MATCHING
    diversity_enabled: bool = ENABLE_BATCH_DIVERSITY
    max_asset_usage: int = MAX_ASSET_USAGE_PER_BATCH
    prefer_unused: bool = PREFER_UNUSED_ASSETS
    max_overlap: float = MAX_DURATION_WEIGHTED_OVERLAP
    min_difference: float = MIN_DIFFERENT_VARIABLE_CHAPTER_RATIO
    retry_count: int = MAX_DIVERSITY_RETRY_COUNT
    auto_relax_usage: bool = AUTO_RELAX_ASSET_USAGE_LIMIT


@dataclass
class ExportOptions:
    output_dir: Path
    versions: int
    width: int
    height: int
    fps: int
    crf: int
    random_seed: int | None = None


@dataclass
class ChapterRenderPlan:
    voice: Path | None = None
    voice_duration: float = 0.0
    match_result: MatchResult | None = None
    fixed_sources: tuple[Path, ...] = tuple()
    usage_items: tuple[TimelineItem, ...] = tuple()


@dataclass
class PreparedVersion:
    chapter_plans: dict[str, ChapterRenderPlan]
    timeline: VersionTimeline
    usage_timeline: VersionTimeline
    comparisons: list[OverlapMetrics]


def scan_project(root_dir: Path, media_cache: MediaProbeCache | None = None):
    chapters = []
    bgms = []
    if not root_dir.exists():
        return Project(root_dir, [], [])
    for folder in sorted([x for x in root_dir.iterdir() if x.is_dir()], key=lambda p: natural_key(p.name)):
        if folder.name.lower() == "bgm":
            bgms = sorted([x for x in folder.rglob("*") if x.suffix.lower() in AUDIO_EXTS], key=lambda p: natural_key(p.name))
            continue
        files = [x for x in folder.rglob("*") if x.is_file()]
        audios = sorted([x for x in files if x.suffix.lower() in AUDIO_EXTS], key=lambda p: natural_key(str(p.relative_to(folder))))
        videos = sorted([x for x in files if x.suffix.lower() in VIDEO_EXTS | IMAGE_EXTS], key=lambda p: natural_key(str(p.relative_to(folder))))
        is_numbered_chapter = bool(re.match(r"^\d+[-_]", folder.name))
        if audios or videos or is_numbered_chapter:
            assets = [media_cache.get(video) for video in videos] if media_cache else []
            if media_cache:
                for audio in audios:
                    media_cache.get(audio)
            chapters.append(Chapter(folder, audios, videos, assets))
    return Project(root_dir, chapters, bgms)


class ChapterMixer:
    def __init__(
        self,
        ffmpeg_path: str,
        options: ExportOptions,
        bgm_volume: float,
        bgm_same: bool,
        bgm_start_chapter: int,
        log,
        media_cache: MediaProbeCache | None = None,
        cancel_event: threading.Event | None = None,
        diversity_settings: BatchDiversitySettings | None = None,
        ffmpeg_threads: int | None = None,
        temp_root: Path | None = None,
    ):
        self.ffmpeg = ffmpeg_path
        self.ffprobe = ffprobe_from_ffmpeg(ffmpeg_path)
        self.options = options
        self.output_dir = options.output_dir
        self.bgm_volume = float(bgm_volume)
        self.bgm_same = bool(bgm_same)
        self.bgm_start_chapter = max(1, int(bgm_start_chapter))
        self.log = log
        self.media_cache = media_cache or MediaProbeCache(self.ffprobe, log)
        self.cancel_event = cancel_event or threading.Event()
        self.ffmpeg_threads = max(1, int(ffmpeg_threads)) if ffmpeg_threads else None
        self.temp_root = Path(temp_root) if temp_root else None
        if self.temp_root:
            self.temp_root.mkdir(parents=True, exist_ok=True)
        self.rng = random.Random(options.random_seed)
        self.diversity_settings = diversity_settings or BatchDiversitySettings(enabled=False)
        self.batch_seed = (
            int(options.random_seed)
            if options.random_seed is not None
            else random.SystemRandom().randint(0, (1 << 63) - 1)
        )
        self.batch_tracker = BatchUsageTracker(
            self.diversity_settings,
            batch_seed=self.batch_seed,
        )
        self._smart_limit_log: set[str] = set()
        self._duration_fallback_log: set[str] = set()
        self.bad_assets: set[str] = set()
        self._shared_asset_relax_log: set[str] = set()
        self._voice_balance_log: set[str] = set()
        self.strict_version_plans: dict[int, dict[str, ChapterRenderPlan]] = {}
        self.strict_plan_summaries: dict[str, Counter] = {}
        self._distribution_plans_ready = False

    def select_balanced_audio(
        self,
        chapter: Chapter,
        valid_audios: list[Path],
        version_index: int,
        chapter_index: int,
    ) -> Path:
        """Choose chapter voiceovers in a deterministic, batch-balanced rotation.

        For three voiceovers and eight outputs every voice is used 2 or 3 times
        in that chapter. The chapter offset keeps different chapters from always
        choosing the same version in one finished video.
        """
        pool = sorted(valid_audios, key=lambda item: natural_key(item.name))
        if not pool:
            raise RuntimeError(f"章节没有可用配音：{chapter.folder.name}")
        selected = pool[((max(1, int(version_index)) - 1) + (max(1, int(chapter_index)) - 1)) % len(pool)]
        if chapter.folder.name not in self._voice_balance_log:
            self._voice_balance_log.add(chapter.folder.name)
            low = self.options.versions // len(pool)
            high = math.ceil(self.options.versions / len(pool))
            self.log(
                f"配音均衡轮换：章节“{chapter.folder.name}”有 {len(pool)} 条配音，"
                f"本批 {self.options.versions} 条成片中每条配音计划使用 {low}～{high} 次。"
            )
        return selected

    def strict_asset_pool(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        rng: random.Random,
    ) -> list[VideoAsset]:
        assets = [
            asset
            for asset in chapter.assets
            if asset.can_randomize
            and asset.duration >= MIN_VALID_ASSET_SECONDS
            and self.asset_is_available(asset.path)
        ]
        if not assets:
            return []
        usable_count = max(
            1,
            math.ceil(
                len(assets)
                * max(1, min(100, int(rule.material_usage_rate)))
                / 100
            ),
        )
        if usable_count >= len(assets):
            return list(assets)
        # 严格均衡章节的参与池在整批开始前只抽取一次，后续版本不再变化。
        return rng.sample(assets, usable_count)

    def prepare_distribution_plans(
        self,
        project: Project,
        rules: dict[str, ChapterRule],
    ):
        """Pre-plan every strict-balance chapter for the whole export batch."""
        self.strict_version_plans = {
            version_index: {}
            for version_index in range(1, max(1, int(self.options.versions)) + 1)
        }
        self.strict_plan_summaries = {}

        for chapter_index, chapter in enumerate(project.chapters, start=1):
            rule = rules.get(chapter.folder.name, ChapterRule())
            if not is_strict_balance(rule):
                continue

            rng = random.Random(
                derive_version_seed(
                    self.batch_seed ^ 0x13579BDF2468ACE,
                    chapter_index,
                    0,
                )
            )
            assets = self.strict_asset_pool(chapter, rule, rng)
            if not assets:
                raise RuntimeError(f"严格均衡章节没有可用视频素材：{chapter.folder.name}")

            valid_audios = [
                audio
                for audio in chapter.audios
                if self.asset_is_available(audio) and self.media_cache.duration(audio) > 0
            ]
            mode = normalize_mode(rule.mode)
            use_fixed_plan = mode == MODE_FIXED or not valid_audios
            planned_counts: Counter = Counter(
                {normalize_asset_path(asset.path): 0 for asset in assets}
            )

            if use_fixed_plan:
                schedule = build_strict_balanced_schedule(
                    assets,
                    self.options.versions,
                    max(1, int(rule.pick_count)),
                    rng,
                )
                metadata_by_path = {asset.path.resolve(): asset for asset in assets}
                for version_index, selected_assets in enumerate(schedule, start=1):
                    sources = tuple(asset.path for asset in selected_assets)
                    usage_items = []
                    for asset in selected_assets:
                        planned_counts[normalize_asset_path(asset.path)] += 1
                        duration = asset.duration if asset.duration > 0 else DEFAULT_IMAGE_DURATION
                        usage_items.append(
                            TimelineItem(
                                asset=metadata_by_path.get(asset.path.resolve(), asset),
                                source_duration=duration,
                                output_duration=duration,
                            )
                        )
                    self.strict_version_plans[version_index][chapter.folder.name] = ChapterRenderPlan(
                        voice=None,
                        voice_duration=0.0,
                        match_result=None,
                        fixed_sources=sources,
                        usage_items=tuple(usage_items),
                    )
            else:
                projected_counts: Counter = Counter(
                    {normalize_asset_path(asset.path): 0 for asset in assets}
                )
                for version_index in range(1, self.options.versions + 1):
                    voice_rng = random.Random(
                        derive_version_seed(
                            self.batch_seed ^ (chapter_index * 0x45D9F3B),
                            version_index,
                            0,
                        )
                    )
                    voice = self.select_balanced_audio(chapter, valid_audios, version_index, chapter_index)
                    voice_duration = self.media_cache.duration(voice)
                    result = build_strict_balanced_timeline(
                        assets,
                        voice_duration,
                        projected_counts,
                        voice_rng,
                        max_items=MAX_LEGACY_SEGMENTS,
                    )
                    if result.fallback_required or not result.items:
                        raise RuntimeError(
                            f"章节“{chapter.folder.name}”严格均衡计划失败："
                            f"{result.warning or '无法覆盖配音时长'}"
                        )
                    result = quantize_timeline_to_frames(result, self.options.fps)
                    self.strict_version_plans[version_index][chapter.folder.name] = ChapterRenderPlan(
                        voice=voice,
                        voice_duration=voice_duration,
                        match_result=result,
                        fixed_sources=tuple(),
                        usage_items=result.items,
                    )
                planned_counts = Counter(projected_counts)

            self.strict_plan_summaries[chapter.folder.name] = planned_counts
            count_values = list(planned_counts.values())
            minimum = min(count_values, default=0)
            maximum = max(count_values, default=0)
            self.log(
                f"严格均衡计划：章节“{chapter.folder.name}”参与素材 {len(assets)} 条，"
                f"计划使用次数范围 {minimum}～{maximum} 次；"
                "整批顺序已预先锁定，各章节互不影响。"
            )

        self._distribution_plans_ready = True

    def strict_plan_for_version(self, version_index: int) -> dict[str, ChapterRenderPlan]:
        if not self._distribution_plans_ready:
            return {}
        return dict(self.strict_version_plans.get(version_index, {}))

    def smart_asset_pool(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        rng: random.Random,
    ) -> list[VideoAsset]:
        """Return one usable smart-dedup pool while preserving folder order.

        All valid chapter materials participate. The pool is restored to the
        chapter's natural file order, giving smart dedup a stable
        1 -> 2 -> 3 -> ... base sequence.
        """
        selected_paths = self.usable_pool(chapter.videos, 100, rng)
        selected_keys = {normalize_asset_path(path) for path in selected_paths}
        ordered_assets: list[VideoAsset] = []
        metadata_by_path = {asset.path.resolve(): asset for asset in chapter.assets}
        for source in chapter.videos:
            if normalize_asset_path(source) not in selected_keys:
                continue
            asset = metadata_by_path.get(source.resolve()) or self.media_cache.get(source)
            if (
                asset.can_randomize
                and asset.duration >= MIN_VALID_ASSET_SECONDS
                and self.asset_is_available(asset.path)
            ):
                ordered_assets.append(asset)
        return ordered_assets

    def smart_sequence_priority(
        self,
        chapter_name: str,
        assets: list[VideoAsset],
        counts: Counter | None = None,
    ) -> list[VideoAsset]:
        """Return assets in safe round-robin priority.

        Lower actual usage always wins first.  Ties keep the natural folder
        order.  Therefore normal runs become 1,2,3,1,2,3..., while a clip that
        had to be skipped for duration reasons stays under-used and is
        automatically moved to the front on the next suitable task.
        """
        if not assets:
            return []
        working = counts if counts is not None else Counter(
            {
                normalize_asset_path(asset.path): self.batch_tracker.usage(
                    asset.path,
                    chapter_name,
                )
                for asset in assets
            }
        )
        order_index = {normalize_asset_path(asset.path): index for index, asset in enumerate(assets)}
        return sorted(
            assets,
            key=lambda asset: (
                int(working[normalize_asset_path(asset.path)]),
                order_index[normalize_asset_path(asset.path)],
            ),
        )

    def smart_sequence_candidate_key(
        self,
        chapter_name: str,
        candidate: MatchResult,
        ordered_assets: list[VideoAsset],
    ) -> tuple:
        """Score an already duration-safe candidate by round-robin order.

        Duration safety is handled before this method: candidates reaching this
        method are safe timelines.  The primary score therefore models the
        desired sequential extraction.  If the next asset cannot appear in a
        safe candidate, the next safe asset is chosen; the skipped asset keeps a
        lower usage count and is naturally back-filled later.
        """
        if not ordered_assets:
            return (10**9, 10**9, math.inf, math.inf, tuple())
        asset_by_key = {normalize_asset_path(asset.path): asset for asset in ordered_assets}
        order_index = {key: index for index, key in enumerate(asset_by_key)}
        counts = Counter(
            {
                key: self.batch_tracker.usage(asset.path, chapter_name)
                for key, asset in asset_by_key.items()
            }
        )
        sequence_penalty = 0
        previous_key = ""
        for item in candidate.items:
            key = normalize_asset_path(item.asset.path)
            if key not in order_index:
                sequence_penalty += len(order_index) * 4
                continue
            priority_keys = sorted(
                order_index,
                key=lambda value: (int(counts[value]), order_index[value]),
            )
            rank = priority_keys.index(key)
            sequence_penalty += rank
            if previous_key == key and len(priority_keys) > 1:
                sequence_penalty += len(priority_keys)
            counts[key] += 1
            previous_key = key

        count_values = list(counts.values())
        imbalance = max(count_values, default=0) - min(count_values, default=0)
        diversity_score = self.batch_tracker.score_match(
            chapter_name,
            candidate,
            max_asset_usage=None,
            prefer_unused=False,
            auto_relax_usage_limit=True,
        )
        signature = tuple(
            order_index.get(normalize_asset_path(item.asset.path), len(order_index))
            for item in candidate.items
        )
        return (
            int(sequence_penalty),
            float(candidate.score),
            float(diversity_score),
            int(imbalance),
            signature,
        )

    def select_smart_sequential_candidate(
        self,
        chapter_name: str,
        candidates: list[MatchResult],
        ordered_assets: list[VideoAsset],
        retry_index: int = 0,
    ) -> MatchResult | None:
        """Pick the safest candidate that best follows natural round-robin order."""
        ranked = [
            (self.smart_sequence_candidate_key(chapter_name, candidate, ordered_assets), candidate)
            for candidate in candidates
            if candidate.items and not candidate.fallback_required
        ]
        if not ranked:
            return None
        ranked.sort(key=lambda item: item[0])
        best_sequence_penalty = ranked[0][0][0]
        equally_sequential = [
            candidate
            for key, candidate in ranked
            if key[0] == best_sequence_penalty
        ]
        # Retries may explore only candidates with the same sequence quality;
        # they never sacrifice round-robin order merely to chase randomness.
        return equally_sequential[int(retry_index) % len(equally_sequential)]

    def build_smart_sequential_timeline(
        self,
        chapter_name: str,
        assets: list[VideoAsset],
        target_duration: float,
        max_items: int = MAX_LEGACY_SEGMENTS,
    ) -> MatchResult:
        """Build an original-speed, frame-safe timeline in round-robin order.

        The current preferred asset is used whenever it can leave a safe tail.
        If it cannot, it is temporarily skipped in favour of the first safe
        finisher.  Because skipped clips keep a lower usage count, later tasks
        automatically back-fill them.  No artificial freeze frame is added.
        """
        usable = [
            asset
            for asset in assets
            if asset.can_randomize
            and asset.duration >= MIN_VALID_ASSET_SECONDS
            and self.asset_is_available(asset.path)
        ]
        target = max(0.0, float(target_duration))
        if target <= 0 or not usable:
            return MatchResult(
                items=tuple(),
                target_duration=target,
                original_total=0.0,
                final_total=0.0,
                score=math.inf,
                method="智能降重顺序轮询不可用",
                fallback_required=True,
                warning="没有可用素材或目标时长无效。",
            )

        counts = Counter(
            {
                normalize_asset_path(asset.path): self.batch_tracker.usage(
                    asset.path,
                    chapter_name,
                )
                for asset in usable
            }
        )
        remaining = target
        items: list[TimelineItem] = []
        previous_key = ""
        min_shot = SMART_SEQUENCE_MIN_SHOT_SECONDS

        while remaining > 1e-9 and len(items) < max(1, int(max_items)):
            priority = self.smart_sequence_priority(chapter_name, usable, counts)
            if previous_key and len(priority) > 1:
                non_repeat = [
                    asset
                    for asset in priority
                    if normalize_asset_path(asset.path) != previous_key
                ]
                if non_repeat:
                    # Keep the first item if it is already the right sequential
                    # choice; otherwise avoid an immediate duplicate only when
                    # an equally or less-used alternative exists.
                    first = priority[0]
                    first_key = normalize_asset_path(first.path)
                    minimum_count = int(counts[first_key])
                    alternatives = [
                        asset for asset in non_repeat
                        if int(counts[normalize_asset_path(asset.path)]) <= minimum_count
                    ]
                    if first_key == previous_key and alternatives:
                        chosen_priority = alternatives + [
                            asset for asset in priority if asset not in alternatives
                        ]
                        priority = chosen_priority

            chosen = priority[0]
            chosen_take = min(float(chosen.duration), remaining)
            leftover = remaining - chosen_take

            # A full preferred clip that leaves a tiny final tail would create
            # an obvious flash shot.  First try reserving one safe tail segment;
            # if that is impossible, temporarily skip to the first safe finisher.
            if (
                chosen.duration < remaining - 1e-9
                and 1e-9 < leftover < min_shot
            ):
                reserve_take = remaining - min_shot
                if reserve_take >= min_shot and reserve_take <= chosen.duration + 1e-9:
                    chosen_take = reserve_take
                    leftover = min_shot
                else:
                    finishers = [
                        asset for asset in priority[1:]
                        if asset.duration + 1e-9 >= remaining
                    ]
                    if finishers:
                        chosen = finishers[0]
                        chosen_take = remaining
                        leftover = 0.0

            # Prefer to avoid very short source clips when a safe alternative is
            # available.  Short clips are still allowed as a last resort.
            if chosen.duration < min_shot and remaining >= min_shot:
                safer = [asset for asset in priority[1:] if asset.duration >= min_shot]
                if safer:
                    chosen = safer[0]
                    chosen_take = min(float(chosen.duration), remaining)
                    leftover = remaining - chosen_take

            take = max(1e-3, min(float(chosen.duration), chosen_take, remaining))
            items.append(
                TimelineItem(
                    asset=chosen,
                    source_duration=take,
                    output_duration=take,
                    playback_speed=1.0,
                    trimmed=take < float(chosen.duration) - 1e-6,
                )
            )
            key = normalize_asset_path(chosen.path)
            counts[key] += 1
            previous_key = key
            remaining -= take

        if remaining > 1e-6:
            return MatchResult(
                items=tuple(),
                target_duration=target,
                original_total=target - remaining,
                final_total=target - remaining,
                score=math.inf,
                method="智能降重顺序轮询镜头数超限",
                fallback_required=True,
                warning=f"预计需要超过 {max_items} 个镜头才能安全覆盖配音。",
            )

        final_total = sum(item.output_duration for item in items)
        return MatchResult(
            items=tuple(items),
            target_duration=target,
            original_total=sum(item.source_duration for item in items),
            final_total=final_total,
            score=float(len(items)),
            method="智能降重（安全顺序轮询，跳过自动回补）",
            retry_count=0,
            fallback_required=False,
            warning="",
        )

    def build_smart_fixed_plan(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        rng: random.Random,
    ) -> ChapterRenderPlan:
        """Choose complete fixed clips by natural round-robin order."""
        assets = self.smart_asset_pool(chapter, rule, rng)
        if not assets:
            raise RuntimeError(f"智能降重章节没有可用视频素材：{chapter.folder.name}")
        self.batch_tracker.register_assets(assets, chapter.folder.name)

        temp_counts = Counter(
            {
                normalize_asset_path(asset.path): self.batch_tracker.usage(
                    asset.path,
                    chapter.folder.name,
                )
                for asset in assets
            }
        )
        selected: list[VideoAsset] = []
        target_count = max(1, int(rule.pick_count))
        for _slot in range(target_count):
            priority = self.smart_sequence_priority(
                chapter.folder.name,
                assets,
                temp_counts,
            )
            used_this_version = {normalize_asset_path(item.path) for item in selected}
            unique_priority = [
                asset for asset in priority
                if normalize_asset_path(asset.path) not in used_this_version
            ]
            chosen = (unique_priority or priority)[0]
            selected.append(chosen)
            temp_counts[normalize_asset_path(chosen.path)] += 1

        usage_items = tuple(
            TimelineItem(
                asset=asset,
                source_duration=asset.duration if asset.duration > 0 else DEFAULT_IMAGE_DURATION,
                output_duration=asset.duration if asset.duration > 0 else DEFAULT_IMAGE_DURATION,
            )
            for asset in selected
        )
        return ChapterRenderPlan(
            fixed_sources=tuple(asset.path for asset in selected),
            usage_items=usage_items,
        )

    def prepare_simple_smart_plans(
        self,
        project: Project,
        rules: dict[str, ChapterRule],
        version_index: int,
    ) -> dict[str, ChapterRenderPlan]:
        """Plan smart chapters that do not use the duration-candidate search.

        This covers fixed/self-audio chapters and fill chapters with automatic
        duration matching disabled, so the two radio choices genuinely apply
        to every chapter mode.
        """
        plans: dict[str, ChapterRenderPlan] = {}
        for chapter_index, chapter in enumerate(project.chapters, start=1):
            rule = rules.get(chapter.folder.name, ChapterRule())
            if not is_smart_dedup(rule):
                continue
            rng = random.Random(
                derive_version_seed(
                    self.batch_seed ^ (chapter_index * 0x27D4EB2D),
                    version_index,
                    0,
                )
            )
            valid_audios = [
                audio
                for audio in chapter.audios
                if self.asset_is_available(audio) and self.media_cache.duration(audio) > 0
            ]
            mode = normalize_mode(rule.mode)
            if mode == MODE_FIXED or not valid_audios:
                plans[chapter.folder.name] = self.build_smart_fixed_plan(
                    chapter,
                    rule,
                    rng,
                )
                continue
            if rule.smart_duration_matching:
                continue

            assets = self.smart_asset_pool(chapter, rule, rng)
            if not assets:
                raise RuntimeError(f"智能降重章节没有可用视频素材：{chapter.folder.name}")
            self.batch_tracker.register_assets(assets, chapter.folder.name)
            voice = self.select_balanced_audio(chapter, valid_audios, version_index, chapter_index)
            voice_duration = self.media_cache.duration(voice)
            result = self.build_smart_sequential_timeline(
                chapter.folder.name,
                assets,
                voice_duration,
                max_items=MAX_LEGACY_SEGMENTS,
            )
            if result.fallback_required or not result.items:
                raise RuntimeError(
                    f"章节“{chapter.folder.name}”智能降重安全顺序轮询失败："
                    f"{result.warning or '无法覆盖配音时长'}"
                )
            result = quantize_timeline_to_frames(result, self.options.fps)
            plans[chapter.folder.name] = ChapterRenderPlan(
                voice=voice,
                voice_duration=voice_duration,
                match_result=result,
                usage_items=result.items,
            )
        return plans

    def strict_balance_audit(self) -> list[str]:
        """Compare successful output usage with each chapter's strict plan."""
        lines: list[str] = []
        for chapter_name, planned in sorted(self.strict_plan_summaries.items()):
            actual_counter = self.batch_tracker.chapter_usage_counts.get(chapter_name, Counter())
            keys = list(planned.keys())
            actual_values = [int(actual_counter.get(key, 0)) for key in keys]
            planned_values = [int(planned.get(key, 0)) for key in keys]
            actual_min = min(actual_values, default=0)
            actual_max = max(actual_values, default=0)
            planned_min = min(planned_values, default=0)
            planned_max = max(planned_values, default=0)
            balanced = actual_max - actual_min <= 1
            matches_plan = all(
                int(actual_counter.get(key, 0)) == int(planned.get(key, 0))
                for key in keys
            )
            status = "通过" if balanced else "异常"
            plan_status = "与整批计划一致" if matches_plan else "因失败或取消与完整计划不同"
            lines.append(
                f"章节“{chapter_name}”：{status}，实际次数范围 {actual_min}～{actual_max} 次；"
                f"完整计划范围 {planned_min}～{planned_max} 次，{plan_status}。"
            )
        return lines

    def smart_usage_limit(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        target_duration: float,
    ) -> tuple[int, int, int]:
        """根据成片数量、章节素材数和配音时长估算顺序轮询复用量。

        返回：(智能使用上限、预计每条使用素材数、参与计算的素材数)。
        该估算只用于提示和容量判断，不作为导致整批导出失败的硬门槛。
        """
        assets = [
            asset
            for asset in chapter.assets
            if asset.can_randomize and asset.duration > 0
        ]
        if not assets:
            return max(1, int(rule.max_asset_usage)), 1, 0

        usable_count = max(
            1,
            math.ceil(
                len(assets)
                * max(1, min(100, int(rule.material_usage_rate)))
                / 100
            ),
        )
        durations = sorted((asset.duration for asset in assets), reverse=True)[:usable_count]
        accumulated = 0.0
        estimated_assets = 0
        safe_target = max(0.01, float(target_duration)) * MIN_PLAYBACK_SPEED
        # 素材一轮总时长不足时，按均衡循环继续估算。
        cycles = 0
        while durations and accumulated < safe_target and cycles < MAX_LEGACY_SEGMENTS:
            cycles += 1
            for duration in durations:
                accumulated += duration
                estimated_assets += 1
                if accumulated >= safe_target:
                    break
        estimated_assets = max(1, estimated_assets)

        required_uses = max(1, int(self.options.versions)) * estimated_assets
        calculated_limit = math.ceil(required_uses / max(1, usable_count))
        return max(1, calculated_limit), estimated_assets, usable_count

    @staticmethod
    def diversity_quality(comparisons: list[OverlapMetrics], retry: int) -> tuple:
        """数值越小代表候选成片越不重复。"""
        if not comparisons:
            return (0, 0.0, 0.0, -1.0, retry)
        repeated = sum(1 for metric in comparisons if metric.repeated_sequence)
        worst_overlap = max(metric.duration_weighted_overlap for metric in comparisons)
        average_overlap = sum(metric.duration_weighted_overlap for metric in comparisons) / len(comparisons)
        lowest_difference = min(metric.different_chapter_ratio for metric in comparisons)
        return (repeated, worst_overlap, average_overlap, -lowest_difference, retry)

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise RuntimeError("用户已取消导出")

    def asset_is_available(self, path: Path) -> bool:
        try:
            key = normalize_asset_path(path)
        except Exception:
            key = str(path).casefold()
        return path.exists() and key not in self.bad_assets

    def mark_bad_asset(self, path: Path, reason: str):
        try:
            key = normalize_asset_path(path)
        except Exception:
            key = str(path).casefold()
        if key not in self.bad_assets:
            self.bad_assets.add(key)
            self.log(f"已隔离异常素材：{path.name} / {reason}")

    def run_ffmpeg(self, cmd, stage: str = ""):
        self.check_cancelled()
        if stage:
            self.log(f"处理阶段：{stage}")
        cmd = [str(item) for item in cmd]
        if self.ffmpeg_threads and "libx264" in cmd and "-threads" not in cmd:
            cmd[-1:-1] = ["-threads", str(self.ffmpeg_threads)]
        return run_command(cmd, self.log, cancel_event=self.cancel_event)

    def emergency_duration_result(
        self,
        chapter_name: str,
        assets: list[VideoAsset],
        target_duration: float,
        rng=None,
    ) -> MatchResult:
        usable = [
            asset for asset in assets
            if asset.can_randomize
            and asset.duration >= MIN_VALID_ASSET_SECONDS
            and self.asset_is_available(asset.path)
        ]
        result = self.build_smart_sequential_timeline(
            chapter_name,
            usable,
            target_duration,
            max_items=MAX_LEGACY_SEGMENTS,
        )
        if result.fallback_required or not result.items:
            raise RuntimeError(result.warning or "安全顺序轮询也无法覆盖配音时长")
        return quantize_timeline_to_frames(result, self.options.fps)

    def video_filter(self):
        return (
            f"scale={self.options.width}:{self.options.height}:force_original_aspect_ratio=increase,"
            f"crop={self.options.width}:{self.options.height},setsar=1,setpts=PTS-STARTPTS,"
            f"fps={self.options.fps},format=yuv420p"
        )

    def video_geometry_filter(self):
        return (
            f"scale={self.options.width}:{self.options.height}:force_original_aspect_ratio=increase,"
            f"crop={self.options.width}:{self.options.height},setsar=1,"
            f"fps={self.options.fps},format=yuv420p"
        )

    def video_args(self):
        return [
            "-fps_mode",
            "cfr",
            "-c:v",
            "libx264",
            "-preset",
            ENCODE_PRESET,
            "-crf",
            str(self.options.crf),
            "-video_track_timescale",
            str(max(1000, self.options.fps * 1000)),
        ]

    def audio_args(self):
        return ["-c:a", "aac", "-b:a", AUDIO_BITRATE, "-ar", "44100", "-ac", "2"]

    def prepare_version_plan(
        self,
        project: Project,
        rules: dict[str, ChapterRule],
        version_index: int,
    ) -> PreparedVersion | None:
        """Plan strict allocations and sequence-first smart-dedup candidates before rendering."""
        strict_plans = self.strict_plan_for_version(version_index)
        simple_smart_plans = self.prepare_simple_smart_plans(
            project,
            rules,
            version_index,
        )
        base_plans = {**strict_plans, **simple_smart_plans}
        enabled_rules = {
            chapter.folder.name: rules.get(chapter.folder.name, ChapterRule())
            for chapter in project.chapters
            if (
                is_smart_dedup(rules.get(chapter.folder.name, ChapterRule()))
                and normalize_mode(rules.get(chapter.folder.name, ChapterRule()).mode) == MODE_FILL
                and rules.get(chapter.folder.name, ChapterRule()).smart_duration_matching
                and bool(chapter.audios)
            )
        }
        strict_usage = {
            name: plan.usage_items
            for name, plan in strict_plans.items()
            if plan.usage_items
        }
        simple_usage = {
            name: plan.usage_items
            for name, plan in simple_smart_plans.items()
            if plan.usage_items
        }
        if not enabled_rules:
            if base_plans:
                simple_timeline = VersionTimeline(
                    version_index=version_index,
                    chapters=simple_usage,
                    retry_count=0,
                )
                return PreparedVersion(
                    chapter_plans=base_plans,
                    timeline=simple_timeline,
                    usage_timeline=VersionTimeline(
                        version_index=version_index,
                        chapters={**strict_usage, **simple_usage},
                        retry_count=0,
                    ),
                    comparisons=[],
                )
            return None
        if version_index == 1:
            self.log(f"批次随机种子：{self.batch_seed}")

        for chapter in project.chapters:
            rule = rules.get(chapter.folder.name, ChapterRule())
            if (
                is_smart_dedup(rule)
                and normalize_mode(rule.mode) == MODE_FILL
                and rule.smart_duration_matching
            ):
                self.batch_tracker.register_assets(
                    (
                        asset
                        for asset in chapter.assets
                        if asset.can_randomize and asset.duration > 0
                    ),
                    chapter.folder.name,
                )

        candidate_cache: dict[tuple, list[MatchResult]] = {}
        best_effort: tuple[tuple, PreparedVersion] | None = None
        requested_retries = max(
            1,
            max((rule.retry_count for rule in enabled_rules.values()), default=1),
        )
        max_retries = min(MAX_EFFECTIVE_DIVERSITY_RETRIES, requested_retries)
        if requested_retries > max_retries:
            self.log(
                f"组合搜索已启用时间保险：界面设置 {requested_retries} 次，"
                f"本次最多执行 {max_retries} 次，并在超时后自动使用最优保底方案。"
            )
        version_deadline = time.monotonic() + PLAN_VERSION_TIMEOUT_SECONDS

        for retry in range(max_retries):
            if time.monotonic() >= version_deadline:
                self.log(
                    f"成片 {version_index:03d} 组合规划超过 {int(PLAN_VERSION_TIMEOUT_SECONDS)} 秒，"
                    "已停止继续搜索并准备使用当前最优方案。"
                )
                break
            self.check_cancelled()
            rng = random.Random(derive_version_seed(self.batch_seed, version_index, retry))
            chapter_plans: dict[str, ChapterRenderPlan] = dict(base_plans)
            variable_chapters: dict[str, tuple[TimelineItem, ...]] = dict(simple_usage)
            usage_chapters: dict[str, tuple[TimelineItem, ...]] = {
                **strict_usage,
                **simple_usage,
            }
            reserved_assets: set[str] = {
                normalize_asset_path(item.asset.path)
                for items in usage_chapters.values()
                for item in items
            }
            failed_chapter = ""

            for chapter_index, chapter in enumerate(project.chapters, start=1):
                if time.monotonic() >= version_deadline:
                    failed_chapter = chapter.folder.name
                    break
                chapter_started = time.monotonic()
                rule = rules.get(chapter.folder.name, ChapterRule())
                if (
                    not is_smart_dedup(rule)
                    or normalize_mode(rule.mode) != MODE_FILL
                    or not rule.smart_duration_matching
                ):
                    continue
                valid_audios = [
                    audio
                    for audio in chapter.audios
                    if self.asset_is_available(audio) and self.media_cache.duration(audio) > 0
                ]
                if not valid_audios:
                    continue
                voice = self.select_balanced_audio(chapter, valid_audios, version_index, chapter_index)
                voice_duration = self.media_cache.duration(voice)

                base_assets = self.smart_asset_pool(chapter, rule, rng)
                assets = [
                    asset
                    for asset in base_assets
                    if normalize_asset_path(asset.path) not in reserved_assets
                ]
                if not assets and base_assets:
                    assets = base_assets
                    if chapter.folder.name not in self._shared_asset_relax_log:
                        self._shared_asset_relax_log.add(chapter.folder.name)
                        self.log(
                            f"章节“{chapter.folder.name}”与其他章节存在共享素材，"
                            "已自动放宽跨章节占用限制，避免无素材可选。"
                        )
                if not assets:
                    failed_chapter = chapter.folder.name
                    break

                smart_limit, estimated_assets, usable_count = self.smart_usage_limit(
                    chapter,
                    rule,
                    voice_duration,
                )
                if chapter.folder.name not in self._smart_limit_log:
                    self._smart_limit_log.add(chapter.folder.name)
                    self.log(
                        f"智能降重：章节“{chapter.folder.name}”共有 {usable_count} 条参与素材，"
                        f"每条成片预计使用 {estimated_assets} 条；输出 {self.options.versions} 条时，"
                        f"按素材顺序安全轮询，预计单素材平均约 {smart_limit} 次；时长不合适会跳过并在后续自动回补。"
                    )

                cache_key = (
                    chapter.folder.name,
                    round(voice_duration, 6),
                    tuple(sorted(normalize_asset_path(asset.path) for asset in assets)),
                )
                candidates = candidate_cache.get(cache_key)
                if candidates is None:
                    candidate_rng = random.Random(
                        derive_version_seed(self.batch_seed ^ chapter_index, version_index, 0)
                    )
                    candidates = find_safe_duration_candidates(
                        assets,
                        voice_duration,
                        candidate_rng,
                        limit=max(20, min(60, self.diversity_settings.top_candidate_pool * 8)),
                    )
                    if not candidates:
                        emergency = self.emergency_duration_result(
                            chapter.folder.name,
                            assets,
                            voice_duration,
                            candidate_rng,
                        )
                        candidates = [emergency]
                        self.log(
                            f"自动时长适配：章节“{chapter.folder.name}”候选搜索为空，"
                            "已直接生成安全顺序轮询方案。"
                        )
                    candidate_cache[cache_key] = candidates
                if time.monotonic() - chapter_started > PLAN_CHAPTER_TIMEOUT_SECONDS:
                    self.log(
                        f"章节“{chapter.folder.name}”规划超过 {int(PLAN_CHAPTER_TIMEOUT_SECONDS)} 秒，"
                        "已停止继续扩展候选，使用当前最优方案。"
                    )

                if candidates and candidates[0].method.startswith("安全补齐模式"):
                    # 精准候选为空时，smart_duration 会返回随机均衡补齐候选。
                    # 智能降重现在以“顺序轮询”为基础，因此这里改用确定性的
                    # 安全顺序补齐，避免回退阶段重新打乱 1、2、3… 的抽取逻辑。
                    candidates = [
                        self.emergency_duration_result(
                            chapter.folder.name,
                            assets,
                            voice_duration,
                            rng,
                        )
                    ]
                    if chapter.folder.name not in self._duration_fallback_log:
                        self._duration_fallback_log.add(chapter.folder.name)
                        self.log(
                            f"自动时长适配：章节“{chapter.folder.name}”未找到严格安全组合，"
                            "已自动切换为安全顺序轮询；按文件顺序优先抽取，时长不合适自动跳过并回补，继续导出。"
                        )

                selected = self.select_smart_sequential_candidate(
                    chapter.folder.name,
                    candidates,
                    assets,
                    retry_index=retry,
                )
                if selected is None:
                    try:
                        selected = self.emergency_duration_result(chapter.folder.name, assets, voice_duration, rng)
                        self.log(
                            f"章节“{chapter.folder.name}”智能降重候选选择失败，"
                            "已自动使用安全顺序轮询方案继续导出。"
                        )
                    except Exception:
                        failed_chapter = chapter.folder.name
                        break
                selected = quantize_timeline_to_frames(selected, self.options.fps)
                if selected.min_speed < 0.90 - 1e-6:
                    selected = self.emergency_duration_result(chapter.folder.name, assets, voice_duration, rng)
                    self.log(
                        f"章节“{chapter.folder.name}”帧对齐后速度异常，"
                        "已改用原速安全顺序轮询方案。"
                    )

                chapter_plans[chapter.folder.name] = ChapterRenderPlan(
                    voice=voice,
                    voice_duration=voice_duration,
                    match_result=selected,
                    usage_items=selected.items,
                )
                variable_chapters[chapter.folder.name] = selected.items
                usage_chapters[chapter.folder.name] = selected.items
                reserved_assets.update(
                    normalize_asset_path(item.asset.path)
                    for item in selected.items
                )

            if failed_chapter:
                continue

            timeline = VersionTimeline(
                version_index=version_index,
                chapters=variable_chapters,
                retry_count=retry,
            )
            usage_timeline = VersionTimeline(
                version_index=version_index,
                chapters=usage_chapters,
                retry_count=retry,
            )
            chapter_limits = {
                name: {
                    "enabled": True,
                    "max_overlap": rule.max_overlap,
                    "min_difference": rule.min_difference,
                }
                for name, rule in enabled_rules.items()
            }
            valid, comparisons = self.batch_tracker.evaluate_timeline(
                timeline,
                chapter_limits,
            )
            prepared = PreparedVersion(
                chapter_plans=chapter_plans,
                timeline=timeline,
                usage_timeline=usage_timeline,
                comparisons=comparisons,
            )
            quality = self.diversity_quality(comparisons, retry)
            if best_effort is None or quality < best_effort[0]:
                best_effort = (quality, prepared)
            if valid:
                self.log_diversity_plan(timeline, comparisons)
                return prepared

        if best_effort is not None:
            _quality, prepared = best_effort
            comparisons = prepared.comparisons
            worst_overlap = max(
                (metric.duration_weighted_overlap for metric in comparisons),
                default=0.0,
            )
            lowest_difference = min(
                (metric.different_chapter_ratio for metric in comparisons),
                default=1.0,
            )
            self.log(
                f"智能降重自动放宽：成片 {version_index:03d} 未达到手动阈值，"
                f"已从 {max_retries} 组候选中选择当前重复度最低的方案继续导出；"
                f"最高加权重复率 {worst_overlap:.1%}，最低章节差异 {lowest_difference:.1%}。"
            )
            self.log_diversity_plan(prepared.timeline, comparisons)
            return prepared

        self.log(
            f"成片 {version_index:03d} 未在限定时间内得到完整智能降重方案，"
            "已自动切换为整条成片安全规划，不再中断导出。"
        )
        return self.prepare_emergency_plan(project, rules, version_index)

    def prepare_emergency_plan(
        self,
        project: Project,
        rules: dict[str, ChapterRule],
        version_index: int,
    ) -> PreparedVersion:
        """Build a renderable backup while preserving preplanned strict chapters."""
        rng = random.Random(
            derive_version_seed(self.batch_seed ^ 0x5A5A5A5A, version_index, 0)
        )
        strict_plans = self.strict_plan_for_version(version_index)
        simple_smart_plans = self.prepare_simple_smart_plans(
            project,
            rules,
            version_index,
        )
        chapter_plans: dict[str, ChapterRenderPlan] = {
            **strict_plans,
            **simple_smart_plans,
        }
        variable_chapters: dict[str, tuple[TimelineItem, ...]] = {
            name: plan.usage_items
            for name, plan in simple_smart_plans.items()
            if plan.usage_items
        }
        usage_chapters: dict[str, tuple[TimelineItem, ...]] = {
            **{
                name: plan.usage_items
                for name, plan in strict_plans.items()
                if plan.usage_items
            },
            **variable_chapters,
        }
        for chapter_index, chapter in enumerate(project.chapters, start=1):
            self.check_cancelled()
            rule = rules.get(chapter.folder.name, ChapterRule())
            if (
                not is_smart_dedup(rule)
                or normalize_mode(rule.mode) != MODE_FILL
                or not rule.smart_duration_matching
            ):
                continue
            valid_audios = [
                audio
                for audio in chapter.audios
                if self.asset_is_available(audio) and self.media_cache.duration(audio) > 0
            ]
            if not valid_audios:
                continue
            voice = self.select_balanced_audio(chapter, valid_audios, version_index, chapter_index)
            voice_duration = self.media_cache.duration(voice)
            assets = [
                asset
                for asset in chapter.assets
                if asset.can_randomize
                and asset.duration >= MIN_VALID_ASSET_SECONDS
                and self.asset_is_available(asset.path)
            ]
            if not assets:
                raise RuntimeError(f"章节没有可用视频素材：{chapter.folder.name}")
            result = self.emergency_duration_result(chapter.folder.name, assets, voice_duration, rng)
            chapter_plans[chapter.folder.name] = ChapterRenderPlan(
                voice=voice,
                voice_duration=voice_duration,
                match_result=result,
                usage_items=result.items,
            )
            variable_chapters[chapter.folder.name] = result.items
            usage_chapters[chapter.folder.name] = result.items
            self.log(
                f"安全规划：章节“{chapter.folder.name}”使用 {len(result.items)} 个镜头覆盖 "
                f"{voice_duration:.2f} 秒配音。"
            )
        timeline = VersionTimeline(
            version_index=version_index,
            chapters=variable_chapters,
            retry_count=-1,
        )
        usage_timeline = VersionTimeline(
            version_index=version_index,
            chapters=usage_chapters,
            retry_count=-1,
        )
        return PreparedVersion(
            chapter_plans=chapter_plans,
            timeline=timeline,
            usage_timeline=usage_timeline,
            comparisons=[],
        )

    def log_diversity_plan(self, timeline: VersionTimeline, comparisons: list[OverlapMetrics]):
        total_items = 0
        first_use = 0
        reused_once = 0
        reaches_limit = 0
        for chapter_name, chapter_items in timeline.chapters.items():
            total_items += len(chapter_items)
            for item in chapter_items:
                current = self.batch_tracker.usage(item.asset.path, chapter_name)
                first_use += current == 0
                reused_once += current == 1
                reaches_limit += current + 1 >= self.diversity_settings.max_asset_usage
        self.log(f"成片编号：video_{timeline.version_index:03d}")
        self.log(f"使用普通素材：{total_items} 条")
        self.log(f"首次使用素材：{first_use} 条")
        self.log(f"重复使用 1 次素材：{reused_once} 条")
        self.log(f"本次后达到使用上限素材：{reaches_limit} 条")
        self.log(f"组合重试次数：{timeline.retry_count} 次")
        for previous, metrics in zip(self.batch_tracker.versions, comparisons):
            self.log(
                f"与 video_{previous.version_index:03d}：素材重复率 {metrics.asset_overlap:.1%} / "
                f"加权重复率 {metrics.duration_weighted_overlap:.1%} / "
                f"不同可变章节 {metrics.different_chapter_ratio:.1%}"
            )

    def usable_pool(self, videos: list[Path], usage_rate: int = 100, rng: random.Random | None = None):
        """All chapter video materials always participate (fixed at 100%)."""
        if not videos:
            return []
        return list(videos)

    def next_source(self, pool: list[Path], state: dict):
        if not state.get("items"):
            state["items"] = list(pool)
            self.rng.shuffle(state["items"])
            if len(pool) > 1 and state["items"][-1] == state.get("last"):
                state["items"].insert(0, state["items"].pop())
        source = state["items"].pop()
        state["last"] = source
        return source

    def make_segment(self, source: Path, duration: float, index: int, temp_dir: Path, keep_audio: bool, prefer_tail_cut: bool):
        self.check_cancelled()
        out = temp_dir / f"shot_{index:04d}.mp4"
        duration = max(0.1, float(duration))
        vf = self.video_filter()
        if source.suffix.lower() in IMAGE_EXTS:
            cmd = [
                self.ffmpeg,
                "-y",
                "-loop",
                "1",
                "-t",
                f"{duration:.3f}",
                "-i",
                str(source),
                "-f",
                "lavfi",
                "-t",
                f"{duration:.3f}",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                vf,
                *self.video_args(),
                *self.audio_args(),
                "-shortest",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(out),
            ]
            try:
                self.run_ffmpeg(cmd, stage=f"生成镜头 {index}")
            except Exception as exc:
                self.mark_bad_asset(source, str(exc).splitlines()[-1])
                raise
            return out

        metadata = self.media_cache.get(source)
        source_duration = metadata.duration
        if source_duration > 0:
            duration = min(duration, source_duration)
        cmd = [self.ffmpeg, "-y", "-fflags", "+genpts"]
        if prefer_tail_cut or source_duration <= duration + 0.2:
            cmd += ["-i", str(source), "-t", f"{duration:.3f}"]
        else:
            start = self.rng.uniform(0, max(0.0, source_duration - duration))
            cmd += ["-ss", f"{start:.3f}", "-i", str(source), "-t", f"{duration:.3f}"]

        if keep_audio and metadata.has_audio:
            cmd += [
                "-map",
                "0:v:0",
                "-map",
                "0:a:0",
                "-vf",
                vf,
                "-af",
                f"atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,afade=t=in:st=0:d=0.03,afade=t=out:st={max(0, duration - 0.03):.3f}:d=0.03,aresample=async=1000:first_pts=0",
            ]
        else:
            cmd += [
                "-f",
                "lavfi",
                "-t",
                f"{duration:.3f}",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                vf,
                "-af",
                "aresample=async=1000:first_pts=0,asetpts=PTS-STARTPTS",
            ]
        cmd += [*self.video_args(), *self.audio_args(), "-shortest", "-avoid_negative_ts", "make_zero", "-movflags", "+faststart", str(out)]
        try:
            self.run_ffmpeg(cmd, stage=f"生成镜头 {index}")
        except Exception as exc:
            self.mark_bad_asset(source, str(exc).splitlines()[-1])
            raise
        return out

    def make_smart_segment(self, item: TimelineItem, index: int, temp_dir: Path, keep_audio: bool):
        """按智能时间线生成镜头；只调整画面 PTS，不改变任何音频速度。"""
        self.check_cancelled()
        source = item.asset.path
        if item.asset.is_image:
            return self.make_segment(source, item.output_duration, index, temp_dir, keep_audio, True)

        out = temp_dir / f"shot_{index:04d}.mp4"
        source_duration = max(0.05, min(item.source_duration, item.asset.duration))
        output_duration = max(1 / max(1, self.options.fps), item.output_duration)
        speed = max(0.01, item.playback_speed)
        vf = (
            f"trim=duration={source_duration:.6f},"
            f"setpts=(PTS-STARTPTS)/{speed:.9f},"
            f"{self.video_geometry_filter()}"
        )
        cmd = [self.ffmpeg, "-y", "-fflags", "+genpts", "-i", str(source)]

        if keep_audio and item.asset.has_audio:
            pad_duration = max(0.0, output_duration - source_duration)
            audio_filter = (
                f"atrim=duration={source_duration:.6f},asetpts=PTS-STARTPTS,"
                f"apad=pad_dur={pad_duration:.6f},atrim=duration={output_duration:.6f},"
                "afade=t=in:st=0:d=0.03,"
                f"afade=t=out:st={max(0, output_duration - 0.03):.6f}:d=0.03,"
                "aresample=async=1000:first_pts=0"
            )
            cmd += ["-map", "0:v:0", "-map", "0:a:0", "-vf", vf, "-af", audio_filter]
        else:
            cmd += [
                "-f",
                "lavfi",
                "-t",
                f"{output_duration:.6f}",
                "-i",
                "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-map",
                "0:v:0",
                "-map",
                "1:a:0",
                "-vf",
                vf,
                "-af",
                "aresample=async=1000:first_pts=0,asetpts=PTS-STARTPTS",
            ]
        cmd += [
            "-t",
            f"{output_duration:.6f}",
            *self.video_args(),
            *self.audio_args(),
            "-shortest",
            "-avoid_negative_ts",
            "make_zero",
            "-movflags",
            "+faststart",
            str(out),
        ]
        try:
            self.run_ffmpeg(cmd, stage=f"生成智能镜头 {index}")
        except Exception as exc:
            self.mark_bad_asset(source, str(exc).splitlines()[-1])
            raise
        return out

    def build_smart_shots(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        voice_duration: float,
        chapter_dir: Path,
        pool: list[Path],
    ):
        metadata_by_path = {asset.path.resolve(): asset for asset in chapter.assets}
        assets = [metadata_by_path.get(path.resolve()) or self.media_cache.get(path) for path in pool]
        assets = [asset for asset in assets if asset.can_randomize and asset.duration >= MIN_VALID_ASSET_SECONDS and self.asset_is_available(asset.path)]
        result = select_best_duration_combination(assets, voice_duration, self.rng)
        if result.fallback_required:
            raise RuntimeError(result.warning or "智能时长匹配没有找到可用组合")

        result = quantize_timeline_to_frames(result, self.options.fps)
        if result.min_speed < 0.90 - 1e-6:
            raise RuntimeError(f"帧对齐后最低速度为 {result.min_speed:.3f}，低于 0.90")
        return self.render_match_result(chapter, rule, voice_duration, chapter_dir, result)

    def render_match_result(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        voice_duration: float,
        chapter_dir: Path,
        result: MatchResult,
    ):
        shots = []
        keep_audio = not rule.remove_original_audio
        for index, item in enumerate(result.items, start=1):
            shots.append(self.make_smart_segment(item, index, chapter_dir, keep_audio))
            action = " / 去尾" if item.trimmed else ""
            if abs(item.playback_speed - 1.0) > 0.001:
                action += f" / 画面 {item.playback_speed:.3f} 倍"
            self.log(
                f"  画面 {index}：{item.asset.path.name} / "
                f"原始 {item.source_duration:.3f} 秒 → 输出 {item.output_duration:.3f} 秒{action}"
            )

        difference = voice_duration - result.original_total
        self.log(f"章节：{chapter.folder.name}")
        self.log(f"配音时长：{voice_duration:.3f} 秒")
        self.log(f"选择素材：{len(result.items)} 条")
        self.log("素材原始时长：" + " + ".join(f"{item.asset.duration:.3f}" for item in result.items) + " 秒")
        self.log(f"组合原始总时长：{result.original_total:.3f} 秒")
        self.log(f"原始尾差：{difference:+.3f} 秒")
        self.log(f"处理方式：{result.method}")
        self.log(f"最终速度范围：{result.min_speed:.3f}～{result.max_speed:.3f}")
        self.log(f"重选次数：{result.retry_count}")
        self.log(f"最终画面时长：{result.final_total:.3f} 秒")
        return shots, result.final_total, result

    def build_legacy_fill_shots(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        voice_duration: float,
        chapter_dir: Path,
        pool: list[Path],
    ):
        remaining = float(voice_duration)
        shots = []
        keep_audio = not rule.remove_original_audio
        index = 1
        state = {}
        while remaining > 0.05 and index <= MAX_LEGACY_SEGMENTS:
            self.check_cancelled()
            source = self.next_source(pool, state)
            metadata = self.media_cache.get(source)
            source_duration = metadata.duration if not metadata.is_image else remaining
            source_duration = source_duration if source_duration > 0 else remaining
            target = min(remaining, source_duration)
            prefer_tail_cut = source_duration > target + 0.2
            shots.append(self.make_segment(source, target, index, chapter_dir, keep_audio, prefer_tail_cut))
            self.log(f"  画面 {index}：{source.name} / {target:.2f} 秒" + (" / 去尾" if prefer_tail_cut else ""))
            remaining -= target
            index += 1
        if remaining > 0.05:
            raise RuntimeError(
                f"章节“{chapter.folder.name}”需要超过 {MAX_LEGACY_SEGMENTS} 个镜头才能补齐，"
                "已停止防止死循环，请增加较长素材。"
            )
        return shots, voice_duration, None

    def build_shots(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        voice_duration: float,
        chapter_dir: Path,
        planned_match: MatchResult | None = None,
        planned_sources: tuple[Path, ...] = tuple(),
    ):
        mode = normalize_mode(rule.mode)
        pool = self.usable_pool(chapter.videos, 100)
        valid_pool = []
        for source in pool:
            if not self.asset_is_available(source):
                continue
            metadata = self.media_cache.get(source)
            if metadata.can_randomize and metadata.duration > 0:
                valid_pool.append(source)
            else:
                self.log(f"跳过无效素材：{source.name} / {metadata.probe_error or '时长为 0'}")
        pool = valid_pool
        if not pool:
            raise RuntimeError(f"章节没有可用视频素材：{chapter.folder.name}")
        shots = []
        keep_audio = not rule.remove_original_audio

        if mode == MODE_FIXED:
            state = {}
            total = 0.0
            fixed_sequence = list(planned_sources) if planned_sources else []
            target_count = len(fixed_sequence) if fixed_sequence else max(1, int(rule.pick_count))
            for index in range(1, target_count + 1):
                source = fixed_sequence[index - 1] if fixed_sequence else self.next_source(pool, state)
                if not self.asset_is_available(source):
                    raise RuntimeError(f"已分配的固定素材不可用：{source.name}")
                duration = self.media_cache.duration(source) if source.suffix.lower() not in IMAGE_EXTS else 6.0
                duration = duration if duration > 0 else 6.0
                shots.append(self.make_segment(source, duration, index, chapter_dir, keep_audio, True))
                total += duration
                self.log(f"  完整素材 {index}：{source.name} / {duration:.2f} 秒")
            return shots, total, None

        if planned_match is not None:
            return self.render_match_result(
                chapter,
                rule,
                voice_duration,
                chapter_dir,
                planned_match,
            )

        if rule.smart_duration_matching:
            try:
                return self.build_smart_shots(chapter, rule, voice_duration, chapter_dir, pool)
            except Exception as exc:
                self.log(f"智能时长匹配警告：{chapter.folder.name} / {exc}")
                self.log("已回退旧的顺序补画面逻辑，本次可能出现较短的尾部镜头。")
        return self.build_legacy_fill_shots(chapter, rule, voice_duration, chapter_dir, pool)

    def concat_clips(self, clips: list[Path], out: Path, temp_dir: Path, name: str):
        self.check_cancelled()
        if not clips:
            raise RuntimeError(f"没有可拼接的片段：{name}")
        if len(clips) == 1:
            shutil.copy2(clips[0], out)
            return
        concat_file = temp_dir / f"{name}.txt"
        write_concat_file(concat_file, clips)
        stable_cmd = [
            self.ffmpeg,
            "-y",
            "-fflags",
            "+genpts",
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(concat_file),
            "-map",
            "0:v:0",
            "-map",
            "0:a:0?",
            "-vf",
            f"setpts=PTS-STARTPTS,fps={self.options.fps},format=yuv420p",
            "-af",
            "aresample=async=1000:first_pts=0,asetpts=PTS-STARTPTS",
            *self.video_args(),
            *self.audio_args(),
            "-shortest",
            "-avoid_negative_ts",
            "make_zero",
            "-muxdelay",
            "0",
            "-muxpreload",
            "0",
            "-movflags",
            "+faststart",
            str(out),
        ]
        self.run_ffmpeg(stable_cmd, stage=f"拼接 {name}")

    def build_chapter(
        self,
        chapter: Chapter,
        rule: ChapterRule,
        index: int,
        temp_dir: Path,
        chapter_plan: ChapterRenderPlan | None = None,
        version_index: int = 1,
    ):
        self.check_cancelled()
        mode = normalize_mode(rule.mode)
        if chapter_plan is not None:
            voice = chapter_plan.voice
            voice_duration = chapter_plan.voice_duration
        else:
            valid_audios = [
                audio for audio in chapter.audios
                if self.asset_is_available(audio) and self.media_cache.duration(audio) > 0
            ]
            voice = (
                self.select_balanced_audio(chapter, valid_audios, version_index, index)
                if mode == MODE_FILL and valid_audios
                else None
            )
            voice_duration = self.media_cache.duration(voice) if voice else 0.0
        if mode == MODE_FILL and not voice:
            self.log(f"章节缺少有效配音，自动按无配音固定素材数处理：{chapter.folder.name}")
            mode = MODE_FIXED
            rule = ChapterRule(
                mode=MODE_FIXED,
                distribution_mode=rule.distribution_mode,
                pick_count=max(1, int(rule.pick_count)),
                material_usage_rate=100,
                remove_original_audio=rule.remove_original_audio,
                smart_duration_matching=rule.smart_duration_matching,
                diversity_enabled=rule.diversity_enabled,
                max_asset_usage=rule.max_asset_usage,
                prefer_unused=True,
                max_overlap=rule.max_overlap,
                min_difference=rule.min_difference,
                retry_count=rule.retry_count,
                auto_relax_usage=rule.auto_relax_usage,
            )

        chapter_dir = temp_dir / f"chapter_{index:02d}"
        chapter_dir.mkdir(parents=True, exist_ok=True)
        shots, visual_duration, smart_result = self.build_shots(
            chapter,
            rule,
            voice_duration,
            chapter_dir,
            planned_match=chapter_plan.match_result if chapter_plan else None,
            planned_sources=chapter_plan.fixed_sources if chapter_plan else tuple(),
        )
        visual_concat = chapter_dir / "visual_concat.mp4"
        self.concat_clips(shots, visual_concat, chapter_dir, "visuals")
        chapter_clip = temp_dir / f"chapter_{index:02d}.mp4"
        duration = voice_duration if voice else visual_duration
        self.log(f"章节 {index}：{chapter.folder.name} / {duration:.2f} 秒")

        if not voice:
            shutil.copy2(visual_concat, chapter_clip)
            return chapter_clip

        if rule.remove_original_audio:
            audio_filter = f"[1:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,aresample=async=1:first_pts=0[a]"
        else:
            audio_filter = (
                f"[0:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,volume=0.45[orig];"
                f"[1:a]atrim=duration={duration:.3f},asetpts=PTS-STARTPTS,volume=1.0[voice];"
                "[voice][orig]amix=inputs=2:duration=first:dropout_transition=0,aresample=async=1:first_pts=0[a]"
            )
        try:
            self.run_ffmpeg(
                [
                    self.ffmpeg,
                    "-y",
                    "-fflags",
                    "+genpts",
                    "-i",
                    str(visual_concat),
                    "-i",
                    str(voice),
                    "-t",
                    f"{duration:.3f}",
                    "-filter_complex",
                    audio_filter,
                    "-map",
                    "0:v:0",
                    "-map",
                    "[a]",
                    "-c:v",
                    "copy",
                    *self.audio_args(),
                    "-shortest",
                    "-avoid_negative_ts",
                    "make_zero",
                    "-movflags",
                    "+faststart",
                    str(chapter_clip),
                ],
                stage=f"合成章节音频：{chapter.folder.name}",
            )
        except Exception as exc:
            self.mark_bad_asset(voice, str(exc).splitlines()[-1])
            raise
        if smart_result is not None:
            actual_duration = probe_duration(self.ffprobe, chapter_clip)
            allowed_error = 1 / max(1, self.options.fps) + 0.025
            duration_error = abs(actual_duration - duration)
            if actual_duration <= 0:
                raise RuntimeError(f"无法验证章节输出时长：{chapter.folder.name}")
            if duration_error > allowed_error:
                raise RuntimeError(
                    f"章节输出时长误差 {duration_error:.3f} 秒超过 1 帧："
                    f"目标 {duration:.3f} / 实际 {actual_duration:.3f}"
                )
            self.log(f"时长验证：目标 {duration:.3f} 秒 / 实际 {actual_duration:.3f} 秒 / 误差 {duration_error:.3f} 秒")
        return chapter_clip

    def add_bgm(self, source: Path, bgm: Path, output: Path, delay_seconds: float):
        delay_ms = max(0, int(delay_seconds * 1000))
        bgm_filter = f"[1:a]volume={self.bgm_volume}"
        if delay_ms:
            bgm_filter += f",adelay={delay_ms}:all=1"
        bgm_filter += "[bgm];[0:a][bgm]amix=inputs=2:duration=first:dropout_transition=0[a]"
        self.run_ffmpeg(
            [
                self.ffmpeg,
                "-y",
                "-fflags",
                "+genpts",
                "-i",
                str(source),
                "-stream_loop",
                "-1",
                "-i",
                str(bgm),
                "-filter_complex",
                bgm_filter,
                "-map",
                "0:v:0",
                "-map",
                "[a]",
                "-c:v",
                "copy",
                *self.audio_args(),
                "-shortest",
                "-avoid_negative_ts",
                "make_zero",
                "-movflags",
                "+faststart",
                str(output),
            ],
            stage="合成背景音乐",
        )

    def render_version(
        self,
        project: Project,
        rules: dict[str, ChapterRule],
        version_index: int,
        locked_bgm: Path | None,
        prepared: PreparedVersion | None = None,
    ):
        self.check_cancelled()
        ensure_writable_directory(self.output_dir)
        ensure_free_space(self.output_dir, MIN_FREE_BYTES)
        cleanup_stale_temp_dirs(self.output_dir, prefix=".mix_tmp_", older_than_hours=24)
        output = self.output_dir / f"{project.root.name}_version_{version_index:03d}.mp4"
        partial_output = self.output_dir / f".mix_tmp_{project.root.name}_{version_index:03d}.mp4"
        partial_output.unlink(missing_ok=True)
        expected_duration = 0.0
        try:
            with tempfile.TemporaryDirectory(
                prefix="mx_",
                dir=str(self.temp_root) if self.temp_root else None,
            ) as temp_name:
                temp_dir = Path(temp_name)
                chapter_clips = []
                for index, chapter in enumerate(project.chapters, start=1):
                    self.check_cancelled()
                    self.log(f"正在处理章节 {index}/{len(project.chapters)}：{chapter.folder.name}")
                    rule = rules.get(chapter.folder.name, ChapterRule())
                    chapter_plan = prepared.chapter_plans.get(chapter.folder.name) if prepared else None
                    clip = self.build_chapter(chapter, rule, index, temp_dir, chapter_plan, version_index)
                    chapter_clips.append(clip)
                    expected_duration += max(0.0, probe_duration(self.ffprobe, clip))
                no_bgm = temp_dir / "no_bgm.mp4"
                self.concat_clips(chapter_clips, no_bgm, temp_dir, "chapters")
                if project.bgms:
                    bgm_delay = sum(probe_duration(self.ffprobe, clip) for clip in chapter_clips[: self.bgm_start_chapter - 1])
                    available_bgms = [item for item in project.bgms if self.asset_is_available(item)]
                    bgm = locked_bgm if locked_bgm and self.asset_is_available(locked_bgm) else (self.rng.choice(available_bgms) if available_bgms else None)
                    if bgm:
                        try:
                            self.add_bgm(no_bgm, bgm, partial_output, bgm_delay)
                        except Exception as exc:
                            self.mark_bad_asset(bgm, str(exc).splitlines()[-1])
                            self.log(f"BGM 合成失败，已保底输出无 BGM 成片：{exc}")
                            shutil.copy2(no_bgm, partial_output)
                    else:
                        shutil.copy2(no_bgm, partial_output)
                else:
                    shutil.copy2(no_bgm, partial_output)

            actual_duration = validate_media_file(self.ffprobe, partial_output)
            if expected_duration > 0 and actual_duration < expected_duration * 0.80:
                raise RuntimeError(
                    f"最终视频时长异常：预计约 {expected_duration:.2f} 秒，实际 {actual_duration:.2f} 秒。"
                )
            if output.exists():
                try:
                    output.unlink()
                except Exception as exc:
                    raise RuntimeError(f"旧输出文件正在被占用，无法覆盖：{output.name}\n{exc}") from exc
            os.replace(partial_output, output)
            if output.stat().st_size < MIN_OUTPUT_FILE_BYTES:
                raise RuntimeError(f"最终视频文件过小：{output}")
            self.log(f"最终校验通过：{output.name} / {actual_duration:.2f} 秒")
            return output
        except Exception:
            partial_output.unlink(missing_ok=True)
            raise


class App(ctk.CTk if ctk else tk.Tk):
    def __init__(self):
        super().__init__()
        if ctk:
            ctk.set_appearance_mode("light")
            ctk.set_default_color_theme("blue")
        self.title(APP_TITLE)
        self.geometry("1460x900")
        self.minsize(1220, 760)
        self.configure(bg=UI_BG if not ctk else None, fg_color=UI_BG if ctk else None)
        self.config_data = load_config()
        self.project = None
        self.rules = {}
        self.selected_chapter = None
        self.worker = None
        self.scan_worker = None
        self.media_cache = None
        self.cancel_event = threading.Event()
        self.log_queue = queue.Queue()
        self.chapter_buttons = {}
        self.chapter_name_tooltip = None
        self.pending_material_project_path = ""
        self.material_tasks = BackgroundTaskQueue(
            None,
            workers=min(2, max(1, int(self.config_data.get("material_workers", 2)))),
            detail_log_file=Path(__file__).with_name("material_task_details.log"),
        )
        self.app_pages = {}
        self.nav_buttons = {}
        self.init_export_setting_vars()
        self.build_ui()
        self.protocol("WM_DELETE_WINDOW", self.close_app)
        self.after(120, self.flush_logs)
        if self.input_var.get():
            self.after(200, self.scan)

    def frame(self, parent, color=UI_CARD, radius=24):
        return ctk.CTkFrame(parent, fg_color=color, corner_radius=radius) if ctk else tk.Frame(parent, bg=color)

    def label(self, parent, text="", size=13, bold=False, color=UI_TEXT, **kwargs):
        font = ("Microsoft YaHei UI", size, "bold" if bold else "normal")
        return ctk.CTkLabel(parent, text=text, font=font, text_color=color, **kwargs)

    def button(self, parent, text, command, primary=False, width=120):
        return ctk.CTkButton(
            parent,
            text=text,
            command=command,
            width=width,
            height=44,
            corner_radius=16,
            fg_color=UI_ACCENT if primary else "#FFFFFF",
            hover_color=UI_ACCENT_DARK if primary else "#EDEDF2",
            text_color="#FFFFFF" if primary else UI_TEXT,
            font=("Microsoft YaHei UI", 14, "bold" if primary else "normal"),
        )

    def entry(self, parent, var, **kwargs):
        return ctk.CTkEntry(parent, textvariable=var, height=38, corner_radius=12, border_width=0, fg_color=UI_SOFT, **kwargs)

    def init_export_setting_vars(self):
        """Initialize project-wide export settings once.

        These values apply to the whole project and must not be recreated for
        every chapter page, otherwise switching chapters makes them look like
        chapter-specific settings.
        """
        self.versions_var = tk.IntVar(value=int(self.config_data.get("versions", 5)))
        self.width_var = tk.IntVar(value=int(self.config_data.get("width", DEFAULT_WIDTH)))
        self.height_var = tk.IntVar(value=int(self.config_data.get("height", DEFAULT_HEIGHT)))
        current_size = (self.width_var.get(), self.height_var.get())
        current_aspect = next(
            (name for name, size in ASPECT_RATIOS.items() if size == current_size),
            next(iter(ASPECT_RATIOS)),
        )
        self.width_var.set(ASPECT_RATIOS[current_aspect][0])
        self.height_var.set(ASPECT_RATIOS[current_aspect][1])
        self.aspect_ratio_var = tk.StringVar(value=current_aspect)
        self.fps_var = tk.IntVar(value=int(self.config_data.get("fps", DEFAULT_FPS)))
        self.crf_var = tk.IntVar(value=min(int(self.config_data.get("crf", DEFAULT_CRF)), DEFAULT_CRF))
        seed_value = self.config_data.get("random_seed")
        self.seed_var = tk.StringVar(value="" if seed_value is None else str(seed_value))
        self.versions_var.trace_add("write", lambda *_args: self.refresh_smart_diversity_preview())

    def build_ui(self):
        navigation = self.frame(self, UI_BG, 0)
        navigation.pack(fill="x", padx=(28, 16), pady=(14, 0))
        self.label(navigation, "工作台", 15, True).pack(side="left", padx=(0, 18))
        for key, text in (
            ("batch", "批量混剪"),
            ("material", "素材处理工作台"),
            ("tasks", "任务记录"),
        ):
            button = ctk.CTkButton(
                navigation,
                text=text,
                command=lambda page=key: self.show_app_page(page),
                width=138 if key == "material" else 104,
                height=38,
                corner_radius=13,
                fg_color=UI_ACCENT if key == "batch" else "#FFFFFF",
                hover_color=UI_SELECTED,
                text_color="#FFFFFF" if key == "batch" else UI_TEXT,
                font=("Microsoft YaHei UI", 13, "bold"),
            )
            button.pack(side="left", padx=4)
            self.nav_buttons[key] = button
        self.page_host = self.frame(self, UI_BG, 0)
        self.page_host.pack(fill="both", expand=True)
        root = ctk.CTkScrollableFrame(
            self.page_host,
            fg_color=UI_BG,
            corner_radius=0,
            border_width=0,
            orientation="vertical",
            scrollbar_button_color="#A8A8AE",
            scrollbar_button_hover_color=UI_MUTED,
        )
        root.pack(fill="both", expand=True)
        self.app_pages["batch"] = root
        self.page_scroll = root
        top = self.frame(root, UI_BG, 0)
        top.pack(fill="x", padx=(28, 16), pady=(24, 20))
        title_box = self.frame(top, UI_BG, 0)
        title_box.pack(side="left")
        self.label(title_box, APP_TITLE, 30, True).pack(anchor="w")
        self.top_status_var = tk.StringVar(value="未同步项目")
        self.label(title_box, textvariable=self.top_status_var, size=12, color=UI_MUTED).pack(anchor="w", pady=(4, 0))
        self.button(top, "导出", self.show_export_view, True, 120).pack(side="right")
        self.button(top, "扫描章节", self.scan, False, 116).pack(side="right", padx=(0, 12))
        self.button(top, "章节总览", self.show_overview, False, 116).pack(side="right", padx=(0, 12))

        workspace = self.frame(root, UI_BG, 0)
        workspace.pack(fill="both", expand=True, padx=(28, 16), pady=(0, 24))
        workspace.configure(height=WORKSPACE_MIN_HEIGHT)
        workspace.pack_propagate(False)
        self.workspace = workspace
        self.left = self.frame(workspace, UI_CARD, 24)
        self.left.pack(side="left", fill="y", padx=(0, 20))
        self.left.configure(width=380)
        self.left.pack_propagate(False)
        self.main = self.frame(workspace, UI_CARD, 24)
        self.main.pack(side="left", fill="both", expand=True)
        self.build_left()
        self.build_main()
        self.app_pages["material"] = MaterialWorkbenchPage(self.page_host, self, self.material_tasks)
        self.app_pages["tasks"] = TaskHistoryPage(self.page_host, self.material_tasks)
        self.current_app_page = "batch"
        self.bind("<Configure>", self.on_window_resize, add="+")

    def show_app_page(self, name: str):
        if name not in self.app_pages:
            return
        for key, page in self.app_pages.items():
            if key == name:
                page.pack(fill="both", expand=True)
            else:
                page.pack_forget()
            active = key == name
            self.nav_buttons[key].configure(
                fg_color=UI_ACCENT if active else "#FFFFFF",
                text_color="#FFFFFF" if active else UI_TEXT,
            )
        self.current_app_page = name
        if name == "batch":
            self.after_idle(self.refresh_workspace_height)

    def material_ffmpeg(self):
        return find_ffmpeg(self.config_data.get("ffmpeg_path", ""))

    def material_ffprobe(self):
        return ffprobe_from_ffmpeg(self.material_ffmpeg())

    def save_all_config(self):
        save_config(self.config_data)

    def project_rules_key(self):
        value = str(self.input_var.get()).strip() if hasattr(self, "input_var") else ""
        if not value:
            return ""
        try:
            return str(Path(value).resolve())
        except Exception:
            return value

    def default_chapter_rule(self, chapter=None):
        return ChapterRule(
            mode=MODE_FILL if chapter is None or chapter.audios else MODE_FIXED,
            distribution_mode=DISTRIBUTION_SMART,
            diversity_enabled=True,
            max_asset_usage=max(1, int(self.config_data.get("max_asset_usage_per_batch", MAX_ASSET_USAGE_PER_BATCH))),
            prefer_unused=True,
            max_overlap=max(0.0, min(1.0, float(self.config_data.get("max_duration_weighted_overlap", MAX_DURATION_WEIGHTED_OVERLAP)))),
            min_difference=max(0.0, min(1.0, float(self.config_data.get("min_different_variable_chapter_ratio", MIN_DIFFERENT_VARIABLE_CHAPTER_RATIO)))),
            retry_count=max(1, min(500, int(self.config_data.get("max_diversity_retry_count", MAX_DIVERSITY_RETRY_COUNT)))),
            auto_relax_usage=bool(self.config_data.get("auto_relax_asset_usage_limit", AUTO_RELAX_ASSET_USAGE_LIMIT)),
        )

    def chapter_rule_from_dict(self, data, chapter=None):
        default = self.default_chapter_rule(chapter)
        if not isinstance(data, dict):
            return default
        try:
            distribution_mode = normalize_distribution_mode(
                data.get("distribution_mode", DISTRIBUTION_SMART)
            )
            return ChapterRule(
                mode=normalize_mode(data.get("mode", default.mode)),
                distribution_mode=distribution_mode,
                pick_count=max(1, int(data.get("pick_count", default.pick_count))),
                material_usage_rate=100,
                remove_original_audio=bool(data.get("remove_original_audio", default.remove_original_audio)),
                smart_duration_matching=bool(data.get("smart_duration_matching", default.smart_duration_matching)),
                diversity_enabled=distribution_mode == DISTRIBUTION_SMART,
                max_asset_usage=max(1, int(data.get("max_asset_usage", default.max_asset_usage))),
                prefer_unused=True,
                max_overlap=max(0.0, min(1.0, float(data.get("max_overlap", default.max_overlap)))),
                min_difference=max(0.0, min(1.0, float(data.get("min_difference", default.min_difference)))),
                retry_count=max(1, min(500, int(data.get("retry_count", default.retry_count)))),
                auto_relax_usage=bool(data.get("auto_relax_usage", default.auto_relax_usage)),
            )
        except (TypeError, ValueError):
            return default

    @staticmethod
    def chapter_rule_to_dict(rule):
        distribution_mode = normalize_distribution_mode(rule.distribution_mode)
        return {
            "mode": normalize_mode(rule.mode),
            "distribution_mode": distribution_mode,
            "pick_count": int(rule.pick_count),
            "material_usage_rate": 100,
            "remove_original_audio": bool(rule.remove_original_audio),
            "smart_duration_matching": bool(rule.smart_duration_matching),
            "diversity_enabled": distribution_mode == DISTRIBUTION_SMART,
            "max_asset_usage": int(rule.max_asset_usage),
            "prefer_unused": True,
            "max_overlap": float(rule.max_overlap),
            "min_difference": float(rule.min_difference),
            "retry_count": int(rule.retry_count),
            "auto_relax_usage": bool(rule.auto_relax_usage),
        }

    def persist_chapter_rules(self):
        key = self.project_rules_key()
        if not key:
            return
        projects = self.config_data.setdefault("chapter_rules_by_project", {})
        projects[key] = {name: self.chapter_rule_to_dict(rule) for name, rule in self.rules.items()}
        self.save_all_config()

    def persist_export_settings(self):
        """Save project-wide export settings. Chapter settings are saved separately."""
        required = (
            "versions_var",
            "width_var",
            "height_var",
            "fps_var",
            "crf_var",
            "seed_var",
        )
        if not all(hasattr(self, name) for name in required):
            return False
        try:
            seed_text = str(self.seed_var.get()).strip()
            random_seed = None if not seed_text else int(seed_text)
            self.config_data.update({
                "versions": max(1, int(self.versions_var.get())),
                "width": int(self.width_var.get()),
                "height": int(self.height_var.get()),
                "fps": max(1, int(self.fps_var.get())),
                "crf": max(0, min(51, int(self.crf_var.get()))),
                "random_seed": random_seed,
            })
        except (ValueError, TypeError, tk.TclError):
            return False
        self.save_all_config()
        return True

    def refresh_batch_after_material_import(self, chapter_dir: Path):
        if not hasattr(self, "input_var"):
            return
        project_root = Path(self.input_var.get().strip()) if self.input_var.get().strip() else None
        try:
            if project_root and project_root.exists() and project_root.resolve() in Path(chapter_dir).resolve().parents:
                self.after(100, self.scan)
        except Exception:
            pass

    def close_app(self):
        self.save_selected_rule()
        self.persist_export_settings()
        if self.worker and self.worker.is_alive():
            self.cancel_event.set()
            self.log("正在关闭工具：已请求终止当前导出进程。")
            deadline = time.monotonic() + 2.5
            while self.worker.is_alive() and time.monotonic() < deadline:
                try:
                    self.update()
                except Exception:
                    break
                time.sleep(0.05)
        material_page = self.app_pages.get("material")
        if material_page and hasattr(material_page, "shutdown"):
            material_page.shutdown()
        self.material_tasks.shutdown()
        self.destroy()

    def on_window_resize(self, event):
        if event.widget is not self or not hasattr(self, "workspace"):
            return
        self.after_idle(self.refresh_workspace_height)

    def refresh_workspace_height(self):
        if not hasattr(self, "workspace"):
            return
        target_height = max(
            WORKSPACE_MIN_HEIGHT,
            self.winfo_height() - PAGE_CHROME_HEIGHT,
            self.left.winfo_reqheight(),
            self.main.winfo_reqheight(),
        )
        if int(float(self.workspace.cget("height"))) != target_height:
            self.workspace.configure(height=target_height)

    def build_left(self):
        self.label(self.left, "项目与音乐", 18, True).pack(anchor="w", padx=24, pady=(24, 6))
        self.label(self.left, "选择工作文件夹后，自动识别章节、配音、视频池和 BGM。", 12, False, UI_MUTED, wraplength=310, justify="left").pack(anchor="w", padx=24)
        self.input_var = tk.StringVar(value=self.config_data.get("input_dir", ""))
        self.label(self.left, "项目工作文件夹", 12, True).pack(anchor="w", padx=24, pady=(22, 8))
        self.entry(self.left, self.input_var).pack(fill="x", padx=24)
        self.button(self.left, "选择并同步项目", self.pick_input, True, 320).pack(fill="x", padx=24, pady=(12, 18))
        self.bgm_status_var = tk.StringVar(value="未同步 BGM")
        self.label(self.left, textvariable=self.bgm_status_var, size=12, color="#087443").pack(fill="x", padx=24)
        stats = self.frame(self.left, UI_SOFT, 18)
        stats.pack(fill="x", padx=24, pady=(16, 24))
        self.project_overview_var = tk.StringVar(value="章节 0 个\n配音 0 条\n视频 0 个")
        self.label(stats, textvariable=self.project_overview_var, size=13, justify="left").pack(anchor="w", padx=16, pady=14)

        self.label(self.left, "背景音乐策略", 16, True).pack(anchor="w", padx=24, pady=(0, 8))
        self.bgm_same_var = tk.BooleanVar(value=bool(self.config_data.get("bgm_loop", True)))
        ctk.CTkRadioButton(self.left, text="整批使用同一首 BGM", variable=self.bgm_same_var, value=True, fg_color=UI_ACCENT, text_color=UI_TEXT).pack(anchor="w", padx=24, pady=6)
        ctk.CTkRadioButton(self.left, text="每条作品重新随机 BGM", variable=self.bgm_same_var, value=False, fg_color=UI_ACCENT, text_color=UI_TEXT).pack(anchor="w", padx=24, pady=6)
        self.bgm_volume_var = tk.IntVar(value=int(float(self.config_data.get("bgm_volume", 0.18)) * 100))
        self.label(self.left, "BGM 音量", 12, True).pack(anchor="w", padx=24, pady=(18, 6))
        row = self.frame(self.left, UI_CARD, 0)
        row.pack(fill="x", padx=24)
        ctk.CTkSlider(row, from_=0, to=100, variable=self.bgm_volume_var, progress_color=UI_ACCENT, button_color=UI_ACCENT).pack(side="left", fill="x", expand=True)
        self.entry(row, self.bgm_volume_var, width=58).pack(side="left", padx=(12, 0))
        self.bgm_start_var = tk.IntVar(value=int(self.config_data.get("bgm_start_chapter", 1)))
        self.label(self.left, "BGM 从第几章进入", 12, True).pack(anchor="w", padx=24, pady=(18, 6))
        self.entry(self.left, self.bgm_start_var).pack(fill="x", padx=24)
        self.output_var = tk.StringVar(value=self.config_data.get("output_dir", str(Path(__file__).with_name("mixed_outputs"))))
        self.label(self.left, "输出文件夹", 16, True).pack(anchor="w", padx=24, pady=(24, 8))
        self.entry(self.left, self.output_var).pack(fill="x", padx=24)
        self.button(self.left, "选择输出位置", self.pick_output, False, 320).pack(fill="x", padx=24, pady=(12, 0))

    def build_main(self):
        summary = self.frame(self.main, UI_SOFT, 20)
        summary.pack(fill="x", padx=22, pady=(22, 14))
        self.total_var = tk.StringVar(value="预计可生成 0 个作品")
        self.label(summary, textvariable=self.total_var, size=18, bold=True).pack(side="left", padx=18, pady=14)
        self.label(summary, "只保留两种章节模式，参数会严格参与导出。", 12, False, UI_MUTED).pack(side="right", padx=18)
        self.build_global_export_settings(self.main)
        body = self.frame(self.main, UI_CARD, 0)
        body.pack(fill="both", expand=True, padx=22, pady=(0, 22))

        # 批量混剪主体保持左侧“项目与音乐”不变，仅重新分配主区域：
        # 章节列表 : 章节设置 = 2 : 3。结合左侧固定项目栏和页面间距，在常用宽屏下约为 20% : 30% : 50%。
        # 中间章节列表不再使用固定 330px，避免长文件夹名被右侧设置区挤压。
        body.grid_rowconfigure(0, weight=1)
        body.grid_columnconfigure(0, weight=2, minsize=450, uniform="batch_workspace")
        body.grid_columnconfigure(1, weight=3, minsize=650, uniform="batch_workspace")

        self.chapter_panel = self.frame(body, UI_SOFT, 20)
        self.chapter_panel.grid(row=0, column=0, sticky="nsew", padx=(0, 18))
        self.label(self.chapter_panel, "章节列表", 18, True).pack(anchor="w", padx=18, pady=(18, 12))

        # 章节列表同时提供纵向与横向滚动。
        # 卡片排版保持原样；当章节名称或状态文字较长时，可使用底部横向滚动条查看完整内容。
        self.chapter_scroll_host = self.frame(self.chapter_panel, "transparent", 0)
        self.chapter_scroll_host.pack(fill="both", expand=True, padx=12, pady=(0, 12))
        self.chapter_scroll_host.grid_rowconfigure(0, weight=1)
        self.chapter_scroll_host.grid_columnconfigure(0, weight=1)

        self.chapter_canvas = tk.Canvas(
            self.chapter_scroll_host,
            bg=UI_SOFT,
            highlightthickness=0,
            borderwidth=0,
            relief="flat",
        )
        self.chapter_canvas.grid(row=0, column=0, sticky="nsew")
        self.chapter_vscroll = ctk.CTkScrollbar(
            self.chapter_scroll_host,
            orientation="vertical",
            command=self.chapter_canvas.yview,
            width=12,
        )
        self.chapter_vscroll.grid(row=0, column=1, sticky="ns", padx=(5, 0))
        self.chapter_hscroll = ctk.CTkScrollbar(
            self.chapter_scroll_host,
            orientation="horizontal",
            command=self.chapter_canvas.xview,
            height=12,
        )
        self.chapter_hscroll.grid(row=1, column=0, sticky="ew", pady=(7, 0))
        self.chapter_canvas.configure(
            yscrollcommand=self.chapter_vscroll.set,
            xscrollcommand=self.chapter_hscroll.set,
        )

        self.chapter_list = self.frame(self.chapter_canvas, "transparent", 0)
        self.chapter_canvas_window = self.chapter_canvas.create_window(
            (0, 0), window=self.chapter_list, anchor="nw"
        )
        self.chapter_list.bind("<Configure>", self._refresh_chapter_scrollregion)
        self.chapter_canvas.bind("<Configure>", self._resize_chapter_scroll_content)

        self.detail = self.frame(body, UI_CARD, 24)
        self.detail.grid(row=0, column=1, sticky="nsew")
        self.show_chapter_detail()

    def _chapter_requested_width(self):
        """Return the natural width needed by the widest chapter card."""
        if not hasattr(self, "chapter_list"):
            return 1
        widths = []
        for child in self.chapter_list.winfo_children():
            try:
                widths.append(int(child.winfo_reqwidth()))
            except Exception:
                pass
        return max(widths, default=1)

    def _refresh_chapter_scrollregion(self, _event=None):
        if not hasattr(self, "chapter_canvas"):
            return
        try:
            self.chapter_canvas.update_idletasks()
            viewport_width = max(1, int(self.chapter_canvas.winfo_width()))
            content_width = max(viewport_width, self._chapter_requested_width())
            self.chapter_canvas.itemconfigure(self.chapter_canvas_window, width=content_width)
            bbox = self.chapter_canvas.bbox("all")
            if bbox:
                self.chapter_canvas.configure(scrollregion=bbox)
        except Exception:
            pass

    def _resize_chapter_scroll_content(self, event):
        if not hasattr(self, "chapter_canvas"):
            return
        try:
            content_width = max(int(event.width), self._chapter_requested_width())
            self.chapter_canvas.itemconfigure(self.chapter_canvas_window, width=content_width)
            bbox = self.chapter_canvas.bbox("all")
            if bbox:
                self.chapter_canvas.configure(scrollregion=bbox)
        except Exception:
            pass

    def _on_chapter_mousewheel(self, event):
        if not hasattr(self, "chapter_canvas"):
            return
        try:
            delta = int(getattr(event, "delta", 0) or 0)
            if not delta:
                return
            steps = -1 if delta > 0 else 1
            # Shift + 滚轮用于横向查看长章节信息，普通滚轮继续上下浏览章节。
            if int(getattr(event, "state", 0) or 0) & 0x0001:
                self.chapter_canvas.xview_scroll(steps * 3, "units")
            else:
                self.chapter_canvas.yview_scroll(steps * 3, "units")
        except Exception:
            pass

    def _bind_chapter_mousewheel(self, widget):
        try:
            widget.bind("<MouseWheel>", self._on_chapter_mousewheel, add="+")
            for child in widget.winfo_children():
                self._bind_chapter_mousewheel(child)
        except Exception:
            pass

    def build_global_export_settings(self, parent):
        """Render project-wide output settings once above the chapter area."""
        panel = self.frame(parent, UI_SOFT, 20)
        panel.pack(fill="x", padx=22, pady=(0, 14))
        header = self.frame(panel, UI_SOFT, 0)
        header.grid(row=0, column=0, columnspan=4, sticky="ew", padx=18, pady=(14, 2))
        self.label(header, "整体输出设置", 16, True).pack(side="left")
        self.label(header, "对全部章节统一生效", 12, False, "#087443").pack(side="right")

        self.label(panel, "生成条数", 12, True).grid(row=1, column=0, sticky="w", padx=18, pady=(8, 5))
        versions_entry = self.entry(panel, self.versions_var, width=110)
        versions_entry.grid(row=2, column=0, sticky="w", padx=18, pady=(0, 16))

        self.label(panel, "输出画幅", 12, True).grid(row=1, column=1, sticky="w", padx=18, pady=(8, 5))
        ctk.CTkOptionMenu(
            panel,
            values=list(ASPECT_RATIOS),
            variable=self.aspect_ratio_var,
            command=self.on_aspect_ratio_change,
            width=220,
            height=38,
            corner_radius=12,
            fg_color="#FFFFFF",
            button_color="#FFFFFF",
            button_hover_color="#EDEDF2",
            text_color=UI_TEXT,
        ).grid(row=2, column=1, sticky="w", padx=18, pady=(0, 16))

        self.label(panel, "帧率", 12, True).grid(row=1, column=2, sticky="w", padx=18, pady=(8, 5))
        fps_entry = self.entry(panel, self.fps_var, width=110)
        fps_entry.grid(row=2, column=2, sticky="w", padx=18, pady=(0, 16))

        self.label(panel, "CRF 画质", 12, True).grid(row=1, column=3, sticky="w", padx=18, pady=(8, 5))
        crf_entry = self.entry(panel, self.crf_var, width=110)
        crf_entry.grid(row=2, column=3, sticky="w", padx=18, pady=(0, 16))

        for widget in (versions_entry, fps_entry, crf_entry):
            widget.bind("<FocusOut>", lambda _event: self.on_global_export_change())
            widget.bind("<Return>", lambda _event: self.on_global_export_change())
        for column in range(4):
            panel.columnconfigure(column, weight=1)

    def on_global_export_change(self):
        self.persist_export_settings()
        self.refresh_all_smart_limits()
        self.refresh_smart_diversity_preview()

    def pick_input(self):
        value = filedialog.askdirectory(title="选择项目工作文件夹")
        if value:
            self.input_var.set(value)
            self.scan()

    def pick_output(self):
        value = filedialog.askdirectory(title="选择输出文件夹")
        if value:
            self.output_var.set(value)

    def confirm_batch_project_switch(self, candidate: Path) -> bool:
        result = {"confirmed": False}
        dialog = ctk.CTkToplevel(self)
        dialog.title("切换批量混剪项目")
        dialog.geometry("520x250")
        dialog.resizable(False, False)
        dialog.transient(self)
        dialog.grab_set()
        self.label(dialog, "切换批量混剪项目", 20, True).pack(
            anchor="w", padx=28, pady=(26, 10)
        )
        self.label(
            dialog,
            "批量混剪工作台已经加载其他项目，是否切换到新项目？\n\n"
            f"{candidate}",
            12,
            False,
            UI_MUTED,
            wraplength=455,
            justify="left",
        ).pack(anchor="w", padx=28)
        actions = self.frame(dialog, UI_CARD, 0)
        actions.pack(side="bottom", fill="x", padx=28, pady=24)

        def close(confirmed=False):
            result["confirmed"] = bool(confirmed)
            dialog.grab_release()
            dialog.destroy()

        self.button(actions, "取消", lambda: close(False), False, 112).pack(side="right")
        self.button(actions, "切换项目", lambda: close(True), True, 112).pack(
            side="right", padx=(0, 10)
        )
        dialog.protocol("WM_DELETE_WINDOW", lambda: close(False))
        dialog.update_idletasks()
        x = self.winfo_rootx() + max(0, (self.winfo_width() - dialog.winfo_width()) // 2)
        y = self.winfo_rooty() + max(0, (self.winfo_height() - dialog.winfo_height()) // 2)
        dialog.geometry(f"+{x}+{y}")
        self.wait_window(dialog)
        return result["confirmed"]

    def open_batch_mix_project(self, project_path, auto_scan=True):
        """素材工作台向批量混剪传递项目的唯一入口。"""
        try:
            candidate = Path(project_path).expanduser().resolve()
            if not candidate.is_dir():
                messagebox.showwarning("发送到批量混剪", f"当前项目目录不存在：\n{candidate}")
                return False
            if self.scan_worker and self.scan_worker.is_alive():
                messagebox.showwarning("发送到批量混剪", "批量混剪正在扫描其他项目，请稍候再试。")
                return False
            preview = scan_project(candidate)
            if not preview.chapters:
                messagebox.showwarning(
                    "发送到批量混剪",
                    "当前项目目录中没有检测到可用的章节文件夹。",
                )
                self.log(f"素材工作台项目未发送：没有检测到章节文件夹：{candidate}")
                return False
            current_root = Path(self.project.root).resolve() if self.project else None
            if current_root and current_root != candidate:
                if not self.confirm_batch_project_switch(candidate):
                    return False
            self.pending_material_project_path = str(candidate)
            self.input_var.set(str(candidate))
            self.config_data["input_dir"] = str(candidate)
            self.save_all_config()
            self.show_app_page("batch")
            self.log(f"已从素材处理工作台接收项目路径：{candidate}")
            if auto_scan:
                self.scan()
            return True
        except Exception as exc:
            self.log(f"接收素材工作台项目失败：{exc}")
            messagebox.showwarning("发送到批量混剪", f"项目发送失败：{exc}")
            return False

    def scan(self):
        root = Path(self.input_var.get().strip())
        if not root.exists():
            self.log("请先选择项目工作文件夹。")
            return
        if self.scan_worker and self.scan_worker.is_alive():
            self.log("素材信息正在扫描，请稍候。")
            return
        ffmpeg = find_ffmpeg("")
        ffprobe = ffprobe_from_ffmpeg(ffmpeg)
        self.top_status_var.set("正在扫描素材信息…")
        self.log("正在扫描章节并读取素材时长、帧率、分辨率和音频流…")
        self.scan_worker = threading.Thread(target=self.scan_in_background, args=(root, ffprobe), daemon=True)
        self.scan_worker.start()

    def scan_in_background(self, root: Path, ffprobe: str):
        try:
            media_cache = MediaProbeCache(ffprobe, self.log)
            project = scan_project(root, media_cache)
            self.after(0, self.finish_scan, project, media_cache, None)
        except Exception as exc:
            self.after(0, self.finish_scan, None, None, str(exc))

    def finish_scan(self, project, media_cache, error):
        if error:
            self.log(f"扫描失败：{error}")
            self.top_status_var.set("扫描失败，请查看日志")
            self.pending_material_project_path = ""
            return
        self.project = project
        self.media_cache = media_cache
        project_key = self.project_rules_key()
        saved_projects = self.config_data.get("chapter_rules_by_project", {})
        saved_rules = saved_projects.get(project_key, {}) if isinstance(saved_projects, dict) else {}
        self.rules = {
            c.folder.name: self.chapter_rule_from_dict(saved_rules.get(c.folder.name), c)
            for c in self.project.chapters
        }
        self.selected_chapter = self.project.chapters[0] if self.project.chapters else None
        self.refresh_all()
        self.log(f"扫描完成：章节 {len(self.project.chapters)} 个，BGM {len(self.project.bgms)} 条。")
        if self.pending_material_project_path:
            try:
                received_path = str(Path(self.project.root).resolve())
            except Exception:
                received_path = str(self.project.root)
            if received_path == self.pending_material_project_path:
                chapter_count = len(self.project.chapters)
                feedback = (
                    "已从素材处理工作台接收项目。\n"
                    f"项目路径：{received_path}\n"
                    f"识别章节：{chapter_count}个。\n"
                    "请检查素材和生成设置后开始混剪。"
                )
                self.top_status_var.set(feedback)
                self.log(feedback)
                material_page = self.app_pages.get("material")
                callback = getattr(material_page, "on_batch_mix_project_received", None)
                if callable(callback):
                    callback(Path(received_path), chapter_count)
            self.pending_material_project_path = ""

    @staticmethod
    def ellipsize_text(text: str, font, max_width: int):
        """Keep the original value intact while fitting its UI label to one line."""
        if font.measure(text) <= max_width:
            return text
        ellipsis = "…"
        available_width = max_width - font.measure(ellipsis)
        end = len(text)
        while end > 0 and font.measure(text[:end]) > available_width:
            end -= 1
        return text[:end] + ellipsis

    def show_chapter_name_tooltip(self, event, chapter_name: str):
        self.hide_chapter_name_tooltip()
        tooltip = tk.Toplevel(self)
        tooltip.wm_overrideredirect(True)
        tooltip.wm_geometry(f"+{event.x_root + 12}+{event.y_root + 14}")
        tk.Label(
            tooltip,
            text=chapter_name,
            bg="#FFFFFF",
            fg=UI_TEXT,
            font=("Microsoft YaHei UI", 10),
            relief="solid",
            borderwidth=1,
            padx=8,
            pady=5,
        ).pack()
        self.chapter_name_tooltip = tooltip

    def hide_chapter_name_tooltip(self, _event=None):
        tooltip = self.chapter_name_tooltip
        if tooltip is not None:
            tooltip.destroy()
            self.chapter_name_tooltip = None

    def render_chapter_list(self):
        self.hide_chapter_name_tooltip()
        for child in self.chapter_list.winfo_children():
            child.destroy()
        self.chapter_buttons = {}
        if not self.project or not self.project.chapters:
            self.label(self.chapter_list, "同步项目后显示章节", 12, False, UI_MUTED).pack(anchor="w", padx=10, pady=10)
            return
        chapter_font = ctk.CTkFont(family="Microsoft YaHei UI", size=12, weight="bold")
        for index, chapter in enumerate(self.project.chapters):
            rule = self.rules.get(chapter.folder.name, ChapterRule())
            active = self.selected_chapter and self.selected_chapter.folder.name == chapter.folder.name
            strategy, _strategy_detail = self.duration_strategy_preview(chapter, rule)
            # 保留现有三行章节卡片排版，只取消名称提前截断；超长内容交给底部横向滚动查看。
            display_name = chapter.folder.name
            text = (
                f"{display_name}\n"
                f"视频 {len(chapter.videos)} / 配音 {len(chapter.audios)} / 组合 {format_count(self.chapter_count(chapter))}\n"
                f"{normalize_mode(rule.mode)}｜{normalize_distribution_mode(rule.distribution_mode)}｜时长：{strategy}"
            )
            card = self.frame(self.chapter_list, "transparent", 0)
            card.pack(fill="x", pady=6)
            card.bind("<Button-1>", lambda _event, ch=chapter: self.select_chapter(ch))
            order = ctk.CTkButton(
                card,
                text=f"{index + 1:02d}",
                width=42,
                height=78,
                corner_radius=14,
                fg_color=UI_ACCENT if active else "#EDEDF2",
                hover_color=UI_ACCENT_DARK if active else UI_SELECTED,
                text_color="#FFFFFF" if active else UI_TEXT,
                font=("Microsoft YaHei UI", 13, "bold"),
                command=lambda ch=chapter: self.select_chapter(ch),
            )
            order.pack(side="left")
            divider = ctk.CTkFrame(
                card,
                width=1,
                height=58,
                corner_radius=0,
                fg_color="#D8D8DC",
            )
            divider.pack(side="left", padx=8)
            divider.bind("<Button-1>", lambda _event, ch=chapter: self.select_chapter(ch))
            # 按三行文字的实际宽度给卡片内容区足够的自然宽度；
            # 视觉结构不变，超过章节列表视口时通过横向滚动查看。
            text_width = max(
                chapter_font.measure(display_name),
                chapter_font.measure(
                    f"视频 {len(chapter.videos)} / 配音 {len(chapter.audios)} / 组合 {format_count(self.chapter_count(chapter))}"
                ),
                chapter_font.measure(
                    f"{normalize_mode(rule.mode)}｜{normalize_distribution_mode(rule.distribution_mode)}｜时长：{strategy}"
                ),
            )
            btn = ctk.CTkButton(
                card,
                text=text,
                anchor="w",
                width=max(300, int(text_width) + 34),
                height=78,
                corner_radius=16,
                fg_color=UI_SELECTED if active else "#FFFFFF",
                hover_color=UI_SELECTED,
                text_color=UI_TEXT,
                font=chapter_font,
                command=lambda ch=chapter: self.select_chapter(ch),
            )
            btn.pack(side="left", fill="x", expand=True)
            btn._text_label.configure(justify="left")
            btn.bind(
                "<Enter>",
                lambda event, name=chapter.folder.name: self.show_chapter_name_tooltip(event, name),
            )
            btn.bind("<Leave>", self.hide_chapter_name_tooltip)
            self.chapter_buttons[chapter.folder.name] = btn

        # 等卡片完成尺寸计算后刷新双向滚动区域，并让滚轮在卡片上也能继续纵向浏览。
        self.after_idle(self._refresh_chapter_scrollregion)
        self.after_idle(lambda: self._bind_chapter_mousewheel(self.chapter_list))

    def select_chapter(self, chapter):
        self.save_selected_rule()
        self.persist_export_settings()
        self.selected_chapter = chapter
        self.refresh_all(True)

    def clear_detail(self):
        for child in self.detail.winfo_children():
            child.destroy()

    def show_chapter_detail(self):
        self.clear_detail()
        title = self.selected_chapter.folder.name if self.selected_chapter else "选择一个章节"
        top = self.frame(self.detail, UI_CARD, 0)
        top.pack(fill="x", padx=28, pady=(26, 18))
        self.label(top, title, 26, True).pack(side="left")
        self.label(top, "参数自动保存", 12, False, "#087443").pack(side="right")
        self.hint_var = tk.StringVar(value="")
        self.label(self.detail, textvariable=self.hint_var, size=12, color=UI_MUTED).pack(anchor="w", padx=28, pady=(0, 16))
        settings = self.frame(self.detail, UI_SOFT, 20)
        settings.pack(fill="x", padx=28, pady=(0, 20))
        self.mode_var = tk.StringVar(value=MODE_FILL)
        self.pick_count_var = tk.IntVar(value=1)
        self.material_usage_var = tk.IntVar(value=100)
        self.remove_audio_var = tk.BooleanVar(value=True)
        self.smart_matching_var = tk.BooleanVar(value=SMART_DURATION_MATCHING)
        self.distribution_mode_var = tk.StringVar(value=DISTRIBUTION_SMART)
        rule = self.default_chapter_rule(self.selected_chapter)
        if self.selected_chapter:
            rule = self.rules.get(self.selected_chapter.folder.name, rule)
            self.mode_var.set(normalize_mode(rule.mode))
            self.pick_count_var.set(rule.pick_count)
            self.material_usage_var.set(100)
            self.remove_audio_var.set(rule.remove_original_audio)
            self.smart_matching_var.set(rule.smart_duration_matching)
            self.distribution_mode_var.set(normalize_distribution_mode(rule.distribution_mode))
        self.label(settings, "章节模式", 13, True).grid(row=0, column=0, sticky="w", padx=22, pady=(20, 8))
        ctk.CTkOptionMenu(settings, values=MODES, variable=self.mode_var, command=lambda _: self.on_rule_change(), width=220, height=38, corner_radius=12, fg_color="#FFFFFF", button_color="#FFFFFF", button_hover_color="#EDEDF2", text_color=UI_TEXT).grid(row=0, column=1, sticky="w", padx=22, pady=(20, 8))
        self.fixed_label = self.label(settings, "固定素材数", 13, True)
        self.fixed_entry = self.entry(settings, self.pick_count_var, width=100)
        self.fixed_label.grid(row=1, column=0, sticky="w", padx=22, pady=8)
        self.fixed_entry.grid(row=1, column=1, sticky="w", padx=22, pady=8)
        self.smart_matching_check = ctk.CTkCheckBox(
            settings,
            text="自动时长适配（推荐）",
            variable=self.smart_matching_var,
            command=self.on_rule_change,
            fg_color=UI_ACCENT,
            text_color=UI_TEXT,
        )
        self.smart_matching_check.grid(row=2, column=0, columnspan=2, sticky="w", padx=22, pady=8)
        self.mode_help_var = tk.StringVar()
        self.label(settings, textvariable=self.mode_help_var, size=12, color=UI_MUTED, wraplength=620, justify="left").grid(row=3, column=0, columnspan=2, sticky="w", padx=22, pady=(8, 8))
        self.duration_status_var = tk.StringVar(value="")
        self.label(
            settings,
            textvariable=self.duration_status_var,
            size=12,
            color="#087443",
            wraplength=620,
            justify="left",
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=22, pady=(0, 20))
        self.label(self.detail, "素材使用策略", 18, True).pack(anchor="w", padx=28, pady=(2, 8))
        diversity = self.frame(self.detail, UI_SOFT, 20)
        diversity.pack(fill="x", padx=28, pady=(0, 16))
        self.max_asset_usage_var = tk.IntVar(value=int(rule.max_asset_usage))
        self.max_overlap_var = tk.IntVar(value=round(float(rule.max_overlap) * 100))
        self.min_chapter_difference_var = tk.IntVar(value=round(float(rule.min_difference) * 100))
        self.diversity_retry_var = tk.IntVar(value=int(rule.retry_count))
        self.auto_relax_usage_var = tk.BooleanVar(value=True)

        self.label(diversity, "素材声音", 13, True).grid(
            row=0, column=0, columnspan=4, sticky="w", padx=18, pady=(16, 8)
        )
        ctk.CTkCheckBox(
            diversity,
            text="去除视频素材原声",
            variable=self.remove_audio_var,
            command=self.on_rule_change,
            fg_color=UI_ACCENT,
            text_color=UI_TEXT,
        ).grid(row=1, column=0, columnspan=4, sticky="w", padx=18, pady=(0, 14))

        separator = ctk.CTkFrame(diversity, height=1, corner_radius=0, fg_color="#E5E5EA")
        separator.grid(row=2, column=0, columnspan=4, sticky="ew", padx=18, pady=(0, 14))

        self.label(diversity, "素材分配方式", 13, True).grid(
            row=3, column=0, columnspan=4, sticky="w", padx=18, pady=(0, 10)
        )
        ctk.CTkRadioButton(
            diversity,
            text="智能降重（推荐）",
            variable=self.distribution_mode_var,
            value=DISTRIBUTION_SMART,
            command=self.on_chapter_distribution_change,
            fg_color=UI_ACCENT,
            hover_color=UI_ACCENT_DARK,
            text_color=UI_TEXT,
        ).grid(row=4, column=0, columnspan=2, sticky="w", padx=18, pady=(0, 10))
        ctk.CTkRadioButton(
            diversity,
            text="严格均衡",
            variable=self.distribution_mode_var,
            value=DISTRIBUTION_BALANCED,
            command=self.on_chapter_distribution_change,
            fg_color=UI_ACCENT,
            hover_color=UI_ACCENT_DARK,
            text_color=UI_TEXT,
        ).grid(row=4, column=2, columnspan=2, sticky="w", padx=18, pady=(0, 10))

        preview = self.frame(diversity, "#FFFFFF", 14)
        preview.grid(row=5, column=0, columnspan=4, sticky="ew", padx=18, pady=(2, 10))
        self.label(preview, "本章分配预览", 12, True).pack(anchor="w", padx=14, pady=(12, 4))
        self.smart_diversity_summary_var = tk.StringVar(value="")
        self.label(
            preview,
            textvariable=self.smart_diversity_summary_var,
            size=12,
            color=UI_TEXT,
            wraplength=600,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 12))
        self.distribution_help_var = tk.StringVar(value="")
        self.label(
            diversity,
            textvariable=self.distribution_help_var,
            size=11,
            color=UI_MUTED,
            wraplength=620,
            justify="left",
        ).grid(row=6, column=0, columnspan=4, sticky="w", padx=18, pady=(0, 16))
        for column in range(4):
            diversity.columnconfigure(column, weight=1)

        self.log_text = ctk.CTkTextbox(self.detail, height=170, corner_radius=18, fg_color=UI_SOFT, border_width=0, font=("Microsoft YaHei UI", 11))
        self.log_text.pack(fill="both", expand=True, padx=28, pady=(0, 26))
        self.update_mode_controls()
        self.refresh_stats()
        self.after_idle(self.refresh_workspace_height)

    def on_aspect_ratio_change(self, selection):
        width, height = ASPECT_RATIOS[selection]
        self.width_var.set(width)
        self.height_var.set(height)
        self.on_global_export_change()

    def duration_strategy_preview(self, chapter: Chapter, rule: ChapterRule):
        """根据当前章节素材和配音给出自动时长适配的预判。"""
        if normalize_mode(rule.mode) == MODE_FIXED:
            return "固定素材", "本章为无配音固定素材模式，不需要时长适配。"
        if not rule.smart_duration_matching:
            return "普通填充", "自动时长适配已关闭，将按顺序补画面。"
        valid_audios = [
            audio
            for audio in chapter.audios
            if self.media_cache and self.media_cache.duration(audio) > 0
        ]
        if not valid_audios:
            return "无有效配音", "没有可读取的有效配音，导出时会按固定素材模式处理。"
        assets = [asset for asset in chapter.assets if asset.can_randomize and asset.duration > 0]
        if not assets:
            return "无有效素材", "没有可正常解码且时长有效的视频素材。"
        usable_count = max(
            1,
            math.ceil(
                len(assets)
                * max(1, min(100, int(rule.material_usage_rate)))
                / 100
            ),
        )
        durations = sorted((asset.duration for asset in assets), reverse=True)[:usable_count]
        target = max(self.media_cache.duration(audio) for audio in valid_audios)
        one_round_total = sum(durations)
        valid_long_shots = sum(1 for duration in durations if duration >= 0.8)
        if one_round_total >= target * MIN_PLAYBACK_SPEED and valid_long_shots > 0:
            strategy = "精准匹配"
            detail = "优先寻找接近配音时长的组合；小尾差由轻微变速或末段裁剪吸收。"
        elif one_round_total >= target * 0.50:
            strategy = "自动补齐"
            detail = "单轮素材偏短，工具会增加拼接段数并均匀复用，自动补满配音。"
        else:
            strategy = "安全兜底"
            detail = "单轮素材明显不足，工具会自动循环素材并裁剪末段，但不会中断整批导出。"
        return strategy, (
            f"配音最长 {target:.2f} 秒｜有效素材 {usable_count} 条｜"
            f"单轮总时长 {one_round_total:.2f} 秒。{detail}"
        )

    def refresh_duration_status(self):
        if not hasattr(self, "duration_status_var") or not self.selected_chapter:
            return
        previous = self.rules.get(
            self.selected_chapter.folder.name,
            self.default_chapter_rule(self.selected_chapter),
        )
        if hasattr(self, "mode_var"):
            try:
                preview_rule = ChapterRule(
                    mode=normalize_mode(self.mode_var.get()),
                    distribution_mode=normalize_distribution_mode(self.distribution_mode_var.get()),
                    pick_count=max(1, int(float(self.pick_count_var.get()))),
                    material_usage_rate=100,
                    remove_original_audio=bool(self.remove_audio_var.get()),
                    smart_duration_matching=bool(self.smart_matching_var.get()),
                    diversity_enabled=normalize_distribution_mode(self.distribution_mode_var.get()) == DISTRIBUTION_SMART,
                    max_asset_usage=previous.max_asset_usage,
                    prefer_unused=True,
                    max_overlap=previous.max_overlap,
                    min_difference=previous.min_difference,
                    retry_count=previous.retry_count,
                    auto_relax_usage=previous.auto_relax_usage,
                )
            except (ValueError, TypeError, tk.TclError):
                preview_rule = previous
        else:
            preview_rule = previous
        strategy, detail = self.duration_strategy_preview(self.selected_chapter, preview_rule)
        self.duration_status_var.set(f"本章自动判断：{strategy}｜{detail}")

    def smart_usage_preview(self, chapter: Chapter, rule: ChapterRule):
        """Estimate per-chapter balanced reuse for the current global output count."""
        assets = [asset for asset in chapter.assets if asset.can_randomize and asset.duration > 0]
        if not assets:
            return 0, 0, 0, 0.0
        usable_count = max(
            1,
            math.ceil(
                len(assets)
                * max(1, min(100, int(rule.material_usage_rate)))
                / 100
            ),
        )
        if normalize_mode(rule.mode) == MODE_FIXED:
            estimated_assets = max(1, int(rule.pick_count))
            target_duration = 0.0
        else:
            voice_durations = [
                self.media_cache.duration(audio)
                for audio in chapter.audios
                if self.media_cache and self.media_cache.duration(audio) > 0
            ]
            target_duration = max(voice_durations, default=0.0)
            durations = sorted((asset.duration for asset in assets), reverse=True)[:usable_count]
            accumulated = 0.0
            estimated_assets = 0
            safe_target = max(0.01, target_duration) * MIN_PLAYBACK_SPEED
            # 素材一轮总时长不足时，按均衡循环继续估算。
            while durations and accumulated < safe_target:
                for duration in durations:
                    accumulated += duration
                    estimated_assets += 1
                    if accumulated >= safe_target:
                        break
            estimated_assets = max(1, estimated_assets)
        try:
            versions = max(1, int(self.versions_var.get()))
        except (ValueError, TypeError, tk.TclError):
            versions = max(1, int(self.config_data.get("versions", 1)))
        total_uses = versions * estimated_assets
        calculated_limit = max(1, math.ceil(total_uses / max(1, usable_count)))
        average_uses = total_uses / max(1, usable_count)
        return calculated_limit, estimated_assets, usable_count, average_uses

    def refresh_all_smart_limits(self):
        if not self.project:
            return
        for chapter in self.project.chapters:
            rule = self.rules.get(chapter.folder.name, self.default_chapter_rule(chapter))
            if not is_smart_dedup(rule):
                continue
            limit, _estimated, _usable, _average = self.smart_usage_preview(chapter, rule)
            if limit > 0:
                rule.max_asset_usage = limit
            rule.auto_relax_usage = True
        self.persist_chapter_rules()

    def refresh_smart_diversity_preview(self):
        if not hasattr(self, "smart_diversity_summary_var") or not self.selected_chapter:
            return
        previous = self.rules.get(
            self.selected_chapter.folder.name,
            self.default_chapter_rule(self.selected_chapter),
        )
        if hasattr(self, "mode_var"):
            try:
                distribution_mode = normalize_distribution_mode(self.distribution_mode_var.get())
                preview_rule = ChapterRule(
                    mode=normalize_mode(self.mode_var.get()),
                    distribution_mode=distribution_mode,
                    pick_count=max(1, int(float(self.pick_count_var.get()))),
                    material_usage_rate=100,
                    remove_original_audio=bool(self.remove_audio_var.get()),
                    smart_duration_matching=bool(self.smart_matching_var.get()),
                    diversity_enabled=distribution_mode == DISTRIBUTION_SMART,
                    max_asset_usage=previous.max_asset_usage,
                    prefer_unused=True,
                    max_overlap=previous.max_overlap,
                    min_difference=previous.min_difference,
                    retry_count=previous.retry_count,
                    auto_relax_usage=distribution_mode == DISTRIBUTION_SMART,
                )
            except (ValueError, TypeError, tk.TclError):
                preview_rule = previous
        else:
            preview_rule = previous
        try:
            versions = max(1, int(self.versions_var.get()))
        except (ValueError, TypeError, tk.TclError):
            versions = max(1, int(self.config_data.get("versions", 1)))

        limit, estimated_assets, usable_count, average_uses = self.smart_usage_preview(
            self.selected_chapter,
            preview_rule,
        )
        if usable_count <= 0:
            self.smart_diversity_summary_var.set(
                "本章没有可正常解码且时长有效的素材，请先检查素材。"
            )
            if hasattr(self, "distribution_help_var"):
                self.distribution_help_var.set("")
            return

        mode_text = (
            "固定素材模式"
            if normalize_mode(preview_rule.mode) == MODE_FIXED
            else "配音画面模式"
        )
        distribution_mode = normalize_distribution_mode(preview_rule.distribution_mode)
        if distribution_mode == DISTRIBUTION_BALANCED:
            total_uses = versions * max(1, estimated_assets)
            base, remainder = divmod(total_uses, usable_count)
            if remainder == 0:
                allocation_text = f"{usable_count} 条素材每条固定使用 {base} 次"
            else:
                allocation_text = (
                    f"其中 {remainder} 条素材使用 {base + 1} 次，"
                    f"其余 {usable_count - remainder} 条使用 {base} 次"
                )
            if normalize_mode(preview_rule.mode) == MODE_FIXED:
                detail = (
                    f"模式：严格均衡｜{mode_text}｜计划生成 {versions} 条｜可参与素材 {usable_count} 条\n"
                    f"每条成片选取 {estimated_assets} 条｜总分配槽位 {total_uses} 个\n"
                    f"预计分配：{allocation_text}。随机顺序不会改变最终次数。"
                )
            else:
                detail = (
                    f"模式：严格均衡｜{mode_text}｜计划生成 {versions} 条｜可参与素材 {usable_count} 条\n"
                    f"按当前最长配音估算每条约使用 {estimated_assets} 个镜头｜预计总槽位 {total_uses} 个\n"
                    f"估算分配：{allocation_text}。开始导出前会按真实配音时长重新计算并锁定，"
                    "最终任意两条素材的使用次数最多相差 1 次。"
                )
            self.smart_diversity_summary_var.set(detail)
            if hasattr(self, "distribution_help_var"):
                self.distribution_help_var.set(
                    "严格均衡先锁定本章整批素材配额，再安排每条成片的使用顺序。"
                    "自动时长适配可独立开启；开启时只优化素材对应哪条配音，不会破坏均衡次数。"
                )
            return

        self.max_asset_usage_var.set(limit)
        self.auto_relax_usage_var.set(True)
        self.smart_diversity_summary_var.set(
            f"模式：智能降重｜{mode_text}｜计划生成 {versions} 条｜可参与素材 {usable_count} 条\n"
            f"每条预计使用 {estimated_assets} 条素材｜平均每个素材约使用 {average_uses:.1f} 次｜"
            f"自动均衡参考上限 {limit} 次\n"
            "系统按素材文件顺序循环抽取，并优先保证时长安全；当前顺序素材不适合时会自动跳过，后续合适任务优先回补。"
        )
        if hasattr(self, "distribution_help_var"):
            self.distribution_help_var.set(
                "智能降重采用“安全时长 → 顺序轮询 → 跳过回补 → 尽量均衡”的逻辑，不强制最终次数绝对一致。"
                "正常情况下会按 1、2、3… 循环；被时长条件跳过的素材会在后续优先补回。"
            )

    def update_mode_controls(self):
        if normalize_mode(self.mode_var.get()) == MODE_FIXED:
            self.fixed_label.grid()
            self.fixed_entry.grid()
            self.smart_matching_check.configure(state="disabled")
            self.mode_help_var.set("忽略配音，只从本章节视频池随机选固定数量的完整素材拼接；是否保留原声由下方勾选控制。")
        else:
            self.fixed_label.grid_remove()
            self.fixed_entry.grid_remove()
            self.smart_matching_check.configure(state="normal")
            if self.smart_matching_var.get():
                self.mode_help_var.set(
                    "工具会逐章节自动选择精准匹配、自动补齐或安全兜底。"
                    "精准组合找不到时会自动均匀循环素材并继续导出，不再因时长筛选过严而失败。"
                )
            else:
                self.mode_help_var.set("已关闭自动时长适配：使用普通顺序补画面逻辑。")
        self.refresh_duration_status()
        self.refresh_smart_diversity_preview()

    def on_rule_change(self):
        self.save_selected_rule()
        self.update_mode_controls()
        self.refresh_stats()
        self.render_chapter_list()
        self.refresh_summary()
        self.refresh_smart_diversity_preview()

    def on_chapter_distribution_change(self):
        self.save_selected_rule()
        self.refresh_stats()
        self.render_chapter_list()
        self.refresh_summary()
        self.refresh_smart_diversity_preview()

    def save_selected_rule(self):
        if not self.selected_chapter or not hasattr(self, "mode_var"):
            return
        previous = self.rules.get(
            self.selected_chapter.folder.name,
            self.default_chapter_rule(self.selected_chapter),
        )
        try:
            distribution_mode = normalize_distribution_mode(self.distribution_mode_var.get())
            max_overlap = (
                max(0.0, min(1.0, int(self.max_overlap_var.get()) / 100))
                if hasattr(self, "max_overlap_var")
                else previous.max_overlap
            )
            min_difference = (
                max(0.0, min(1.0, int(self.min_chapter_difference_var.get()) / 100))
                if hasattr(self, "min_chapter_difference_var")
                else previous.min_difference
            )
            retry_count = (
                max(1, min(500, int(self.diversity_retry_var.get())))
                if hasattr(self, "diversity_retry_var")
                else previous.retry_count
            )
            mode = normalize_mode(self.mode_var.get())
            pick_count = max(1, int(float(self.pick_count_var.get())))
            material_usage_rate = 100
            remove_original_audio = bool(self.remove_audio_var.get())
            smart_duration_matching = bool(self.smart_matching_var.get())
        except (ValueError, TypeError, tk.TclError):
            return

        diversity_enabled = distribution_mode == DISTRIBUTION_SMART
        preview_rule = ChapterRule(
            mode=mode,
            distribution_mode=distribution_mode,
            pick_count=pick_count,
            material_usage_rate=material_usage_rate,
            remove_original_audio=remove_original_audio,
            smart_duration_matching=smart_duration_matching,
            diversity_enabled=diversity_enabled,
            max_asset_usage=previous.max_asset_usage,
            prefer_unused=True,
            max_overlap=max_overlap,
            min_difference=min_difference,
            retry_count=retry_count,
            auto_relax_usage=diversity_enabled,
        )
        calculated_limit, _estimated, _usable, _average = self.smart_usage_preview(
            self.selected_chapter,
            preview_rule,
        )
        max_asset_usage = (
            calculated_limit
            if diversity_enabled and calculated_limit > 0
            else previous.max_asset_usage
        )
        self.rules[self.selected_chapter.folder.name] = ChapterRule(
            mode=mode,
            distribution_mode=distribution_mode,
            pick_count=pick_count,
            material_usage_rate=material_usage_rate,
            remove_original_audio=remove_original_audio,
            smart_duration_matching=smart_duration_matching,
            diversity_enabled=diversity_enabled,
            max_asset_usage=max_asset_usage,
            prefer_unused=True,
            max_overlap=max_overlap,
            min_difference=min_difference,
            retry_count=retry_count,
            auto_relax_usage=diversity_enabled,
        )
        self.persist_chapter_rules()

    def usable_count(self, chapter: Chapter, rule: ChapterRule):
        if not chapter.videos:
            return 0
        return len(chapter.videos)

    def chapter_count(self, chapter: Chapter):
        rule = self.rules.get(chapter.folder.name, ChapterRule())
        usable = self.usable_count(chapter, rule)
        if usable <= 0:
            return 0
        if normalize_mode(rule.mode) == MODE_FIXED:
            pick = max(1, int(rule.pick_count))
            return math.comb(usable, pick) if pick <= usable else usable ** pick
        return max(1, len(chapter.audios)) * usable

    def estimate_versions(self):
        if not self.project or not self.project.chapters:
            return 0
        total = 1
        for chapter in self.project.chapters:
            total *= max(1, self.chapter_count(chapter))
        return total

    def refresh_summary(self):
        if not self.project:
            self.top_status_var.set("未同步项目")
            self.project_overview_var.set("章节 0 个\n配音 0 条\n视频 0 个")
            self.total_var.set("预计可生成 0 个作品")
            return
        audio_count = sum(len(c.audios) for c in self.project.chapters)
        video_count = sum(len(c.videos) for c in self.project.chapters)
        combos = self.estimate_versions()
        self.top_status_var.set(f"章节 {len(self.project.chapters)} 个 / 视频 {video_count} 个 / BGM {len(self.project.bgms)} 条")
        self.bgm_status_var.set(f"已同步 {len(self.project.bgms)} 条 BGM")
        self.project_overview_var.set(f"章节 {len(self.project.chapters)} 个\n配音 {audio_count} 条\n视频 {video_count} 个\n可生成 {format_count(combos)} 个组合")
        self.total_var.set(f"预计可生成 {format_count(combos)} 个作品")

    def refresh_stats(self):
        if not self.selected_chapter:
            return
        rule = self.rules.get(self.selected_chapter.folder.name, ChapterRule())
        usable = self.usable_count(self.selected_chapter, rule)
        self.hint_var.set(f"本章预计可生成 {format_count(self.chapter_count(self.selected_chapter))} 个组合；当前可参与素材 {usable}/{len(self.selected_chapter.videos)} 个")
        self.refresh_duration_status()
        self.refresh_smart_diversity_preview()

    def refresh_all(self, show_detail=True):
        self.refresh_summary()
        self.render_chapter_list()
        if show_detail:
            self.show_chapter_detail()

    def show_overview(self):
        self.save_selected_rule()
        self.persist_export_settings()
        if not self.project:
            self.scan()
            self.log("项目扫描完成后即可打开章节总览。")
            return
        self.clear_detail()
        self.label(self.detail, "章节总览", 26, True).pack(anchor="w", padx=28, pady=(26, 8))
        self.label(self.detail, "每个章节都独立保存章节模式、素材分配方式和原声设置；素材默认 100% 参与。", 12, False, UI_MUTED).pack(anchor="w", padx=28, pady=(0, 18))
        table = ctk.CTkScrollableFrame(self.detail, fg_color="transparent")
        table.pack(fill="both", expand=True, padx=24, pady=(0, 24))
        if not self.project:
            return
        for chapter in self.project.chapters:
            row = self.frame(table, UI_SOFT, 16)
            row.pack(fill="x", pady=7)
            rule = self.rules.get(chapter.folder.name, ChapterRule())
            self.label(row, chapter.folder.name, 14, True, width=250, anchor="w").pack(side="left", padx=14, pady=12)
            self.label(row, f"视频 {len(chapter.videos)}  配音 {len(chapter.audios)}  组合 {format_count(self.chapter_count(chapter))}", 12, False, UI_MUTED).pack(side="left", padx=8)
            self.label(
                row,
                f"{normalize_mode(rule.mode)}｜{normalize_distribution_mode(rule.distribution_mode)}",
                12,
                False,
                UI_ACCENT,
            ).pack(side="right", padx=10)
            self.button(row, "编辑", lambda ch=chapter: self.select_chapter(ch), False, 70).pack(side="right", padx=12)
        self.after_idle(self.refresh_workspace_height)

    def show_export_view(self):
        self.persist_export_settings()
        if not self.project:
            self.scan()
            self.log("项目扫描完成后即可进入导出设置。")
            return
        if not self.project or not self.project.chapters:
            self.log("没有找到可用章节。")
            return
        self.save_selected_rule()
        self.clear_detail()
        self.label(self.detail, "导出设置", 26, True).pack(anchor="w", padx=28, pady=(26, 8))
        self.label(self.detail, f"预计可生成 {format_count(self.estimate_versions())} 个作品", 12, False, UI_MUTED).pack(anchor="w", padx=28, pady=(0, 18))
        box = self.frame(self.detail, UI_SOFT, 20)
        box.pack(fill="x", padx=28, pady=(0, 18))
        self.label(box, "生成条数", 13, True).grid(row=0, column=0, sticky="w", padx=18, pady=(18, 6))
        self.entry(box, self.versions_var, width=100).grid(row=1, column=0, sticky="w", padx=18, pady=(0, 18))
        self.label(box, "输出位置", 13, True).grid(row=0, column=1, sticky="w", padx=18, pady=(18, 6))
        self.entry(box, self.output_var, width=600).grid(row=1, column=1, sticky="ew", padx=18, pady=(0, 18))
        self.label(box, "随机种子（可空）", 13, True).grid(row=2, column=0, sticky="w", padx=18, pady=(4, 6))
        self.entry(box, self.seed_var, width=100).grid(row=3, column=0, sticky="w", padx=18, pady=(0, 18))
        self.label(box, "填写同一个整数可复现素材组合；留空则每次保持随机。", 12, False, UI_MUTED).grid(
            row=3, column=1, sticky="w", padx=18, pady=(0, 18)
        )
        box.columnconfigure(1, weight=1)
        self.button(self.detail, "确认输出", self.begin_export, True, 130).pack(anchor="e", padx=28)
        self.after_idle(self.refresh_workspace_height)

    def current_diversity_settings(self) -> BatchDiversitySettings:
        if self.project:
            smart_rules = [
                self.rules.get(chapter.folder.name, self.default_chapter_rule(chapter))
                for chapter in self.project.chapters
                if is_smart_dedup(
                    self.rules.get(chapter.folder.name, self.default_chapter_rule(chapter))
                )
            ]
            candidate_search_rules = [
                rule
                for rule in smart_rules
                if normalize_mode(rule.mode) == MODE_FILL
                and rule.smart_duration_matching
            ]
        else:
            smart_rules = []
            candidate_search_rules = []
        return BatchDiversitySettings(
            enabled=bool(smart_rules),
            max_asset_usage=max((rule.max_asset_usage for rule in smart_rules), default=MAX_ASSET_USAGE_PER_BATCH),
            prefer_unused=True,
            max_duration_weighted_overlap=1.0,
            min_different_chapter_ratio=0.0,
            max_retry_count=max(
                (rule.retry_count for rule in candidate_search_rules),
                default=MAX_DIVERSITY_RETRY_COUNT,
            ),
            top_candidate_pool=TOP_CANDIDATE_RANDOM_POOL,
            auto_relax_usage_limit=(
                all(rule.auto_relax_usage for rule in candidate_search_rules)
                if candidate_search_rules
                else True
            ),
        )

    def find_capacity_issues(
        self,
        settings: BatchDiversitySettings,
        requested_versions: int,
    ):
        if not settings.enabled:
            return []
        issues = []
        for chapter in self.project.chapters:
            rule = self.rules.get(chapter.folder.name, ChapterRule())
            if (
                normalize_mode(rule.mode) != MODE_FILL
                or not rule.smart_duration_matching
                or not is_smart_dedup(rule)
                or rule.auto_relax_usage
            ):
                continue
            assets = [asset for asset in chapter.assets if asset.can_randomize and asset.duration > 0]
            if not assets:
                continue
            usable_count = max(
                1,
                math.ceil(
                    len(assets)
                    * max(1, min(100, int(rule.material_usage_rate)))
                    / 100
                ),
            )
            durations = sorted((asset.duration for asset in assets), reverse=True)[:usable_count]
            voice_durations = [
                self.media_cache.duration(audio)
                for audio in chapter.audios
                if self.media_cache.duration(audio) > 0
            ]
            if not voice_durations:
                continue
            target = max(voice_durations)
            accumulated = 0.0
            estimated_assets = 0
            for duration in durations:
                accumulated += duration
                estimated_assets += 1
                if accumulated >= target * MIN_PLAYBACK_SPEED:
                    break
            issue = validate_batch_asset_capacity(
                chapter.folder.name,
                usable_count,
                max(1, estimated_assets),
                requested_versions,
                rule.max_asset_usage,
            )
            if issue:
                issues.append(issue)
        return issues

    def begin_export(self):
        if self.worker and self.worker.is_alive():
            self.log("正在导出中，请等待当前任务完成。")
            return
        ffmpeg = find_ffmpeg("")
        if not ffmpeg:
            self.log("缺少 ffmpeg.exe，请把 ffmpeg.exe 和 ffprobe.exe 放到工具文件夹。")
            return
        self.save_selected_rule()
        self.refresh_all_smart_limits()
        self.persist_chapter_rules()
        seed_text = self.seed_var.get().strip()
        try:
            random_seed = int(seed_text) if seed_text else None
        except ValueError:
            self.log("随机种子必须是整数或留空。")
            return
        options = ExportOptions(
            output_dir=Path(self.output_var.get()),
            versions=max(1, int(self.versions_var.get())),
            width=int(self.width_var.get()),
            height=int(self.height_var.get()),
            fps=int(self.fps_var.get()),
            crf=max(0, int(self.crf_var.get())),
            random_seed=random_seed,
        )
        diversity_settings = self.current_diversity_settings()
        try:
            ensure_writable_directory(options.output_dir)
            free = ensure_free_space(options.output_dir, MIN_FREE_BYTES)
            self.log(f"导出前检查通过：输出目录可写，剩余空间约 {free / (1024 ** 3):.2f} GB。")
        except Exception as exc:
            self.log(f"无法开始导出：{exc}")
            return
        capacity_issues = self.find_capacity_issues(diversity_settings, options.versions)
        if capacity_issues:
            lines = ["智能降重检测到以下章节需要顺序轮询复用：", ""]
            for issue in capacity_issues[:8]:
                smart_limit = math.ceil(
                    options.versions * issue.estimated_assets_per_video
                    / max(1, issue.available_assets)
                )
                lines.append(
                    f"章节“{issue.chapter_name}”：可用 {issue.available_assets} 条，"
                    f"每条预计使用 {issue.estimated_assets_per_video} 条，当前要求 "
                    f"{issue.requested_versions} 条；将自动按约 {max(issue.max_asset_usage, smart_limit)} 次"
                    "顺序轮询复用；时长不合适时会自动跳过并在后续回补。"
                )
            lines.extend(["", "工具会继续导出，不需要手动修改智能降重参数。"])
            message = "\n".join(lines)
            self.log(message)
        self.config_data.update({
            "input_dir": self.input_var.get(),
            "output_dir": str(options.output_dir),
            "versions": options.versions,
            "width": options.width,
            "height": options.height,
            "fps": options.fps,
            "crf": options.crf,
            "bgm_volume": int(self.bgm_volume_var.get()) / 100,
            "bgm_loop": bool(self.bgm_same_var.get()),
            "bgm_start_chapter": int(self.bgm_start_var.get()),
            "random_seed": options.random_seed,
            "enable_batch_diversity": diversity_settings.enabled,
            "max_asset_usage_per_batch": diversity_settings.max_asset_usage,
            "prefer_unused_assets": diversity_settings.prefer_unused,
            "max_duration_weighted_overlap": diversity_settings.max_duration_weighted_overlap,
            "min_different_variable_chapter_ratio": diversity_settings.min_different_chapter_ratio,
            "max_diversity_retry_count": diversity_settings.max_retry_count,
            "auto_relax_asset_usage_limit": diversity_settings.auto_relax_usage_limit,
        })
        self.save_all_config()
        self.cancel_event.clear()
        mixer = ChapterMixer(
            ffmpeg,
            options,
            int(self.bgm_volume_var.get()) / 100,
            bool(self.bgm_same_var.get()),
            int(self.bgm_start_var.get()),
            self.log,
            media_cache=self.media_cache,
            cancel_event=self.cancel_event,
            diversity_settings=diversity_settings,
        )
        self.show_progress(options.versions)
        self.worker = threading.Thread(target=self.run_export, args=(mixer, options.versions), daemon=True)
        self.worker.start()

    def show_progress(self, versions: int):
        self.clear_detail()
        self.label(self.detail, "正在导出", 26, True).pack(anchor="w", padx=28, pady=(26, 8))
        self.progress_status_var = tk.StringVar(value=f"准备导出 0/{versions}")
        self.export_result_var = tk.StringVar(value="")
        panel = self.frame(self.detail, UI_SOFT, 20)
        panel.pack(fill="x", padx=28, pady=(12, 18))
        self.label(panel, textvariable=self.progress_status_var, size=15, bold=True).pack(anchor="w", padx=18, pady=(18, 8))
        self.export_progress = ctk.CTkProgressBar(panel, height=12, corner_radius=8, progress_color=UI_ACCENT)
        self.export_progress.set(0)
        self.export_progress.pack(fill="x", padx=18, pady=(0, 12))
        self.label(panel, textvariable=self.export_result_var, size=12, color=UI_MUTED, wraplength=720).pack(anchor="w", padx=18, pady=(0, 18))
        self.button(panel, "取消导出", self.cancel_export, False, 100).pack(anchor="e", padx=18, pady=(0, 16))
        self.log_text = ctk.CTkTextbox(self.detail, corner_radius=18, fg_color=UI_SOFT, border_width=0, font=("Microsoft YaHei UI", 11))
        self.log_text.pack(fill="both", expand=True, padx=28, pady=(0, 26))
        self.after_idle(self.refresh_workspace_height)

    def cancel_export(self):
        if self.worker and self.worker.is_alive():
            self.cancel_event.set()
            self.log("已请求取消：当前 FFmpeg 步骤结束后将安全停止。")
            self.progress_status_var.set("正在安全停止…")

    def update_progress(self, current: int, total: int, text: str):
        if hasattr(self, "export_progress"):
            self.export_progress.set(current / max(1, total))
        if hasattr(self, "progress_status_var"):
            self.progress_status_var.set(text)

    def run_export(self, mixer: ChapterMixer, versions: int):
        ok = 0
        errors = []
        cancelled = False
        locked_bgm = mixer.rng.choice(self.project.bgms) if self.project and self.project.bgms and self.bgm_same_var.get() else None
        self.after(0, self.update_progress, 0, versions, f"开始导出 0/{versions}")
        try:
            mixer.prepare_distribution_plans(self.project, self.rules)
        except Exception as exc:
            message = f"生成前分配计划失败：{str(exc).strip() or repr(exc)}"
            self.log(message)
            self.after(0, self.update_progress, 0, versions, "分配计划失败")
            self.after(0, lambda: self.export_result_var.set(message))
            return
        for index in range(1, versions + 1):
            if self.cancel_event.is_set():
                cancelled = True
                break
            success = False
            last_error = None
            for attempt in range(1, MAX_VERSION_RENDER_ATTEMPTS + 1):
                try:
                    mode_text = "正常规划" if attempt == 1 else "安全重试"
                    self.after(
                        0,
                        self.update_progress,
                        ok,
                        versions,
                        f"正在生成第 {index}/{versions} 个作品（{mode_text}）",
                    )
                    self.log(f"开始成片 {index:03d}，尝试 {attempt}/{MAX_VERSION_RENDER_ATTEMPTS}。")
                    if attempt == 1:
                        prepared = mixer.prepare_version_plan(self.project, self.rules, index)
                    else:
                        prepared = mixer.prepare_emergency_plan(self.project, self.rules, index)
                    out = mixer.render_version(
                        self.project,
                        self.rules,
                        index,
                        locked_bgm,
                        prepared=prepared,
                    )
                    if prepared is not None:
                        mixer.batch_tracker.commit_usage(prepared.usage_timeline)
                        if prepared.timeline.chapters:
                            mixer.batch_tracker.commit_version(prepared.timeline)
                    ok += 1
                    success = True
                    self.log(f"已输出：{out}")
                    self.after(0, self.update_progress, ok, versions, f"已完成 {ok}/{versions} 个作品")
                    break
                except Exception as exc:
                    last_error = exc
                    if self.cancel_event.is_set():
                        cancelled = True
                        self.log("导出已由用户取消。")
                        break
                    self.log(
                        f"成片 {index:03d} 第 {attempt} 次尝试失败："
                        f"{str(exc).strip() or repr(exc)}"
                    )
                    if attempt < MAX_VERSION_RENDER_ATTEMPTS:
                        self.log("已自动隔离异常素材并切换安全方案重试，不需要手动操作。")
            if cancelled:
                break
            if not success:
                message = f"版本 {index:03d} 失败：{str(last_error).strip() if last_error else '未知错误'}"
                errors.append(message)
                self.log(message)
                try:
                    detail_path = mixer.output_dir / "导出异常详情.txt"
                    with detail_path.open("a", encoding="utf-8") as stream:
                        stream.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
                        if last_error is not None:
                            stream.write("".join(traceback.format_exception(type(last_error), last_error, last_error.__traceback__)))
                except Exception:
                    pass
        try:
            log_path = mixer.output_dir / "导出日志.txt"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            log_path.write_text("\n".join([f"全部结束：成功 {ok}/{versions}", *errors]), encoding="utf-8")
        except Exception:
            log_path = None
        report_path = None
        if mixer.diversity_settings.enabled or mixer.strict_plan_summaries:
            try:
                report_path = mixer.output_dir / "批次多样性报告.json"
                mixer.batch_tracker.write_report(report_path)
                self.log(f"批次多样性报告：{report_path}")
            except Exception as exc:
                self.log(f"批次多样性报告写入失败：{exc}")
        strict_audit_path = None
        strict_audit_lines = mixer.strict_balance_audit()
        if strict_audit_lines:
            try:
                strict_audit_path = mixer.output_dir / "严格均衡检查.txt"
                strict_audit_path.write_text(
                    "\n".join([f"成功生成：{ok}/{versions}", *strict_audit_lines]),
                    encoding="utf-8",
                )
                for line in strict_audit_lines:
                    self.log(line)
                self.log(f"严格均衡检查：{strict_audit_path}")
            except Exception as exc:
                self.log(f"严格均衡检查写入失败：{exc}")

        final_progress = ok
        status = f"已取消：成功 {ok}/{versions}" if cancelled else f"导出结束：成功 {ok}/{versions}"
        self.after(0, self.update_progress, final_progress, versions, status)
        if cancelled:
            result = f"导出已取消：已完成 {ok}/{versions}"
        else:
            result = f"导出完成：成功 {ok}/{versions}" if ok == versions else f"导出结束：成功 {ok}/{versions}。首个错误：{errors[0] if errors else '请查看日志'}"
        result_detail = result + (f"\n日志：{log_path}" if log_path else "")
        if report_path:
            result_detail += f"\n分配报告：{report_path}"
        if strict_audit_path:
            result_detail += f"\n严格均衡检查：{strict_audit_path}"
        self.after(0, lambda: self.export_result_var.set(result_detail))

    def log(self, text):
        self.log_queue.put(str(text))

    def flush_logs(self):
        while not self.log_queue.empty():
            text = self.log_queue.get_nowait()
            if hasattr(self, "log_text") and self.log_text.winfo_exists():
                self.log_text.insert("end", text + "\n")
                self.log_text.see("end")
        self.after(120, self.flush_logs)


if __name__ == "__main__":
    if not ctk:
        raise SystemExit("缺少 customtkinter，请使用工具自带启动入口。")
    App().mainloop()
