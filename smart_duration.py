# -*- coding: utf-8 -*-
"""配音章节的智能素材时长匹配算法。

本模块不依赖界面和 FFmpeg，便于独立测试。固定素材模式不会调用这里的逻辑。
"""

from __future__ import annotations

import math
import random
import time
from dataclasses import dataclass, replace
from pathlib import Path


SMART_DURATION_MATCHING = True
SMALL_GAP_MAX_SECONDS = 0.5
MIN_PLAYBACK_SPEED = 0.90
MAX_RETRY_COUNT = 5
CURRENT_DURATION_CONTINUE_RATIO = 0.50
SHORT_TAIL_PENALTY_SECONDS = 0.8

# 搜索规模集中限制，避免素材很多时组合爆炸。
BEAM_WIDTH = 96
BRANCH_LIMIT = 24
MAX_COMBINATION_ITEMS = 24
MAX_SEARCH_STATES_PER_RETRY = 20_000
MIN_VALID_ASSET_SECONDS = 0.08
MAX_FALLBACK_ITEMS = 400
CANDIDATE_SEARCH_TIME_BUDGET_SECONDS = 2.5
FALLBACK_SEARCH_TIME_BUDGET_SECONDS = 1.5

# 评分权重集中管理。
DURATION_ERROR_WEIGHT = 100.0
PLAYBACK_SPEED_WEIGHT = 1_000.0
SHORT_TAIL_PENALTY = 100_000.0
REPEATED_ASSET_PENALTY = 50_000.0
EXCESSIVE_ITEM_WEIGHT = 0.35
TRIM_WEIGHT = 4.0
RETRY_WEIGHT = 2.0
DIVERSITY_JITTER = 0.08


@dataclass(frozen=True)
class VideoAsset:
    path: Path
    duration: float
    fps: float = 0.0
    width: int = 0
    height: int = 0
    has_audio: bool = False
    is_fixed: bool = False
    can_randomize: bool = True
    is_image: bool = False
    probe_error: str = ""


@dataclass(frozen=True)
class TimelineItem:
    asset: VideoAsset
    source_duration: float
    output_duration: float
    playback_speed: float = 1.0
    trimmed: bool = False


@dataclass(frozen=True)
class MatchResult:
    items: tuple[TimelineItem, ...]
    target_duration: float
    original_total: float
    final_total: float
    score: float
    method: str
    retry_count: int = 0
    fallback_required: bool = False
    warning: str = ""

    @property
    def min_speed(self) -> float:
        return min((item.playback_speed for item in self.items), default=1.0)

    @property
    def max_speed(self) -> float:
        return max((item.playback_speed for item in self.items), default=1.0)


def _candidate_score(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random,
) -> tuple[float, list[VideoAsset], str]:
    """为组合评分，同时给出安全的播放顺序和处理方式。"""
    total = sum(asset.duration for asset in assets)
    gap = target_duration - total
    duplicates = len(assets) - len({asset.path for asset in assets})
    score = abs(gap) * DURATION_ERROR_WEIGHT
    score += duplicates * REPEATED_ASSET_PENALTY
    score += max(0, len(assets) - 1) * EXCESSIVE_ITEM_WEIGHT
    score += sum(
        SHORT_TAIL_PENALTY
        for asset in assets
        if asset.duration < SHORT_TAIL_PENALTY_SECONDS
    )

    ordered = list(assets)
    rng.shuffle(ordered)
    method = "原速精确匹配"

    if gap > 1e-6:
        speed = total / target_duration if target_duration > 0 else 0.0
        score += max(0.0, 1.0 - speed) * PLAYBACK_SPEED_WEIGHT
        if total < target_duration * CURRENT_DURATION_CONTINUE_RATIO:
            score += SHORT_TAIL_PENALTY
        if gap > SMALL_GAP_MAX_SECONDS or speed < MIN_PLAYBACK_SPEED:
            score += SHORT_TAIL_PENALTY
        method = "已有画面均摊减速"
    elif gap < -1e-6:
        excess = -gap
        valid_last = [asset for asset in ordered if asset.duration - excess >= SHORT_TAIL_PENALTY_SECONDS]
        if not valid_last:
            score += SHORT_TAIL_PENALTY
            method = "尾部裁剪后镜头过短"
        else:
            # 把裁剪后保留时间最长的素材放在末尾，避免闪镜头。
            last = max(valid_last, key=lambda asset: asset.duration - excess)
            ordered.remove(last)
            rng.shuffle(ordered)
            ordered.append(last)
            retained = last.duration - excess
            score += excess * TRIM_WEIGHT
            if retained < SHORT_TAIL_PENALTY_SECONDS:
                score += SHORT_TAIL_PENALTY
            method = "轻微裁剪末镜头"

    score += rng.random() * DIVERSITY_JITTER
    return score, ordered, method


def score_candidate_combination(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random | None = None,
) -> float:
    """公开的评分入口，供测试与后续维护使用。"""
    rng = rng or random.Random(0)
    return _candidate_score(assets, target_duration, rng)[0]


def _is_safe_candidate(assets: list[VideoAsset], target_duration: float) -> bool:
    if not assets or target_duration <= 0:
        return False
    if any(asset.duration < SHORT_TAIL_PENALTY_SECONDS for asset in assets):
        return False
    total = sum(asset.duration for asset in assets)
    if total <= 0:
        return False
    gap = target_duration - total
    if gap > 1e-6:
        return (
            total >= target_duration * CURRENT_DURATION_CONTINUE_RATIO
            and gap <= SMALL_GAP_MAX_SECONDS
            and total / target_duration >= MIN_PLAYBACK_SPEED
        )
    if gap < -1e-6:
        excess = -gap
        return any(asset.duration - excess >= SHORT_TAIL_PENALTY_SECONDS for asset in assets)
    return True


def build_candidate_combinations(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random,
    deadline: float | None = None,
) -> list[list[VideoAsset]]:
    """使用有宽度、状态数和时间上限的 Beam Search 生成候选组合。"""
    deadline = deadline or (time.monotonic() + CANDIDATE_SEARCH_TIME_BUDGET_SECONDS)
    usable = [
        asset for asset in assets
        if asset.can_randomize and asset.duration >= MIN_VALID_ASSET_SECONDS
    ]
    if not usable or time.monotonic() >= deadline:
        return []

    order = list(range(len(usable)))
    rng.shuffle(order)
    max_duration = max(asset.duration for asset in usable)
    estimated_items = math.ceil(target_duration / max(max_duration, MIN_VALID_ASSET_SECONDS)) + min(4, len(usable)) + 2
    max_items = min(len(usable), MAX_COMBINATION_ITEMS, max(1, estimated_items))

    beam: list[tuple[int, ...]] = [tuple()]
    candidates: list[list[VideoAsset]] = []
    seen: set[tuple[int, ...]] = set()
    generated = 0

    for _depth in range(1, max_items + 1):
        if time.monotonic() >= deadline:
            break
        expanded: list[tuple[float, tuple[int, ...]]] = []
        for state in beam:
            if time.monotonic() >= deadline:
                break
            remaining = [index for index in order if index not in state]
            rng.shuffle(remaining)
            for index in remaining[:BRANCH_LIMIT]:
                if time.monotonic() >= deadline:
                    break
                next_state = state + (index,)
                key = tuple(sorted(next_state))
                if key in seen:
                    continue
                seen.add(key)
                combo = [usable[item] for item in next_state]
                total = sum(asset.duration for asset in combo)
                candidates.append(combo)
                # Beam 的启发式优先接近目标，但为不足 50% 的状态保留继续扩展机会。
                distance = abs(target_duration - total)
                if total < target_duration * CURRENT_DURATION_CONTINUE_RATIO:
                    distance *= 0.45
                expanded.append((distance + rng.random() * DIVERSITY_JITTER, next_state))
                generated += 1
                if generated >= MAX_SEARCH_STATES_PER_RETRY:
                    break
            if generated >= MAX_SEARCH_STATES_PER_RETRY:
                break
        if not expanded or generated >= MAX_SEARCH_STATES_PER_RETRY:
            break
        expanded.sort(key=lambda item: item[0])
        beam = [state for _, state in expanded[:BEAM_WIDTH]]

    return candidates


def _build_timeline(
    ordered: list[VideoAsset],
    target_duration: float,
    score: float,
    method: str,
    retry_count: int,
) -> MatchResult:
    total = sum(asset.duration for asset in ordered)
    gap = target_duration - total
    items: list[TimelineItem] = []

    if gap > 1e-6:
        speed = total / target_duration
        items = [
            TimelineItem(
                asset=asset,
                source_duration=asset.duration,
                output_duration=asset.duration / speed,
                playback_speed=speed,
            )
            for asset in ordered
        ]
    elif gap < -1e-6:
        excess = -gap
        for index, asset in enumerate(ordered):
            source_duration = asset.duration
            trimmed = index == len(ordered) - 1
            if trimmed:
                source_duration -= excess
            items.append(
                TimelineItem(
                    asset=asset,
                    source_duration=source_duration,
                    output_duration=source_duration,
                    playback_speed=1.0,
                    trimmed=trimmed,
                )
            )
    else:
        items = [
            TimelineItem(asset=asset, source_duration=asset.duration, output_duration=asset.duration)
            for asset in ordered
        ]

    return MatchResult(
        items=tuple(items),
        target_duration=target_duration,
        original_total=total,
        final_total=sum(item.output_duration for item in items),
        score=score,
        method=method,
        retry_count=retry_count,
    )



def _rebalance_short_tail(items: list[TimelineItem], target_duration: float) -> list[TimelineItem]:
    """尽量避免最后一个镜头过短，同时保持总时长不变。"""
    if len(items) < 2 or target_duration <= 0:
        return items
    last = items[-1]
    desired = min(SHORT_TAIL_PENALTY_SECONDS, last.asset.duration, target_duration)
    if last.output_duration + 1e-6 >= desired:
        return items

    mutable = list(items)
    need = desired - last.output_duration
    transferred = 0.0
    for index in range(len(mutable) - 2, -1, -1):
        current = mutable[index]
        keep_floor = min(SHORT_TAIL_PENALTY_SECONDS, current.output_duration)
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


def build_balanced_fallback_timeline(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random | None = None,
) -> MatchResult:
    """构建一定能覆盖配音时长的均衡循环时间线。

    该策略只在精准匹配找不到安全组合时启用。它不再要求素材只能使用一次，
    而是按轮次打乱并均匀复用，最后一段裁剪到目标时长，避免整批导出失败。
    """
    rng = rng or random.Random()
    usable = [asset for asset in assets if asset.can_randomize and asset.duration >= MIN_VALID_ASSET_SECONDS]
    if target_duration <= 0:
        return MatchResult(
            items=tuple(),
            target_duration=target_duration,
            original_total=0.0,
            final_total=0.0,
            score=math.inf,
            method="无效配音时长",
            fallback_required=True,
            warning="配音时长无效，无法执行自动时长适配。",
        )
    if not usable:
        return MatchResult(
            items=tuple(),
            target_duration=target_duration,
            original_total=0.0,
            final_total=0.0,
            score=math.inf,
            method="无可用素材",
            fallback_required=True,
            warning="没有探测到时长有效的随机混剪素材。",
        )

    sequence: list[VideoAsset] = []
    accumulated = 0.0
    longest = max(usable, key=lambda asset: asset.duration)
    # 按轮次打乱，保证一轮内尽量先覆盖不同素材，再进入下一轮复用。
    # 使用硬上限，防止极短素材产生几千个镜头后把工具拖死。
    theoretical = math.ceil(target_duration / max(longest.duration, MIN_VALID_ASSET_SECONDS)) + len(usable) + 4
    max_items = max(1, min(MAX_FALLBACK_ITEMS, theoretical))
    while accumulated + 1e-9 < target_duration and len(sequence) < max_items:
        cycle = list(usable)
        rng.shuffle(cycle)
        # 长素材略优先，减少镜头数量；同一轮仍会覆盖全部素材。
        cycle.sort(key=lambda asset: asset.duration + rng.random() * 0.05, reverse=True)
        if sequence and len(cycle) > 1 and cycle[0].path == sequence[-1].path:
            cycle[0], cycle[1] = cycle[1], cycle[0]
        for asset in cycle:
            sequence.append(asset)
            accumulated += asset.duration
            if accumulated + 1e-9 >= target_duration or len(sequence) >= max_items:
                break

    if accumulated + 1e-9 < target_duration:
        while accumulated + 1e-9 < target_duration and len(sequence) < MAX_FALLBACK_ITEMS:
            sequence.append(longest)
            accumulated += longest.duration

    if accumulated + 1e-9 < target_duration:
        return MatchResult(
            items=tuple(),
            target_duration=target_duration,
            original_total=accumulated,
            final_total=accumulated,
            score=math.inf,
            method="安全补齐镜头数超限",
            fallback_required=True,
            warning=(
                f"素材普遍过短，预计需要超过 {MAX_FALLBACK_ITEMS} 个镜头才能覆盖配音。"
                "已停止本章节组合，避免程序卡死；请增加较长素材。"
            ),
        )

    remaining = target_duration
    items: list[TimelineItem] = []
    for asset in sequence:
        if remaining <= 1e-9:
            break
        take = min(asset.duration, remaining)
        items.append(
            TimelineItem(
                asset=asset,
                source_duration=take,
                output_duration=take,
                playback_speed=1.0,
                trimmed=take < asset.duration - 1e-6,
            )
        )
        remaining -= take

    items = _rebalance_short_tail(items, target_duration)
    final_total = sum(item.output_duration for item in items)
    if items and abs(final_total - target_duration) > 1e-6:
        correction = target_duration - final_total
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

    duplicate_count = len(items) - len({item.asset.path for item in items})
    short_tail = bool(items and items[-1].output_duration < SHORT_TAIL_PENALTY_SECONDS)
    score = 1_000_000.0 + duplicate_count * 25.0 + len(items) * 0.5
    if short_tail:
        score += 5_000.0
    score += rng.random() * DIVERSITY_JITTER
    return MatchResult(
        items=tuple(items),
        target_duration=target_duration,
        original_total=sum(item.source_duration for item in items),
        final_total=final_total,
        score=score,
        method="安全补齐模式（自动均衡循环）",
        retry_count=MAX_RETRY_COUNT,
        fallback_required=False,
        warning="精准时长匹配未找到安全组合，已自动切换为安全补齐模式。",
    )


def build_fallback_duration_candidates(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random | None = None,
    limit: int = 60,
    deadline: float | None = None,
) -> list[MatchResult]:
    """生成多组自动补齐候选，带时间和次数保险。"""
    rng = rng or random.Random()
    deadline = deadline or (time.monotonic() + FALLBACK_SEARCH_TIME_BUDGET_SECONDS)
    results: dict[tuple, MatchResult] = {}
    attempts = max(4, min(80, int(limit) * 2))
    for _ in range(attempts):
        if time.monotonic() >= deadline:
            break
        result = build_balanced_fallback_timeline(assets, target_duration, rng)
        if result.fallback_required or not result.items:
            continue
        key = tuple(
            (
                str(item.asset.path.resolve()).casefold(),
                round(item.source_duration, 3),
            )
            for item in result.items
        )
        previous = results.get(key)
        if previous is None or result.score < previous.score:
            results[key] = result
        if len(results) >= max(1, int(limit)):
            break
    if not results and time.monotonic() < deadline:
        result = build_balanced_fallback_timeline(assets, target_duration, rng)
        if not result.fallback_required and result.items:
            results[("emergency",)] = result
    return sorted(results.values(), key=lambda result: result.score)[: max(1, int(limit))]

def select_best_duration_combination(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random | None = None,
) -> MatchResult:
    """选择安全组合；找不到时明确要求调用方回退旧逻辑。"""
    rng = rng or random.Random()
    usable = [asset for asset in assets if asset.can_randomize and asset.duration >= MIN_VALID_ASSET_SECONDS]
    if target_duration <= 0:
        return MatchResult(
            items=tuple(),
            target_duration=target_duration,
            original_total=0.0,
            final_total=0.0,
            score=math.inf,
            method="无效配音时长",
            fallback_required=True,
            warning="配音时长无效，无法执行智能时长匹配。",
        )
    if not usable:
        return MatchResult(
            items=tuple(),
            target_duration=target_duration,
            original_total=0.0,
            final_total=0.0,
            score=math.inf,
            method="无可用素材",
            fallback_required=True,
            warning="没有探测到时长有效的随机混剪素材。",
        )

    best_safe: tuple[float, list[VideoAsset], str, int] | None = None
    best_any: tuple[float, list[VideoAsset], str, int] | None = None
    deadline = time.monotonic() + CANDIDATE_SEARCH_TIME_BUDGET_SECONDS

    for retry in range(MAX_RETRY_COUNT):
        if time.monotonic() >= deadline:
            break
        candidates = build_candidate_combinations(usable, target_duration, rng, deadline=deadline)
        for combo in candidates:
            score, ordered, method = _candidate_score(combo, target_duration, rng)
            score += retry * RETRY_WEIGHT
            candidate = (score, ordered, method, retry)
            if best_any is None or score < best_any[0]:
                best_any = candidate
            if _is_safe_candidate(combo, target_duration):
                if best_safe is None or score < best_safe[0]:
                    best_safe = candidate
        if best_safe is not None:
            break

    if best_safe is not None:
        score, ordered, method, retry = best_safe
        return _build_timeline(ordered, target_duration, score, method, retry)

    # 精准匹配没有找到安全组合时，不再把错误抛给整批导出；
    # 直接切换为均衡循环的安全补齐方案。
    return build_balanced_fallback_timeline(usable, target_duration, rng)


def find_safe_duration_candidates(
    assets: list[VideoAsset],
    target_duration: float,
    rng: random.Random | None = None,
    limit: int = 60,
) -> list[MatchResult]:
    """返回多组安全时间线，供批次多样性与时长得分共同选择。"""
    rng = rng or random.Random()
    usable = [asset for asset in assets if asset.can_randomize and asset.duration >= MIN_VALID_ASSET_SECONDS]
    if target_duration <= 0 or not usable:
        return []

    best_by_assets: dict[tuple[str, ...], MatchResult] = {}
    deadline = time.monotonic() + CANDIDATE_SEARCH_TIME_BUDGET_SECONDS
    for retry in range(MAX_RETRY_COUNT):
        if time.monotonic() >= deadline:
            break
        for combo in build_candidate_combinations(usable, target_duration, rng, deadline=deadline):
            if not _is_safe_candidate(combo, target_duration):
                continue
            score, ordered, method = _candidate_score(combo, target_duration, rng)
            score += retry * RETRY_WEIGHT
            result = _build_timeline(ordered, target_duration, score, method, retry)
            key = tuple(sorted(str(item.asset.path.resolve()).casefold() for item in result.items))
            previous = best_by_assets.get(key)
            if previous is None or result.score < previous.score:
                best_by_assets[key] = result
        if len(best_by_assets) >= max(1, limit):
            break

    candidates = sorted(best_by_assets.values(), key=lambda result: result.score)
    if candidates:
        return candidates[: max(1, int(limit))]

    # 严格安全候选为空时，自动生成可覆盖配音时长的补齐候选。
    # 这些候选允许均匀复用素材，供智能降重继续挑选，不再中断导出。
    return build_fallback_duration_candidates(usable, target_duration, rng, limit=limit, deadline=time.monotonic() + FALLBACK_SEARCH_TIME_BUDGET_SECONDS)


def quantize_timeline_to_frames(result: MatchResult, fps: int) -> MatchResult:
    """把各镜头时长量化到帧，并确保总帧数等于目标时长的最近整数帧。"""
    if result.fallback_required or not result.items or fps <= 0:
        return result

    target_frames = max(1, round(result.target_duration * fps))
    raw_frames = [item.output_duration * fps for item in result.items]
    frame_counts = [max(1, math.floor(value)) for value in raw_frames]
    remaining = target_frames - sum(frame_counts)

    if remaining > 0:
        fractions = sorted(
            range(len(raw_frames)),
            key=lambda index: raw_frames[index] - math.floor(raw_frames[index]),
            reverse=True,
        )
        for offset in range(remaining):
            frame_counts[fractions[offset % len(fractions)]] += 1
    elif remaining < 0:
        removable = sorted(range(len(frame_counts)), key=lambda index: frame_counts[index], reverse=True)
        for offset in range(-remaining):
            index = removable[offset % len(removable)]
            if frame_counts[index] > 1:
                frame_counts[index] -= 1

    items = []
    for item, frames in zip(result.items, frame_counts):
        output_duration = frames / fps
        speed = item.source_duration / output_duration if output_duration > 0 else 1.0
        items.append(replace(item, output_duration=output_duration, playback_speed=speed))

    return replace(
        result,
        items=tuple(items),
        final_total=sum(item.output_duration for item in items),
    )
