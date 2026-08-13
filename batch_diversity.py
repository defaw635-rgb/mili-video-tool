# -*- coding: utf-8 -*-
"""批次级素材去重、时间线相似度和多样性报告。"""

from __future__ import annotations

import json
import math
import os
import random
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path

from smart_duration import MatchResult, TimelineItem


ENABLE_BATCH_DIVERSITY = True
MAX_ASSET_USAGE_PER_BATCH = 2
PREFER_UNUSED_ASSETS = True
MAX_DURATION_WEIGHTED_OVERLAP = 0.35
MIN_DIFFERENT_VARIABLE_CHAPTER_RATIO = 0.60
MAX_DIVERSITY_RETRY_COUNT = 100
TOP_CANDIDATE_RANDOM_POOL = 10
AUTO_RELAX_ASSET_USAGE_LIMIT = False
EXCLUDE_FIXED_ASSETS_FROM_DIVERSITY_CHECK = True

# 多样性评分权重。一次使用惩罚必须明显高于 0.1 秒时长优势。
UNUSED_ASSET_REWARD = 120.0
USED_ONCE_PENALTY = 480.0
OVER_LIMIT_PENALTY = 1_000_000.0
PREVIOUS_VIDEO_OVERLAP_WEIGHT = 4_000.0
SAME_CHAPTER_ASSET_WEIGHT = 2_500.0
REPEATED_SEQUENCE_PENALTY = 15_000.0


@dataclass(frozen=True)
class BatchDiversitySettings:
    enabled: bool = ENABLE_BATCH_DIVERSITY
    max_asset_usage: int = MAX_ASSET_USAGE_PER_BATCH
    prefer_unused: bool = PREFER_UNUSED_ASSETS
    max_duration_weighted_overlap: float = MAX_DURATION_WEIGHTED_OVERLAP
    min_different_chapter_ratio: float = MIN_DIFFERENT_VARIABLE_CHAPTER_RATIO
    max_retry_count: int = MAX_DIVERSITY_RETRY_COUNT
    top_candidate_pool: int = TOP_CANDIDATE_RANDOM_POOL
    auto_relax_usage_limit: bool = AUTO_RELAX_ASSET_USAGE_LIMIT
    exclude_fixed_assets: bool = EXCLUDE_FIXED_ASSETS_FROM_DIVERSITY_CHECK


@dataclass(frozen=True)
class VersionTimeline:
    version_index: int
    chapters: dict[str, tuple[TimelineItem, ...]]
    retry_count: int = 0


@dataclass(frozen=True)
class OverlapMetrics:
    asset_overlap: float
    duration_weighted_overlap: float
    different_chapter_ratio: float
    repeated_sequence: bool


@dataclass(frozen=True)
class CapacityIssue:
    chapter_name: str
    available_assets: int
    estimated_assets_per_video: int
    max_asset_usage: int
    estimated_supported_versions: int
    requested_versions: int


def normalize_asset_path(path: Path | str) -> str:
    """统一大小写、分隔符和绝对路径，避免同一文件被重复计数。"""
    resolved = os.path.abspath(os.path.normpath(str(path)))
    try:
        stat = os.stat(resolved)
        if stat.st_ino:
            return f"file-id:{stat.st_dev}:{stat.st_ino}"
    except OSError:
        pass
    return os.path.normcase(resolved).casefold()


def _flatten_durations(timeline: VersionTimeline) -> dict[str, float]:
    durations: dict[str, float] = {}
    for items in timeline.chapters.values():
        for item in items:
            key = normalize_asset_path(item.asset.path)
            durations[key] = durations.get(key, 0.0) + item.output_duration
    return durations


def _asset_set(timeline: VersionTimeline) -> set[str]:
    return set(_flatten_durations(timeline))


def _sequence(timeline: VersionTimeline) -> tuple[tuple[str, tuple[str, ...]], ...]:
    return tuple(
        (
            chapter_name,
            tuple(normalize_asset_path(item.asset.path) for item in items),
        )
        for chapter_name, items in timeline.chapters.items()
    )


def calculate_timeline_overlap(first: VersionTimeline, second: VersionTimeline) -> float:
    """素材文件重复率使用 Dice 系数：2×共同素材÷两条成片素材数之和。"""
    first_assets = _asset_set(first)
    second_assets = _asset_set(second)
    denominator = len(first_assets) + len(second_assets)
    if denominator <= 0:
        return 0.0
    return 2.0 * len(first_assets & second_assets) / denominator


def calculate_duration_weighted_overlap(first: VersionTimeline, second: VersionTimeline) -> float:
    """共享素材按两条时间线中的较短使用时长计权，再使用 Dice 系数归一化。"""
    first_durations = _flatten_durations(first)
    second_durations = _flatten_durations(second)
    denominator = sum(first_durations.values()) + sum(second_durations.values())
    if denominator <= 0:
        return 0.0
    shared_duration = sum(
        min(first_durations[key], second_durations[key])
        for key in first_durations.keys() & second_durations.keys()
    )
    return 2.0 * shared_duration / denominator


def _main_asset(items: tuple[TimelineItem, ...]) -> str:
    if not items:
        return ""
    item = max(items, key=lambda value: value.output_duration)
    return normalize_asset_path(item.asset.path)


def calculate_different_chapter_ratio(first: VersionTimeline, second: VersionTimeline) -> float:
    """以每个可变章节占时最长的主素材判断章节是否发生明显变化。"""
    chapter_names = set(first.chapters) | set(second.chapters)
    if not chapter_names:
        return 1.0
    different = 0
    for chapter_name in chapter_names:
        first_main = _main_asset(first.chapters.get(chapter_name, tuple()))
        second_main = _main_asset(second.chapters.get(chapter_name, tuple()))
        if first_main != second_main:
            different += 1
    return different / len(chapter_names)


def calculate_overlap_metrics(first: VersionTimeline, second: VersionTimeline) -> OverlapMetrics:
    return OverlapMetrics(
        asset_overlap=calculate_timeline_overlap(first, second),
        duration_weighted_overlap=calculate_duration_weighted_overlap(first, second),
        different_chapter_ratio=calculate_different_chapter_ratio(first, second),
        repeated_sequence=_sequence(first) == _sequence(second),
    )


def derive_version_seed(batch_seed: int, version_index: int, retry_index: int = 0) -> int:
    """稳定派生每条成片和每次重试的随机种子。"""
    mask = (1 << 63) - 1
    value = int(batch_seed) & mask
    value ^= (version_index + 1) * 0x9E3779B185EBCA87
    value ^= (retry_index + 1) * 0xC2B2AE3D27D4EB4F
    value = (value ^ (value >> 30)) * 0xBF58476D1CE4E5B9 & mask
    value = (value ^ (value >> 27)) * 0x94D049BB133111EB & mask
    return (value ^ (value >> 31)) & mask


def build_strict_balanced_schedule(
    assets,
    versions: int,
    picks_per_version: int,
    rng: random.Random | None = None,
):
    """Build an exact per-batch allocation schedule.

    Every asset receives either ``floor(total_slots / asset_count)`` or
    ``ceil(total_slots / asset_count)`` slots.  The order is then arranged to
    avoid adjacent repeats and, when possible, duplicate assets inside one
    version.  Randomness only changes which assets receive the remainder and
    the final order; it never changes the quota.
    """
    rng = rng or random.Random()
    items = list(assets)
    version_count = max(0, int(versions))
    picks = max(0, int(picks_per_version))
    if not items or version_count <= 0 or picks <= 0:
        return [tuple() for _ in range(version_count)]

    total_slots = version_count * picks
    base, remainder = divmod(total_slots, len(items))
    extra_order = list(range(len(items)))
    rng.shuffle(extra_order)
    extras = set(extra_order[:remainder])
    remaining = {index: base + (1 if index in extras else 0) for index in range(len(items))}

    sequence: list[int] = []
    for slot in range(total_slots):
        group_start = (slot // picks) * picks
        used_in_group = set(sequence[group_start:slot])
        previous = sequence[-1] if sequence else None
        candidates = [index for index, count in remaining.items() if count > 0]
        if not candidates:
            break

        # First try the cleanest choice: no adjacent repeat and no duplicate
        # inside the current version.  Relax only when the pool is too small.
        preferred = [
            index for index in candidates
            if index != previous and index not in used_in_group
        ]
        if not preferred:
            preferred = [index for index in candidates if index != previous]
        if not preferred:
            preferred = [index for index in candidates if index not in used_in_group]
        if not preferred:
            preferred = candidates

        highest = max(remaining[index] for index in preferred)
        tied = [index for index in preferred if remaining[index] == highest]
        chosen = rng.choice(tied)
        sequence.append(chosen)
        remaining[chosen] -= 1

    # A quota schedule must never silently lose slots.
    if len(sequence) != total_slots or any(remaining.values()):
        raise RuntimeError("严格均衡分配失败：素材配额没有完整排入计划。")

    return [
        tuple(items[index] for index in sequence[offset : offset + picks])
        for offset in range(0, total_slots, picks)
    ]


def _rebalance_strict_short_tail(items: list[TimelineItem], target_duration: float) -> list[TimelineItem]:
    """Keep the last strict-balance shot from becoming an obvious flash frame."""
    if len(items) < 2 or target_duration <= 0:
        return items
    last = items[-1]
    desired = min(0.8, last.asset.duration, target_duration)
    if last.output_duration + 1e-6 >= desired:
        return items

    mutable = list(items)
    need = desired - last.output_duration
    transferred = 0.0
    for index in range(len(mutable) - 2, -1, -1):
        current = mutable[index]
        keep_floor = min(0.8, current.output_duration)
        available = max(0.0, current.output_duration - keep_floor)
        take = min(available, need - transferred)
        if take <= 1e-9:
            continue
        new_duration = current.output_duration - take
        mutable[index] = replace(
            current,
            source_duration=new_duration,
            output_duration=new_duration,
            playback_speed=1.0,
            trimmed=new_duration < current.asset.duration - 1e-6,
        )
        transferred += take
        if transferred + 1e-9 >= need:
            break

    if transferred > 1e-9:
        new_last_duration = last.output_duration + transferred
        mutable[-1] = replace(
            last,
            source_duration=new_last_duration,
            output_duration=new_last_duration,
            playback_speed=1.0,
            trimmed=new_last_duration < last.asset.duration - 1e-6,
        )
    return mutable


def build_strict_balanced_timeline(
    assets,
    target_duration: float,
    usage_counts: Counter,
    rng: random.Random | None = None,
    max_items: int = 400,
) -> MatchResult:
    """Build an exact-duration timeline while keeping batch counts within one.

    The next shot is always chosen from the currently least-used assets.  This
    invariant means that after every committed slot, including the final slot
    of the batch, the highest and lowest usage counts differ by at most one.
    Clips run at original speed; only the last needed portion is trimmed.
    """
    rng = rng or random.Random()
    usable = [
        asset for asset in assets
        if getattr(asset, "can_randomize", False) and float(getattr(asset, "duration", 0.0)) > 0
    ]
    target = max(0.0, float(target_duration))
    if target <= 0 or not usable:
        return MatchResult(
            items=tuple(),
            target_duration=target,
            original_total=0.0,
            final_total=0.0,
            score=math.inf,
            method="严格均衡不可用",
            fallback_required=True,
            warning="严格均衡没有可用素材或目标时长无效。",
        )

    keys = {id(asset): normalize_asset_path(asset.path) for asset in usable}
    for key in keys.values():
        usage_counts[key] += 0

    remaining = target
    items: list[TimelineItem] = []
    previous_key = ""
    while remaining > 1e-9 and len(items) < max(1, int(max_items)):
        minimum = min(int(usage_counts[key]) for key in keys.values())
        candidates = [asset for asset in usable if int(usage_counts[keys[id(asset)]]) == minimum]
        non_repeat = [asset for asset in candidates if keys[id(asset)] != previous_key]
        if non_repeat:
            candidates = non_repeat

        # Among equally under-used assets, prefer a clip that finishes the
        # remaining duration cleanly.  Otherwise use a longer clip to reduce
        # shot count.  This never changes the strict usage priority.
        finishers = [asset for asset in candidates if asset.duration + 1e-9 >= remaining]
        if finishers:
            safe_finishers = [asset for asset in finishers if remaining >= 0.8 or len(items) == 0]
            pool = safe_finishers or finishers
            best_excess = min(asset.duration - remaining for asset in pool)
            tied = [asset for asset in pool if abs((asset.duration - remaining) - best_excess) <= 1e-9]
            chosen = rng.choice(tied)
        else:
            longest = max(asset.duration for asset in candidates)
            tied = [asset for asset in candidates if abs(asset.duration - longest) <= 1e-9]
            chosen = rng.choice(tied)

        take = min(float(chosen.duration), remaining)
        items.append(
            TimelineItem(
                asset=chosen,
                source_duration=take,
                output_duration=take,
                playback_speed=1.0,
                trimmed=take < float(chosen.duration) - 1e-6,
            )
        )
        key = keys[id(chosen)]
        usage_counts[key] += 1
        previous_key = key
        remaining -= take

    if remaining > 1e-6:
        return MatchResult(
            items=tuple(),
            target_duration=target,
            original_total=target - remaining,
            final_total=target - remaining,
            score=math.inf,
            method="严格均衡镜头数超限",
            fallback_required=True,
            warning=f"严格均衡预计需要超过 {max_items} 个镜头，请增加较长素材。",
        )

    items = _rebalance_strict_short_tail(items, target)
    final_total = sum(item.output_duration for item in items)
    if items and abs(final_total - target) > 1e-6:
        correction = target - final_total
        last = items[-1]
        corrected = max(1e-3, min(last.asset.duration, last.output_duration + correction))
        items[-1] = replace(
            last,
            source_duration=corrected,
            output_duration=corrected,
            playback_speed=1.0,
            trimmed=corrected < last.asset.duration - 1e-6,
        )
        final_total = sum(item.output_duration for item in items)

    return MatchResult(
        items=tuple(items),
        target_duration=target,
        original_total=sum(item.source_duration for item in items),
        final_total=final_total,
        score=float(len(items)),
        method="严格均衡（原速匹配，末段安全裁剪）",
        retry_count=0,
        fallback_required=False,
        warning="",
    )


@dataclass
class BatchUsageTracker:
    settings: BatchDiversitySettings
    batch_seed: int | None = None
    usage_counts: Counter = field(default_factory=Counter)
    chapter_usage_counts: dict[str, Counter] = field(default_factory=dict)
    display_paths: dict[str, str] = field(default_factory=dict)
    versions: list[VersionTimeline] = field(default_factory=list)
    committed_usage_versions: set[int] = field(default_factory=set)

    def _chapter_counter(self, chapter_name: str | None) -> Counter:
        if not chapter_name:
            return self.usage_counts
        return self.chapter_usage_counts.setdefault(str(chapter_name), Counter())

    def usage(self, path: Path | str, chapter_name: str | None = None) -> int:
        key = normalize_asset_path(path)
        return int(self._chapter_counter(chapter_name)[key])

    def register_assets(self, assets, chapter_name: str | None = None):
        counter = self._chapter_counter(chapter_name)
        for asset in assets:
            key = normalize_asset_path(asset.path)
            counter[key] += 0
            self.usage_counts[key] += 0
            self.display_paths[key] = str(asset.path)

    def can_use(
        self,
        path: Path | str,
        max_asset_usage: int | None = None,
        auto_relax_usage_limit: bool | None = None,
    ) -> bool:
        limit = max(1, int(max_asset_usage if max_asset_usage is not None else self.settings.max_asset_usage))
        auto_relax = (
            self.settings.auto_relax_usage_limit
            if auto_relax_usage_limit is None
            else bool(auto_relax_usage_limit)
        )
        if auto_relax:
            return True
        return self.usage(path) < limit

    def filter_available_assets(
        self,
        assets,
        max_asset_usage: int | None = None,
        auto_relax_usage_limit: bool | None = None,
    ):
        return [
            asset
            for asset in assets
            if self.can_use(asset.path, max_asset_usage, auto_relax_usage_limit)
        ]

    def score_match(
        self,
        chapter_name: str,
        match: MatchResult,
        max_asset_usage: int | None = None,
        prefer_unused: bool | None = None,
        auto_relax_usage_limit: bool | None = None,
    ) -> float:
        limit = max(1, int(max_asset_usage if max_asset_usage is not None else self.settings.max_asset_usage))
        prefer_unused_value = self.settings.prefer_unused if prefer_unused is None else bool(prefer_unused)
        auto_relax = (
            self.settings.auto_relax_usage_limit
            if auto_relax_usage_limit is None
            else bool(auto_relax_usage_limit)
        )
        score = match.score
        for item in match.items:
            count = self.usage(item.asset.path, chapter_name)
            if count >= limit and not auto_relax:
                return math.inf
            if prefer_unused_value:
                if count == 0:
                    score -= UNUSED_ASSET_REWARD
                elif count == 1:
                    score += USED_ONCE_PENALTY
                else:
                    score += OVER_LIMIT_PENALTY * count

        if self.versions:
            previous_items = self.versions[-1].chapters.get(chapter_name, tuple())
            current = VersionTimeline(0, {chapter_name: match.items})
            previous = VersionTimeline(0, {chapter_name: previous_items})
            overlap = calculate_duration_weighted_overlap(previous, current)
            score += overlap * PREVIOUS_VIDEO_OVERLAP_WEIGHT
            previous_assets = {normalize_asset_path(item.asset.path) for item in previous_items}
            current_assets = {normalize_asset_path(item.asset.path) for item in match.items}
            if previous_assets or current_assets:
                score += (
                    len(previous_assets & current_assets)
                    / max(1, len(previous_assets | current_assets))
                    * SAME_CHAPTER_ASSET_WEIGHT
                )
            previous_sequence = tuple(normalize_asset_path(item.asset.path) for item in previous_items)
            current_sequence = tuple(normalize_asset_path(item.asset.path) for item in match.items)
            if previous_sequence == current_sequence and previous_sequence:
                score += REPEATED_SEQUENCE_PENALTY
        return score

    def select_from_top_candidates(
        self,
        chapter_name: str,
        candidates: list[MatchResult],
        rng: random.Random,
        max_asset_usage: int | None = None,
        prefer_unused: bool | None = None,
        auto_relax_usage_limit: bool | None = None,
    ) -> MatchResult | None:
        scored = [
            (
                self.score_match(
                    chapter_name,
                    candidate,
                    max_asset_usage=max_asset_usage,
                    prefer_unused=prefer_unused,
                    auto_relax_usage_limit=auto_relax_usage_limit,
                ),
                candidate,
            )
            for candidate in candidates
        ]
        scored = [item for item in scored if math.isfinite(item[0])]
        if not scored:
            return None
        scored.sort(key=lambda item: item[0])
        pool_size = max(1, min(self.settings.top_candidate_pool, len(scored)))
        pool = scored[:pool_size]
        # 排名越靠前概率越高，但不会永远固定选择第一名。
        weights = [1.0 / (1.0 + index * 0.65) for index in range(pool_size)]
        return rng.choices([item[1] for item in pool], weights=weights, k=1)[0]

    def evaluate_timeline(
        self,
        timeline: VersionTimeline,
        chapter_settings: dict[str, dict] | None = None,
    ) -> tuple[bool, list[OverlapMetrics]]:
        metrics = [calculate_overlap_metrics(previous, timeline) for previous in self.versions]
        if not chapter_settings:
            valid = all(
                item.duration_weighted_overlap <= self.settings.max_duration_weighted_overlap + 1e-9
                and item.different_chapter_ratio >= self.settings.min_different_chapter_ratio - 1e-9
                and not item.repeated_sequence
                for item in metrics
            )
            return valid, metrics

        valid = True
        for previous, aggregate in zip(self.versions, metrics):
            if aggregate.repeated_sequence:
                valid = False
                break
            for chapter_name, settings in chapter_settings.items():
                if not settings.get("enabled", True):
                    continue
                current_items = timeline.chapters.get(chapter_name, tuple())
                previous_items = previous.chapters.get(chapter_name, tuple())
                if not current_items and not previous_items:
                    continue
                chapter_metrics = calculate_overlap_metrics(
                    VersionTimeline(timeline.version_index, {chapter_name: current_items}),
                    VersionTimeline(previous.version_index, {chapter_name: previous_items}),
                )
                max_overlap = max(0.0, min(1.0, float(settings.get("max_overlap", 1.0))))
                min_difference = max(0.0, min(1.0, float(settings.get("min_difference", 0.0))))
                asset_difference = 1.0 - chapter_metrics.asset_overlap
                if (
                    chapter_metrics.duration_weighted_overlap > max_overlap + 1e-9
                    or asset_difference < min_difference - 1e-9
                    or chapter_metrics.repeated_sequence
                ):
                    valid = False
                    break
            if not valid:
                break
        return valid, metrics

    def commit_usage(self, timeline: VersionTimeline):
        """Commit actual successful usage without changing similarity history."""
        if timeline.version_index in self.committed_usage_versions:
            return
        for chapter_name, items in timeline.chapters.items():
            chapter_counter = self._chapter_counter(chapter_name)
            for item in items:
                key = normalize_asset_path(item.asset.path)
                chapter_counter[key] += 1
                self.usage_counts[key] += 1
                self.display_paths[key] = str(item.asset.path)
        self.committed_usage_versions.add(timeline.version_index)

    def commit_version(self, timeline: VersionTimeline):
        """Store the variable chapters used for later overlap comparisons."""
        self.versions.append(timeline)

    def commit(self, timeline: VersionTimeline):
        """Backward-compatible combined commit."""
        self.commit_usage(timeline)
        self.commit_version(timeline)

    def build_report(self) -> dict:
        comparisons = []
        for first_index, first in enumerate(self.versions):
            for second in self.versions[first_index + 1 :]:
                metrics = calculate_overlap_metrics(first, second)
                comparisons.append(
                    {
                        "first": f"video_{first.version_index:03d}",
                        "second": f"video_{second.version_index:03d}",
                        "asset_overlap": round(metrics.asset_overlap, 6),
                        "duration_weighted_overlap": round(metrics.duration_weighted_overlap, 6),
                        "different_chapter_ratio": round(metrics.different_chapter_ratio, 6),
                        "repeated_sequence": metrics.repeated_sequence,
                    }
                )
        usage = [
            {
                "path": self.display_paths.get(key, key),
                "count": int(count),
            }
            for key, count in sorted(
                self.usage_counts.items(),
                key=lambda item: (self.display_paths.get(item[0], item[0]).casefold(), item[0]),
            )
        ]
        chapter_usage = {
            chapter_name: [
                {
                    "path": self.display_paths.get(key, key),
                    "count": int(count),
                }
                for key, count in sorted(
                    counter.items(),
                    key=lambda item: (self.display_paths.get(item[0], item[0]).casefold(), item[0]),
                )
            ]
            for chapter_name, counter in sorted(self.chapter_usage_counts.items())
        }
        return {
            "batch_seed": self.batch_seed,
            "settings": asdict(self.settings),
            "generated_versions": len(self.committed_usage_versions),
            "diversity_compared_versions": len(self.versions),
            "comparisons": comparisons,
            "asset_usage": usage,
            "chapter_asset_usage": chapter_usage,
        }

    def write_report(self, output_path: Path):
        output_path.parent.mkdir(parents=True, exist_ok=True)
        output_path.write_text(
            json.dumps(self.build_report(), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )


def validate_batch_asset_capacity(
    chapter_name: str,
    available_assets: int,
    estimated_assets_per_video: int,
    requested_versions: int,
    max_asset_usage: int,
) -> CapacityIssue | None:
    estimated_assets_per_video = max(1, int(estimated_assets_per_video))
    supported = available_assets * max(1, int(max_asset_usage)) // estimated_assets_per_video
    if requested_versions <= supported:
        return None
    return CapacityIssue(
        chapter_name=chapter_name,
        available_assets=available_assets,
        estimated_assets_per_video=estimated_assets_per_video,
        max_asset_usage=max_asset_usage,
        estimated_supported_versions=supported,
        requested_versions=requested_versions,
    )
