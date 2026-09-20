from __future__ import annotations

import json
import math
import random
import shutil
import sys
import threading
import time
import traceback
from pathlib import Path
from typing import Any, Callable


CORE_DIR = Path(__file__).resolve().parent.parent / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from batch_video_mixer import (  # noqa: E402
    DISTRIBUTION_SMART,
    MAX_VERSION_RENDER_ATTEMPTS,
    MODE_FILL,
    MODE_FIXED,
    BatchDiversitySettings,
    ChapterMixer,
    ChapterRule,
    Chapter,
    ExportOptions,
    MediaProbeCache,
    MIN_PLAYBACK_SPEED,
    Project,
    ffprobe_from_ffmpeg,
    is_smart_dedup,
    normalize_distribution_mode,
    normalize_mode,
    scan_project,
)


class MixerCancelled(RuntimeError):
    pass


class MixerService:
    def __init__(self, ffmpeg_path: Path, runtime_root: Path):
        self.ffmpeg_path = Path(ffmpeg_path)
        self.runtime_root = Path(runtime_root)

    @staticmethod
    def _rule(data: dict[str, Any], has_audio: bool) -> ChapterRule:
        default_mode = MODE_FILL if has_audio else MODE_FIXED
        distribution = normalize_distribution_mode(data.get("distribution_mode", DISTRIBUTION_SMART))
        return ChapterRule(
            mode=normalize_mode(data.get("mode", default_mode)),
            distribution_mode=distribution,
            pick_count=max(1, int(data.get("pick_count", 1))),
            material_usage_rate=100,
            remove_original_audio=bool(data.get("remove_original_audio", True)),
            smart_duration_matching=bool(data.get("smart_duration_matching", True)),
            diversity_enabled=distribution == DISTRIBUTION_SMART,
            max_asset_usage=max(1, int(data.get("max_asset_usage", 4))),
            prefer_unused=True,
            max_overlap=max(0.0, min(1.0, float(data.get("max_overlap", 1.0)))),
            min_difference=max(0.0, min(1.0, float(data.get("min_difference", 0.0)))),
            retry_count=max(1, min(500, int(data.get("retry_count", 100)))),
            auto_relax_usage=bool(data.get("auto_relax_usage", True)),
        )

    def scan(self, project_path: Path, log: Callable[[str], None] | None = None) -> dict[str, Any]:
        ffprobe = ffprobe_from_ffmpeg(str(self.ffmpeg_path))
        cache = MediaProbeCache(ffprobe, log or (lambda _text: None))
        project = scan_project(Path(project_path), cache)
        return {
            "name": project.root.name,
            "path": str(project.root),
            "bgms": [{"name": item.name, "path": str(item)} for item in project.bgms],
            "chapters": [
                {
                    "name": chapter.folder.name,
                    "path": str(chapter.folder),
                    "video_count": len(chapter.videos),
                    "audio_count": len(chapter.audios),
                }
                for chapter in project.chapters
            ],
        }

    @staticmethod
    def _project_from_manifest(
        project_path: Path,
        manifest: dict[str, Any],
        cache: MediaProbeCache,
        random_seed: int | None,
    ) -> Project:
        entries = list(manifest.get("chapters") or [])
        random_indexes = [
            index for index, entry in enumerate(entries)
            if str(entry.get("position_mode")) == "随机位置"
        ]
        shuffled = [entries[index] for index in random_indexes]
        random.Random(random_seed).shuffle(shuffled)
        for index, entry in zip(random_indexes, shuffled):
            entries[index] = entry
        chapters: list[Chapter] = []
        for entry in entries:
            name = str(entry.get("name") or "未命名章节")
            videos = [Path(value) for value in entry.get("videos") or [] if Path(value).is_file()]
            audios = [Path(value) for value in entry.get("audios") or [] if Path(value).is_file()]
            pick_count = max(1, int(entry.get("pick_count") or 1))
            if bool(entry.get("allow_repeat")) and videos and len(videos) < pick_count:
                videos = (videos * math.ceil(pick_count / len(videos)))[:pick_count]
            assets = [cache.get(path) for path in videos]
            for audio in audios:
                cache.get(audio)
            chapters.append(
                Chapter(
                    folder=project_path / name,
                    audios=audios,
                    videos=videos,
                    assets=assets,
                )
            )
        bgms = [Path(value) for value in manifest.get("bgms") or [] if Path(value).is_file()]
        return Project(root=project_path, chapters=chapters, bgms=bgms)

    def run(
        self,
        job_id: str,
        request: dict[str, Any],
        cancel_event: threading.Event,
        log: Callable[[str], None],
        progress: Callable[..., None],
        ffmpeg_threads: int,
    ) -> dict[str, Any]:
        runtime_dir = self.runtime_root / job_id
        runtime_dir.mkdir(parents=True, exist_ok=True)
        (runtime_dir / "任务参数.json").write_text(
            json.dumps(request, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        project_path = Path(request["project_path"])
        output_dir = Path(request["output_path"])
        versions = max(1, int(request["versions"]))
        options = ExportOptions(
            output_dir=output_dir,
            versions=versions,
            width=int(request.get("width", 1080)),
            height=int(request.get("height", 1920)),
            fps=max(1, int(request.get("fps", 30))),
            crf=max(0, min(51, int(request.get("crf", 6)))),
            random_seed=request.get("random_seed"),
        )
        cache = MediaProbeCache(ffprobe_from_ffmpeg(str(self.ffmpeg_path)), log)
        progress(current=0, total=versions, item=0, message="正在读取项目章节和素材信息")
        manifest = request.get("workspace_manifest") or None
        project = (
            self._project_from_manifest(project_path, manifest, cache, request.get("random_seed"))
            if manifest
            else scan_project(project_path, cache)
        )
        if not project.chapters:
            raise RuntimeError("项目中没有识别到可用章节。请检查一级章节文件夹和素材。")
        rule_data = dict(request.get("chapter_rules") or {})
        if manifest:
            for entry in manifest.get("chapters") or []:
                name = str(entry.get("name") or "")
                saved = dict(entry.get("rules") or {})
                if "distribution" in saved:
                    saved.setdefault("distribution_mode", saved["distribution"])
                if "remove_audio" in saved:
                    saved.setdefault("remove_original_audio", saved["remove_audio"])
                if "smart_duration" in saved:
                    saved.setdefault("smart_duration_matching", saved["smart_duration"])
                saved.update(rule_data.get(name) or {})
                saved.setdefault("pick_count", max(1, int(entry.get("pick_count") or 1)))
                if str(entry.get("pick_mode")) == "顺序":
                    saved.setdefault("distribution_mode", "严格均衡")
                rule_data[name] = saved
        rules = {
            chapter.folder.name: self._rule(rule_data.get(chapter.folder.name, {}), bool(chapter.audios))
            for chapter in project.chapters
        }
        # V1 refreshes the smart-dedup usage cap immediately before export.
        # Recalculate it per job so a saved stale value cannot block a new batch.
        for chapter in project.chapters:
            rule = rules[chapter.folder.name]
            if not is_smart_dedup(rule):
                continue
            usable_assets = [asset for asset in chapter.assets if asset.can_randomize and asset.duration > 0]
            if not usable_assets:
                continue
            if normalize_mode(rule.mode) == MODE_FIXED:
                estimated_assets = max(1, int(rule.pick_count))
            else:
                voice_durations = [cache.duration(audio) for audio in chapter.audios if cache.duration(audio) > 0]
                target = max(voice_durations, default=0.0)
                durations = sorted((asset.duration for asset in usable_assets), reverse=True)
                accumulated = 0.0
                estimated_assets = 0
                while durations and accumulated < max(0.01, target) * MIN_PLAYBACK_SPEED:
                    for duration in durations:
                        accumulated += duration
                        estimated_assets += 1
                        if accumulated >= max(0.01, target) * MIN_PLAYBACK_SPEED:
                            break
                estimated_assets = max(1, estimated_assets)
            rule.max_asset_usage = max(
                1,
                math.ceil(versions * estimated_assets / max(1, len(usable_assets))),
            )
            rule.auto_relax_usage = True
        # Keep the server path aligned with V1's current_diversity_settings().
        # Strict-balance chapters have their own preplanned schedule and must not
        # leak their settings into the smart-dedup candidate search.
        smart_rules = [rule for rule in rules.values() if is_smart_dedup(rule)]
        candidate_search_rules = [
            rule for rule in smart_rules
            if normalize_mode(rule.mode) == MODE_FILL and rule.smart_duration_matching
        ]
        diversity = BatchDiversitySettings(
            enabled=bool(smart_rules),
            max_asset_usage=max((rule.max_asset_usage for rule in smart_rules), default=4),
            prefer_unused=True,
            max_duration_weighted_overlap=1.0,
            min_different_chapter_ratio=0.0,
            max_retry_count=max((rule.retry_count for rule in candidate_search_rules), default=100),
            auto_relax_usage_limit=(
                all(rule.auto_relax_usage for rule in candidate_search_rules)
                if candidate_search_rules else True
            ),
        )
        mixer = ChapterMixer(
            str(self.ffmpeg_path), options,
            float(request.get("bgm_volume", 0.18)), bool(request.get("bgm_same", True)),
            max(1, int(request.get("bgm_start_chapter", 1))), log,
            media_cache=cache, cancel_event=cancel_event, diversity_settings=diversity,
            ffmpeg_threads=max(1, int(ffmpeg_threads)), temp_root=runtime_dir,
        )
        locked_bgm = mixer.rng.choice(project.bgms) if project.bgms and request.get("bgm_same", True) else None
        ok = 0
        errors: list[str] = []
        progress(current=0, total=versions, item=0, message="正在生成整批素材分配计划")
        mixer.prepare_distribution_plans(project, rules)
        for index in range(1, versions + 1):
            if cancel_event.is_set():
                raise MixerCancelled("任务已取消。")
            success = False
            last_error: Exception | None = None
            for attempt in range(1, MAX_VERSION_RENDER_ATTEMPTS + 1):
                try:
                    retry_text = "" if attempt == 1 else "（安全重试）"
                    progress(
                        current=ok, total=versions, item=index,
                        message=f"正在生成第 {index}/{versions} 条作品{retry_text}",
                    )
                    log(f"开始成片 {index:03d}，尝试 {attempt}/{MAX_VERSION_RENDER_ATTEMPTS}。")
                    prepared = (
                        mixer.prepare_version_plan(project, rules, index)
                        if attempt == 1 else mixer.prepare_emergency_plan(project, rules, index)
                    )
                    output = mixer.render_version(project, rules, index, locked_bgm, prepared=prepared)
                    if prepared is not None:
                        mixer.batch_tracker.commit_usage(prepared.usage_timeline)
                        if prepared.timeline.chapters:
                            mixer.batch_tracker.commit_version(prepared.timeline)
                    ok += 1
                    success = True
                    log(f"已输出：{output}")
                    progress(current=index, total=versions, item=index, success=ok, failure=len(errors), message=f"已完成 {index}/{versions}，成功 {ok}")
                    break
                except Exception as exc:
                    last_error = exc
                    if cancel_event.is_set():
                        raise MixerCancelled("任务已取消，当前 FFmpeg 进程已停止。") from exc
                    log(f"成片 {index:03d} 第 {attempt} 次失败：{str(exc).strip() or repr(exc)}")
            if not success:
                message = f"作品 {index:03d} 失败：{str(last_error).strip() if last_error else '未知错误'}"
                errors.append(message)
                log(message)
                progress(current=index, total=versions, item=index, success=ok, failure=len(errors), message=message)
                try:
                    output_dir.mkdir(parents=True, exist_ok=True)
                    with (output_dir / "导出异常详情.txt").open("a", encoding="utf-8") as stream:
                        stream.write(f"\n[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}\n")
                        if last_error:
                            stream.write("".join(traceback.format_exception(last_error)))
                except Exception as detail_error:
                    log(f"导出异常详情写入失败：{detail_error}")
        if mixer.diversity_settings.enabled or mixer.strict_plan_summaries:
            mixer.batch_tracker.write_report(output_dir / "批次多样性报告.json")
        audit = mixer.strict_balance_audit()
        if audit:
            (output_dir / "严格均衡检查.txt").write_text(
                "\n".join([f"成功生成：{ok}/{versions}", *audit]), encoding="utf-8"
            )
        status = "已完成" if ok == versions else ("部分失败" if ok else "失败")
        return {"status": status, "success": ok, "failure": len(errors), "errors": errors}
