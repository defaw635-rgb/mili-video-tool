from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping

from .database import Database, now_text
from .material_service import MaterialService


CORE_DIR = Path(__file__).resolve().parent.parent / "core"
if str(CORE_DIR) not in sys.path:
    sys.path.insert(0, str(CORE_DIR))

from material_tasks import TaskCancelled  # noqa: E402
from runtime_safety import kill_process_tree  # noqa: E402


def _decode_output(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "mbcs"):
        try:
            return data.decode(encoding)
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


@dataclass(slots=True)
class ActiveMaterialJob:
    job_id: str
    user_id: int
    cancel_event: threading.Event
    thread: threading.Thread


class MaterialTaskRuntime:
    """Runtime contract consumed by V1's probe/transcription services."""

    def __init__(self, manager: "MaterialJobManager", job_id: str, cancel_event: threading.Event):
        self.owner = manager
        self.job_id = job_id
        self.task_id = job_id  # V1 transcription diagnostic logger expects this name.
        self.cancel_event = cancel_event
        self._process_lock = threading.RLock()
        self._process: subprocess.Popen | None = None

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise TaskCancelled("任务已取消")

    def update(self, progress: float, message: str = "") -> None:
        self.owner._update(
            self.job_id,
            progress=max(0.0, min(1.0, float(progress))),
            current_message=str(message or ""),
        )

    def log(self, message: str) -> None:
        self.owner._write_detail(self.job_id, str(message))

    def run_process(
        self,
        command: list[str],
        log: Callable[[str], None] | None = None,
        show_command: bool = True,
    ) -> str:
        self.check_cancelled()
        command = [str(item) for item in command]
        if show_command:
            self.log("执行：" + " ".join(command))
        env = os.environ.copy()
        env["PATH"] = str(Path(command[0]).resolve().parent) + os.pathsep + env.get("PATH", "")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            creationflags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True
        process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=creationflags,
            **popen_kwargs,
        )
        with self._process_lock:
            self._process = process
        chunks: list[bytes] = []

        def drain_output() -> None:
            assert process.stdout is not None
            while True:
                chunk = process.stdout.read(8192)
                if not chunk:
                    break
                chunks.append(chunk)
                if sum(map(len, chunks)) > 1_000_000:
                    del chunks[: max(1, len(chunks) // 2)]

        reader = threading.Thread(
            target=drain_output, name=f"material-output-{self.job_id[:8]}", daemon=True
        )
        reader.start()
        try:
            while process.poll() is None:
                if self.cancel_event.is_set():
                    kill_process_tree(process)
                    reader.join(timeout=3)
                    raise TaskCancelled("任务已取消，外部处理进程已终止")
                time.sleep(0.05)
            reader.join(timeout=5)
            output = _decode_output(b"".join(chunks))
            if output.strip():
                self.owner._write_detail(self.job_id, output)
                if log:
                    log(output.strip())
            if process.returncode:
                raise RuntimeError((output.strip() or f"命令失败，返回码 {process.returncode}")[-5000:])
            return output
        finally:
            with self._process_lock:
                if self._process is process:
                    self._process = None

    def cancel(self) -> None:
        self.cancel_event.set()
        with self._process_lock:
            process = self._process
        if process and process.poll() is None:
            kill_process_tree(process)


class MaterialJobManager:
    def __init__(
        self,
        database: Database,
        service: MaterialService | None = None,
        log_dir: Path | str = "logs/material_jobs",
        runtime_dir: Path | str | None = None,
        *,
        ffmpeg_path: Path | str | None = None,
        ffprobe_path: Path | str | None = None,
        runtime_root: Path | str | None = None,
        path_service: Any = None,
        max_workers: int = 2,
        max_transcriptions: int = 1,
    ):
        self.database = database
        if service is None:
            if ffmpeg_path is None or ffprobe_path is None:
                raise ValueError("必须提供 MaterialService，或同时提供 ffmpeg_path/ffprobe_path。")
            service = MaterialService(database, ffmpeg_path, ffprobe_path, path_service)
        self.service = service
        self.log_dir = Path(log_dir)
        self.runtime_dir = Path(runtime_root or runtime_dir or "runtime/material_jobs")
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.runtime_dir.mkdir(parents=True, exist_ok=True)
        self.max_workers = max(1, min(8, int(max_workers)))
        self._slots = threading.BoundedSemaphore(self.max_workers)
        self._transcription_slots = threading.BoundedSemaphore(max(1, int(max_transcriptions)))
        self._lock = threading.RLock()
        self._active: dict[str, ActiveMaterialJob] = {}
        self._runtimes: dict[str, MaterialTaskRuntime] = {}
        self.initialize()

    def initialize(self) -> None:
        self.service.initialize()

    def recover_interrupted(self) -> int:
        rows = self.database.fetch_all(
            "SELECT id,item_id,kind FROM material_jobs WHERE status IN ('等待中','处理中')"
        )
        for row in rows:
            self.database.execute(
                """UPDATE material_jobs SET status='失败',finished_at=?,
                   message='服务器曾中断',updated_at=?,
                   error_message='服务器重启或进程异常结束，原任务已标记为失败。'
                   WHERE id=?""",
                (now_text(), now_text(), row["id"]),
            )
            if row.get("item_id"):
                self.database.execute(
                    """UPDATE material_items SET processing_status='处理失败',updated_at=?
                       WHERE id=?""",
                    (now_text(), row["item_id"]),
                )
        return len(rows)

    def _new_job(
        self,
        user_id: int,
        kind: str,
        title: str,
        *,
        material_id: str | None = None,
        input_path: str = "",
    ) -> tuple[str, MaterialTaskRuntime]:
        if material_id:
            self.service.get_material(user_id, material_id)
        # 第一版不维护一个无限增长的等待队列。只有真正占到素材任务资源
        # 的任务才会创建，避免多人同时导入/转写把主机拖死。
        if not self._slots.acquire(blocking=False):
            raise RuntimeError(
                f"当前主机正在处理 {self.max_workers} 个素材任务，请稍后再提交。"
            )
        job_id = uuid.uuid4().hex
        log_path = self.log_dir / f"{job_id}.log"
        stamp = now_text()
        self.database.execute(
            """INSERT INTO material_jobs(
               id,user_id,item_id,kind,title,status,progress,message,input_path,
               log_path,created_at,updated_at) VALUES(?,?,?,?,?,'等待中',0,'等待主机处理',?,?,?,?)""",
            (
                job_id,
                int(user_id),
                material_id,
                str(kind),
                str(title),
                str(input_path),
                str(log_path),
                stamp,
                stamp,
            ),
        )
        cancel_event = threading.Event()
        runtime = MaterialTaskRuntime(self, job_id, cancel_event)
        placeholder = threading.Thread(target=lambda: None, daemon=True)
        with self._lock:
            self._runtimes[job_id] = runtime
            self._active[job_id] = ActiveMaterialJob(job_id, int(user_id), cancel_event, placeholder)
        return job_id, runtime

    def _start(
        self,
        job_id: str,
        runtime: MaterialTaskRuntime,
        callback: Callable[[MaterialTaskRuntime, Path], Any],
        *,
        material_id: str | None = None,
        transcription: bool = False,
    ) -> str:
        thread = threading.Thread(
            target=self._run,
            args=(job_id, runtime, callback, material_id, transcription),
            name=f"material-{job_id[:8]}",
            daemon=True,
        )
        with self._lock:
            active = self._active[job_id]
            active.thread = thread
        thread.start()
        return job_id

    def submit_scan(self, user_id: int, paths: Iterable[str | Path]) -> str:
        requested = [str(value) for value in paths]
        if not requested:
            raise ValueError("请至少选择一个视频或素材文件夹。")
        job_id, runtime = self._new_job(
            user_id, "素材扫描", f"扫描 {len(requested)} 个来源", input_path="\n".join(requested)
        )

        def scan(task: MaterialTaskRuntime, _job_dir: Path) -> dict[str, Any]:
            task.update(0.02, "正在查找视频")
            files, errors = self.service.discover_video_files(requested)
            total = len(files)
            if not total:
                detail = f"；{errors[0]}" if errors else ""
                raise ValueError(f"所选位置没有找到支持的视频文件{detail}")
            success = failed = 0
            item_ids: list[str] = []
            for index, path in enumerate(files, start=1):
                task.check_cancelled()
                task.update(
                    0.05 + 0.93 * (index - 1) / max(1, total),
                    f"正在读取 {index}/{total}：{path.name}",
                )
                try:
                    item = self.service.probe_and_save(user_id, path, task)
                    item_ids.append(item["id"])
                    success += 1
                except TaskCancelled:
                    raise
                except Exception as exc:
                    failed += 1
                    errors.append(f"{path}：{exc}")
                    task.log(f"读取失败：{path}：{exc}")
            return {
                "found": total,
                "success": success,
                "failed": failed,
                "errors": errors,
                "material_ids": item_ids,
            }

        return self._start(job_id, runtime, scan)

    def submit_transcription(
        self,
        user_id: int,
        material_id: str,
        config: Mapping[str, Any] | None = None,
    ) -> str:
        item = self.service.get_material(user_id, material_id)
        job_id, runtime = self._new_job(
            user_id,
            "文案提取",
            f"提取 {item['name']} 的视频文案",
            material_id=material_id,
            input_path=item["source_path"],
        )
        self.service.set_transcript_state(user_id, material_id, "等待提取")

        def transcribe(task: MaterialTaskRuntime, job_dir: Path) -> dict[str, Any]:
            temp_audio = job_dir / "audio.wav"
            try:
                return self.service.transcribe_material(
                    user_id, material_id, config, task, temp_audio
                )
            finally:
                try:
                    temp_audio.unlink(missing_ok=True)
                except Exception:
                    pass

        return self._start(
            job_id, runtime, transcribe, material_id=material_id, transcription=True
        )

    def submit_chapter_directory_creation(
        self,
        user_id: int,
        material_id: str,
        state: Mapping[str, Any] | None = None,
    ) -> str:
        item = self.service.get_material(user_id, material_id)
        job_id, runtime = self._new_job(
            user_id,
            "章节目录",
            f"生成 {item['name']} 的章节目录",
            material_id=material_id,
            input_path=item["source_path"],
        )

        def create(task: MaterialTaskRuntime, _job_dir: Path) -> dict[str, Any]:
            task.update(0.08, "正在校验章节目录")
            task.check_cancelled()
            result = self.service.create_chapter_directories(
                user_id, material_id, state, log=task.log
            )
            task.update(0.98, result["summary"])
            return result

        return self._start(job_id, runtime, create, material_id=material_id)

    def _run(
        self,
        job_id: str,
        runtime: MaterialTaskRuntime,
        callback: Callable[[MaterialTaskRuntime, Path], Any],
        material_id: str | None,
        transcription: bool,
    ) -> None:
        job_dir = self.runtime_dir / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        acquired_general = False
        acquired_transcription = False
        try:
            acquired_general = True
            if transcription:
                while not self._transcription_slots.acquire(timeout=0.2):
                    runtime.check_cancelled()
                acquired_transcription = True
            runtime.check_cancelled()
            self._update(
                job_id,
                status="处理中",
                progress=0.01,
                current_message="任务已在主机开始运行",
                started_at=now_text(),
            )
            self._write_detail(job_id, "任务开始")
            result = callback(runtime, job_dir)
            runtime.check_cancelled()
            output_path = ""
            if isinstance(result, Mapping):
                output_path = str(result.get("project_path") or result.get("output_path") or "")
            self._update(
                job_id,
                status="已完成",
                progress=1.0,
                current_message="处理完成",
                error_message="",
                output_path=output_path,
                result_json=json.dumps(result, ensure_ascii=False, default=str),
                finished_at=now_text(),
            )
            self._write_detail(job_id, "任务完成")
        except TaskCancelled as exc:
            if material_id and transcription:
                self.service.set_transcript_state(
                    self._job_user_id(job_id), material_id, "已取消", str(exc)
                )
            self._update(
                job_id,
                status="已取消",
                current_message="任务已安全取消",
                error_message="",
                finished_at=now_text(),
            )
            self._write_detail(job_id, str(exc))
        except Exception as exc:
            message = str(exc).strip() or repr(exc)
            if material_id and transcription:
                try:
                    self.service.set_transcript_state(
                        self._job_user_id(job_id), material_id, "提取失败", message
                    )
                except Exception:
                    pass
            self._update(
                job_id,
                status="失败",
                current_message="任务执行失败",
                error_message=message,
                finished_at=now_text(),
            )
            self._write_detail(job_id, f"任务失败：{message}\n{''.join(traceback.format_exception(exc))}")
        finally:
            if material_id and not transcription:
                try:
                    current_status = self.database.fetch_one(
                        "SELECT status FROM material_jobs WHERE id=?", (job_id,)
                    )
                    item_status = "处理失败" if current_status and current_status["status"] == "失败" else "待处理"
                    self.database.execute(
                        "UPDATE material_items SET processing_status=?,updated_at=? WHERE id=?",
                        (item_status, now_text(), material_id),
                    )
                except Exception:
                    pass
            if acquired_transcription:
                self._transcription_slots.release()
            if acquired_general:
                self._slots.release()
            with self._lock:
                self._active.pop(job_id, None)
                self._runtimes.pop(job_id, None)

    def _job_user_id(self, job_id: str) -> int:
        row = self.database.fetch_one("SELECT user_id FROM material_jobs WHERE id=?", (job_id,))
        if not row:
            raise LookupError("素材任务不存在。")
        return int(row["user_id"])

    def _update(self, job_id: str, **changes: Any) -> None:
        if "current_message" in changes and "message" not in changes:
            changes["message"] = changes.pop("current_message")
        # The shared database schema stores only request/auxiliary JSON.  It is
        # also suitable for the terminal result of a material task.
        if "result_json" in changes and "parameters_json" not in changes:
            changes["parameters_json"] = changes.pop("result_json")
        allowed = {
            "status",
            "progress",
            "message",
            "error_message",
            "output_path",
            "parameters_json",
            "cancel_requested",
            "started_at",
            "finished_at",
        }
        fields: list[str] = []
        values: list[Any] = []
        for key, value in changes.items():
            if key in allowed:
                fields.append(f"{key}=?")
                values.append(value)
        if fields:
            fields.append("updated_at=?")
            values.append(now_text())
            self.database.execute(
                f"UPDATE material_jobs SET {', '.join(fields)} WHERE id=?", (*values, job_id)
            )

    def _write_detail(self, job_id: str, text: str) -> None:
        if not str(text).strip():
            return
        row = self.database.fetch_one("SELECT log_path FROM material_jobs WHERE id=?", (job_id,))
        if not row:
            return
        path = Path(row["log_path"])
        path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, path.open("a", encoding="utf-8") as stream:
            stream.write(f"[{now_text()}] {text}\n")

    @staticmethod
    def _job_row(row: dict[str, Any] | None) -> dict[str, Any] | None:
        if not row:
            return None
        result = dict(row)
        try:
            result["result"] = json.loads(result.get("parameters_json", "{}") or "{}")
        except Exception:
            result["result"] = {}
        result["current_message"] = result.get("message", "")
        result["cancel_requested"] = bool(result.get("cancel_requested"))
        return result

    def get_job(self, user_id: int, job_id: str, *, is_admin: bool = False) -> dict[str, Any]:
        row = self.database.fetch_one("SELECT * FROM material_jobs WHERE id=?", (str(job_id),))
        if not row:
            raise LookupError("素材任务不存在。")
        if int(row["user_id"]) != int(user_id) and not is_admin:
            raise PermissionError("不能查看其他员工的素材任务。")
        return self._job_row(row) or {}

    def list_jobs(
        self,
        user_id: int,
        *,
        is_admin: bool = False,
        status: str = "",
        keyword: str = "",
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        where: list[str] = [] if is_admin else ["user_id=?"]
        values: list[Any] = [] if is_admin else [int(user_id)]
        if status and status != "全部":
            where.append("status=?")
            values.append(status)
        if keyword.strip():
            where.append("(title LIKE ? OR kind LIKE ? OR input_path LIKE ? OR message LIKE ?)")
            pattern = f"%{keyword.strip()}%"
            values.extend([pattern, pattern, pattern, pattern])
        values.append(max(1, min(500, int(limit))))
        sql = "SELECT * FROM material_jobs"
        if where:
            sql += " WHERE " + " AND ".join(where)
        sql += " ORDER BY created_at DESC LIMIT ?"
        return [self._job_row(row) or {} for row in self.database.fetch_all(sql, tuple(values))]

    def read_log(
        self,
        user_id: int,
        job_id: str,
        *,
        is_admin: bool = False,
        max_chars: int = 100_000,
    ) -> str:
        job = self.get_job(user_id, job_id, is_admin=is_admin)
        path = Path(job["log_path"])
        if not path.is_file():
            return ""
        text = path.read_text(encoding="utf-8", errors="replace")
        return text[-max(1000, min(1_000_000, int(max_chars))):]

    def cancel(
        self,
        job_id: str | int,
        requester: Mapping[str, Any] | str,
        *,
        is_admin: bool = False,
    ) -> bool:
        # Public/router form: cancel(task_id, user).  Also accept the original
        # internal positional order cancel(user_id, task_id).
        if isinstance(job_id, int):
            user_id = int(job_id)
            actual_job_id = str(requester)
        else:
            actual_job_id = str(job_id)
            user_id = self._user_id(requester) if isinstance(requester, Mapping) else int(requester)
            if isinstance(requester, Mapping):
                is_admin = bool(requester.get("is_admin"))
        job = self.get_job(user_id, actual_job_id, is_admin=is_admin)
        if job["status"] not in {"等待中", "处理中"}:
            return False
        self._update(
            actual_job_id,
            cancel_requested=1,
            current_message="正在安全停止当前处理",
        )
        with self._lock:
            runtime = self._runtimes.get(actual_job_id)
        if runtime:
            runtime.cancel()
            return True
        return False

    def active_snapshot(self) -> list[dict[str, Any]]:
        with self._lock:
            ids = list(self._active)
        rows: list[dict[str, Any]] = []
        for job_id in ids:
            row = self.database.fetch_one(
                "SELECT id,user_id,kind,title,status,progress,started_at FROM material_jobs WHERE id=?",
                (job_id,),
            )
            if row:
                rows.append(row)
        return rows

    def shutdown_all(self, timeout: float = 20.0) -> None:
        with self._lock:
            active = list(self._active.values())
            runtimes = list(self._runtimes.values())
        for runtime in runtimes:
            runtime.cancel()
        deadline = time.monotonic() + max(1.0, float(timeout))
        for item in active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            item.thread.join(remaining)

    # ------------------------------------------------------------------
    # Router compatibility facade.  It keeps HTTP concerns out of the
    # service while exposing the concise method names used by materials.py.

    @staticmethod
    def _user_id(user: Mapping[str, Any] | int) -> int:
        return int(user if isinstance(user, int) else user["id"])

    def list_items(self, user_id: int, *, status: str = "", keyword: str = ""):
        return self.service.list_materials(user_id, status=status, keyword=keyword)

    def import_paths(self, user: Mapping[str, Any], paths: Iterable[str | Path]) -> dict[str, Any]:
        job_id = self.submit_scan(self._user_id(user), paths)
        return {"ok": True, "task_id": job_id, "message": "素材已加入后台读取任务。"}

    def get_item(self, user_id: int, item_id: str) -> dict[str, Any] | None:
        try:
            return self.service.get_material(user_id, item_id)
        except LookupError:
            return None

    def delete_item(self, user_id: int, item_id: str) -> bool:
        try:
            return self.service.delete_material(user_id, item_id)
        except LookupError:
            return False

    def retry_scan(self, user: Mapping[str, Any], item_id: str) -> dict[str, Any]:
        item = self.service.get_material(self._user_id(user), item_id)
        job_id = self.submit_scan(self._user_id(user), [item["source_path"]])
        return {"ok": True, "task_id": job_id, "message": "已重新提交读取任务。"}

    def owned_media_path(self, user_id: int, item_id: str, paths: Any = None) -> Path:
        item = self.service.get_material(user_id, item_id)
        path = (
            paths.validate(item["source_path"], must_exist=True, directory=False)
            if paths is not None
            else Path(item["source_path"])
        )
        if not path.is_file():
            raise FileNotFoundError("素材原文件已丢失。")
        return path

    def start_transcription(
        self, user: Mapping[str, Any], item_id: str, config: Mapping[str, Any]
    ) -> dict[str, Any]:
        job_id = self.submit_transcription(self._user_id(user), item_id, config)
        return {"ok": True, "task_id": job_id, "message": "文案提取已在后台开始。"}

    def save_transcript(self, user_id: int, item_id: str, text: str) -> dict[str, Any]:
        return self.service.save_transcript_edit(user_id, item_id, text)

    def clear_transcript(self, user_id: int, item_id: str) -> dict[str, Any]:
        return self.service.clear_transcript(user_id, item_id)

    def save_text_segments(
        self, user_id: int, item_id: str, segments: Iterable[Mapping[str, Any]]
    ) -> dict[str, Any]:
        return self.service.save_text_segments(user_id, item_id, segments)

    def generate_split_plan(
        self, user_id: int, item_id: str, settings: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.service.generate_split_plan(user_id, item_id, settings)

    def edit_split_plan(
        self, user_id: int, item_id: str, values: Mapping[str, Any]
    ) -> dict[str, Any]:
        data = dict(values)
        action = str(data.pop("action", ""))
        return self.service.apply_split_action(user_id, item_id, action, data)

    def chapter_directories(
        self,
        user_id: int,
        item_id: str,
        state: Mapping[str, Any],
        confirm: bool,
        paths: Any = None,
    ) -> dict[str, Any]:
        previous_paths = self.service.paths
        if paths is not None:
            self.service.paths = paths
        try:
            if not confirm:
                return {
                    "ok": True,
                    "confirmed": False,
                    **self.service.preview_chapter_directories(user_id, item_id, state),
                }
            # Directory creation is small, per-directory and already isolates
            # failures.  The router's confirm flag is the explicit external
            # write authorization; return the completed result synchronously.
            return {
                "ok": True,
                "confirmed": True,
                **self.service.create_chapter_directories(user_id, item_id, state),
            }
        finally:
            self.service.paths = previous_paths

    def get_settings(self, user_id: int) -> dict[str, Any]:
        return self.service.user_settings(user_id)

    def save_settings(self, user_id: int, settings: Mapping[str, Any], paths: Any = None):
        payload = dict(settings)
        for key in ("material_output_dir", "chapter_base_directory"):
            value = str(payload.get(key) or "").strip()
            if value and paths is not None:
                paths.validate(value, must_exist=False, directory=True)
        return self.service.save_user_settings(user_id, payload)

    def read_job_log(self, user_id: int, task_id: str) -> str:
        return self.read_log(user_id, task_id)

    def recover(self) -> int:
        return self.recover_interrupted()

    def shutdown(self, timeout: float = 20.0) -> None:
        self.shutdown_all(timeout)


__all__ = ["ActiveMaterialJob", "MaterialJobManager", "MaterialTaskRuntime"]
