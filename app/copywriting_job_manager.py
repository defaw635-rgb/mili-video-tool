from __future__ import annotations

import json
import hashlib
import re
import threading
import traceback
from concurrent.futures import Future, ThreadPoolExecutor
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, Callable, Mapping

from .copywriting_ai import AIProvider
from .copywriting_service import CopywritingService, now_text, safe_name
from .copywriting_sync_service import CopywritingSyncService
from .copywriting_tts import EdgeTTSProvider


class CopywritingJobManager:
    def __init__(self, service: CopywritingService, ai: AIProvider, tts: EdgeTTSProvider, sync: CopywritingSyncService, log_dir: Path, preview_dir: Path):
        self.service = service
        self.ai = ai
        self.tts = tts
        self.sync = sync
        self.log_dir = Path(log_dir)
        self.preview_dir = Path(preview_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="copywriting")
        self._active: dict[str, tuple[Future, threading.Event]] = {}
        self._lock = threading.RLock()

    def recover_interrupted(self) -> int:
        rows = self.service.database.fetch_all("SELECT id FROM copy_tasks WHERE status IN ('等待中','处理中')")
        for row in rows:
            self.service.update_task(row["id"], status="已中断", error_message="服务重启，任务已安全中断。", finished_at=now_text())
        return len(rows)

    def _log(self, task_id: str, message: str) -> None:
        path = self.log_dir / f"{task_id}.log"
        with path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{now_text()}] {message}\n")

    def _start(self, user_id: int, project_id: str, kind: str, parameters: Mapping[str, Any], worker: Callable) -> str:
        task_id = self.service.create_task(user_id, project_id, kind, parameters)
        cancel = threading.Event()
        future = self._executor.submit(self._run, task_id, cancel, worker)
        with self._lock:
            self._active[task_id] = (future, cancel)
        return task_id

    def _run(self, task_id: str, cancel: threading.Event, worker: Callable) -> None:
        self.service.update_task(task_id, status="处理中", started_at=now_text(), message="任务已开始")
        self._log(task_id, "任务已开始")
        try:
            result = worker(task_id, cancel)
            if cancel.is_set():
                self.service.update_task(task_id, status="已取消", message="用户已取消", finished_at=now_text())
                self._log(task_id, "任务已取消")
            else:
                status = "部分失败" if result.get("failures") else "已完成"
                self.service.update_task(task_id, status=status, progress=1, message=result.get("message", "处理完成"), result_json=result, finished_at=now_text())
                self._log(task_id, result.get("message", "任务完成"))
        except Exception as exc:
            self.service.update_task(task_id, status="失败", error_message=str(exc), message="任务失败", finished_at=now_text())
            self._log(task_id, f"任务失败：{exc}\n{traceback.format_exc()}")
        finally:
            with self._lock:
                self._active.pop(task_id, None)

    def _progress(self, task_id: str, current: int, total: int, message: str) -> None:
        self.service.update_task(task_id, progress=current / max(1, total), message=message)
        self._log(task_id, message)

    def submit_rewrite(self, user_id: int, project_id: str, version_ids: list[str], segment_ids: list[str], style: str, audience: str, length_mode: str) -> str:
        info = self.ai.info()
        if not info.available:
            raise RuntimeError(info.message)
        params = {"version_ids": version_ids, "segment_ids": segment_ids, "style": style, "audience": audience, "length_mode": length_mode, "provider": info.name, "model": info.model}

        def worker(task_id: str, cancel: threading.Event):
            project = self.service.get_project(user_id, project_id)
            versions = [item for item in project["versions"] if item["id"] in version_ids and not item["is_locked"]]
            jobs = [(version, cell) for version in versions for cell in version["segments"] if not segment_ids or cell["segment_id"] in segment_ids]
            failures: list[str] = []
            generated_by_segment: dict[str, list[str]] = {}
            for index, (version, cell) in enumerate(jobs, 1):
                if cancel.is_set():
                    break
                source = next(row["original_text"] for row in project["segments"] if row["id"] == cell["segment_id"])
                try:
                    version_number = int(version.get("version_number") or 2)
                    variation = (
                        "版本2方向：大幅重构句型和用词，优先从新的口播开头切入，信息顺序可调整"
                        if version_number == 2
                        else "版本3方向：换一个叙述视角和表达顺序，开头、承接和收尾都要与版本2明显不同"
                    )
                    previous = generated_by_segment.get(cell["segment_id"], [])
                    avoid = ""
                    if previous:
                        avoid = f"；必须避开已生成版本的表达：{previous[-1][:400]}"
                    prompt_style = f"{style}；长度要求：{length_mode}；{variation}{avoid}"
                    compact_source = re.sub(r"\s+", "", source)
                    source_length = max(1, len(compact_source))
                    if "稍短" in length_mode:
                        min_length, max_length = max(1, int(source_length * 0.55)), max(2, int(source_length * 1.05))
                    elif "稍长" in length_mode:
                        min_length, max_length = max(1, int(source_length * 0.90)), max(2, int(source_length * 1.55))
                    else:
                        min_length, max_length = max(1, int(source_length * 0.72)), max(2, int(source_length * 1.30))
                    if source_length <= 12:
                        min_length, max_length = max(1, int(source_length * 0.50)), max(2, int(source_length * 1.80))
                    source_characters = set(re.findall(r"[\u4e00-\u9fffA-Za-z]", compact_source))
                    source_numbers = set(re.findall(r"\d+(?:\.\d+)?", compact_source))
                    candidates: list[str] = []
                    rejected: list[str] = []
                    for attempt in range(3):
                        strengthened = prompt_style
                        if attempt:
                            strengthened += "；上一次结果未通过忠实度或长度检查，这次必须只围绕原文改写，严禁添加新对象或新事实"
                        strengthened += f"；输出必须控制在 {min_length}～{max_length} 字"
                        candidate = self.ai.rewrite(source, style=strengthened, audience=audience).strip()
                        compact_candidate = re.sub(r"\s+", "", candidate)
                        candidate_characters = set(re.findall(r"[\u4e00-\u9fffA-Za-z]", compact_candidate))
                        candidate_numbers = set(re.findall(r"\d+(?:\.\d+)?", compact_candidate))
                        character_overlap = (
                            len(source_characters & candidate_characters) / max(1, len(source_characters))
                        )
                        numbers_preserved = candidate_numbers == source_numbers
                        valid = (
                            bool(candidate)
                            and min_length <= len(compact_candidate) <= max_length
                            and character_overlap >= 0.25
                            and numbers_preserved
                        )
                        if valid:
                            candidates.append(candidate)
                        else:
                            rejected.append(
                                f"第{attempt + 1}次：{len(compact_candidate)}字/要求{min_length}-{max_length}字，关键词保留{character_overlap:.0%}"
                            )
                        comparisons = [source, *previous]
                        if valid and max((SequenceMatcher(None, candidate, item).ratio() for item in comparisons if item), default=0) < 0.78:
                            break
                    if not candidates:
                        raise RuntimeError("AI 连续返回跑题或长度异常内容，已拦截且未覆盖原文（" + "；".join(rejected) + "）")
                    value = min(
                        candidates,
                        key=lambda item: max(
                            (SequenceMatcher(None, item, other).ratio() for other in [source, *previous] if other),
                            default=0,
                        ),
                    )
                    self.service.update_version_segment(user_id, version["id"], cell["segment_id"], value)
                    generated_by_segment.setdefault(cell["segment_id"], []).append(value)
                except Exception as exc:
                    failures.append(f"{version['name']} / {cell['name']}：{exc}")
                self._progress(task_id, index, len(jobs), f"正在改写 {index}/{len(jobs)}")
            all_ai_versions = {item["id"] for item in project["versions"] if not item["is_locked"]}
            complete = not failures and not segment_ids and set(version_ids) == all_ai_versions
            self.service.update_project(user_id, project_id, {"current_step": 3, "status": "改写完成" if not failures else "改写部分失败", "settings": {"rewrite_style": style, "audience": audience, "length_mode": length_mode, "rewrite_outdated": not complete, "voice_outdated": True}})
            return {"message": f"已完成 {len(jobs) - len(failures)}/{len(jobs)} 条改写", "failures": failures}

        return self._start(user_id, project_id, "AI改写", params, worker)

    def submit_tts(self, user_id: int, project_id: str, version_ids: list[str], segment_ids: list[str], targets: list[str], voice_id: str, speed: float, **options) -> str:
        if hasattr(self.tts, "synthesize_raw"):
            from .tts_workflow import submit
            return submit(self, user_id, project_id, version_ids, segment_ids, targets, voice_id, speed, **options)
        if not self.tts.info()["available"]:
            raise RuntimeError(self.tts.info()["message"])
        params = {"version_ids": version_ids, "segment_ids": segment_ids, "targets": targets, "voice_id": voice_id, "speed": speed, "provider": self.tts.name}

        def worker(task_id: str, cancel: threading.Event):
            project = self.service.get_project(user_id, project_id)
            versions = [item for item in project["versions"] if item["id"] in version_ids]
            target_pairs = {tuple(value.split(":", 1)) for value in targets if ":" in value}
            jobs = [
                (version, cell) for version in versions for cell in version["segments"]
                if (not target_pairs and (not segment_ids or cell["segment_id"] in segment_ids))
                or (version["id"], cell["segment_id"]) in target_pairs
            ]
            failures: list[str] = []
            generated = 0
            voice_name = next((item["name"] for item in self.tts.voices() if item["id"] == voice_id), voice_id)
            provider_name = (
                self.tts.provider_name(voice_id)
                if hasattr(self.tts, "provider_name")
                else self.tts.name
            )
            prepared: list[dict[str, Any]] = []
            for version, cell in jobs:
                if cancel.is_set():
                    break
                folder = self.service.segment_directory(user_id, project_id, version, cell)
                (folder / "script.txt").write_text(cell["text"], encoding="utf-8")
                output = folder / "voice.wav"
                metadata_path = folder / "metadata.json"
                try:
                    previous_metadata = json.loads(metadata_path.read_text(encoding="utf-8")) if metadata_path.is_file() else {}
                except Exception:
                    previous_metadata = {}
                metadata = {
                    "project_name": project["title"], "copy_project_id": project_id,
                    "version_id": version["id"], "version": version["version_number"],
                    "segment_id": cell["segment_id"], "segment_index": cell["sort_order"],
                    "segment_name": cell["name"], "script": cell["text"],
                    "voice_provider": provider_name, "voice_id": voice_id, "voice_name": voice_name,
                    "speed": speed, "audio_path": str(output),
                    "created_at": previous_metadata.get("created_at") or now_text(), "updated_at": now_text(),
                }
                prepared.append({
                    "version": version, "cell": cell, "output": output,
                    "metadata_path": metadata_path, "metadata": metadata,
                })

            batch_errors: dict[str, str] | None = None
            if prepared and hasattr(self.tts, "synthesize_many") and not cancel.is_set():
                self._progress(task_id, 0, len(prepared), "正在加载真人感模型并批量生成配音，请稍候…")
                try:
                    batch_errors = self.tts.synthesize_many(
                        [(item["cell"]["text"], voice_id, speed, item["output"]) for item in prepared]
                    )
                except Exception as exc:
                    batch_errors = {str(item["output"]): str(exc) for item in prepared}

            for index, item in enumerate(prepared, 1):
                if cancel.is_set():
                    break
                version, cell = item["version"], item["cell"]
                output, metadata_path, metadata = item["output"], item["metadata_path"], item["metadata"]
                try:
                    if batch_errors is None:
                        self.tts.synthesize(cell["text"], voice_id, speed, output)
                    elif batch_errors.get(str(output)):
                        raise RuntimeError(batch_errors[str(output)])
                    elif not output.is_file():
                        raise RuntimeError("配音文件未生成。")
                    metadata["status"] = "已完成"
                    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
                    self.service.record_voice(project_id, version["id"], cell["segment_id"], provider_name, voice_id, speed, output)
                    generated += 1
                except Exception as exc:
                    metadata.update({"status": "失败", "error": str(exc)})
                    metadata_path.write_text(json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8")
                    failures.append(f"{version['name']} / {cell['name']}：{exc}")
                    self.service.record_voice(project_id, version["id"], cell["segment_id"], provider_name, voice_id, speed, output, "失败", str(exc))
                self._progress(task_id, index, len(prepared), f"正在整理配音 {index}/{len(prepared)}")
            all_versions = {item["id"] for item in project["versions"]}
            complete = not failures and not segment_ids and not target_pairs and set(version_ids) == all_versions
            self.service.update_project(user_id, project_id, {"current_step": 4, "status": "配音完成" if not failures else "配音部分失败", "settings": {"voice_id": voice_id, "speed": speed, "voice_outdated": not complete}})
            self.service.write_project_files(user_id, project_id)
            return {"message": f"已生成 {generated}/{len(jobs)} 条配音", "generated": generated, "failures": failures}

        return self._start(user_id, project_id, "AI配音", params, worker)

    def submit_sync(self, user_id: int, project_id: str, version_ids: list[str], source_project_path: str) -> str:
        params = {"version_ids": version_ids, "source_project_path": source_project_path}

        def worker(task_id: str, cancel: threading.Event):
            results: list[dict[str, Any]] = []
            failures: list[str] = []
            if not cancel.is_set():
                try:
                    results.append(self.sync.sync_versions(user_id, project_id, version_ids, source_project_path))
                except Exception as exc:
                    failures.append(str(exc))
                self._progress(task_id, 1, 1, "正在合并各分镜配音并同步混剪项目")
            self.service.update_project(user_id, project_id, {"current_step": 5, "status": "已同步" if not failures else "同步部分失败"})
            return {"message": "已生成 1 个多版本配音池混剪项目" if results else "同步失败", "projects": results, "failures": failures}

        return self._start(user_id, project_id, "同步混剪", params, worker)

    def preview(self, user_id: int, text: str, voice_id: str, speed: float) -> Path:
        sample = text or "你好，这里是奇凡智剪工作台免费音色试听。"
        digest = hashlib.sha256(f"{voice_id}|{speed}|{sample}".encode("utf-8")).hexdigest()[:16]
        voice_key = safe_name(voice_id, "voice", 100).replace(" ", "_")
        target = self.preview_dir / str(user_id) / f"{voice_key}_{str(speed).replace('.', '_')}_{digest}.wav"
        return target if target.is_file() else self.tts.synthesize(sample, voice_id, speed, target)

    def cancel(self, user_id: int, task_id: str) -> bool:
        self.service.task(user_id, task_id)
        with self._lock:
            active = self._active.get(task_id)
        if not active:
            return False
        active[1].set()
        self.service.update_task(task_id, cancel_requested=1, message="正在取消")
        return True

    def read_log(self, user_id: int, task_id: str) -> str:
        self.service.task(user_id, task_id)
        path = self.log_dir / f"{task_id}.log"
        return path.read_text(encoding="utf-8", errors="replace")[-200_000:] if path.is_file() else "暂时还没有日志。"

    def shutdown(self) -> None:
        with self._lock:
            for _, cancel in self._active.values():
                cancel.set()
        self._executor.shutdown(wait=False, cancel_futures=True)
