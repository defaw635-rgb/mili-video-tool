from __future__ import annotations

import json
import re
import threading
import traceback
import uuid
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from .database import Database, now_text
from .mixer_service import MixerCancelled, MixerService


class ServerBusyError(RuntimeError):
    pass


@dataclass
class ActiveJob:
    job_id: str
    user_id: int
    cancel_event: threading.Event
    thread: threading.Thread


def safe_name(value: str) -> str:
    cleaned = re.sub(r"[^\w\-\u4e00-\u9fff]+", "_", str(value), flags=re.UNICODE).strip("_")
    return cleaned[:30] or "用户"


class JobManager:
    def __init__(self, database: Database, mixer_service: MixerService, log_dir: Path):
        self.database = database
        self.mixer_service = mixer_service
        self.log_dir = Path(log_dir)
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._active: dict[str, ActiveJob] = {}

    def max_concurrent(self) -> int:
        return max(1, int(self.database.server_setting("max_concurrent_jobs", 3)))

    def ffmpeg_threads(self) -> int:
        return max(1, int(self.database.server_setting("ffmpeg_threads_per_job", 4)))

    def recover_interrupted(self) -> int:
        rows = self.database.fetch_all("SELECT id FROM jobs WHERE status IN ('准备中', '运行中')")
        if not rows:
            return 0
        stamp = now_text()
        for row in rows:
            self.database.execute(
                """UPDATE jobs SET status='失败', finished_at=?, current_message='服务器曾中断',
                   error_message='服务器重启或进程异常结束，原任务已标记为失败，请检查输出后重新提交。'
                   WHERE id=?""",
                (stamp, row["id"]),
            )
        return len(rows)

    def active_snapshot(self) -> list[str]:
        with self._lock:
            return list(self._active)

    def reserve(self, user: dict[str, Any], request: dict[str, Any]) -> str:
        with self._lock:
            if len(self._active) >= self.max_concurrent():
                raise ServerBusyError(
                    f"当前主机已有 {len(self._active)} 个混剪任务运行，已达到上限。请稍后重新提交。"
                )
            job_id = uuid.uuid4().hex
            timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            output_root = Path(request["requested_output_path"])
            output_dir = output_root / f"{timestamp}_{safe_name(user['username'])}_{job_id[:8]}"
            request = {**request, "output_path": str(output_dir)}
            log_path = self.log_dir / f"{job_id}.log"
            stamp = now_text()
            self.database.execute(
                """INSERT INTO jobs(
                   id,user_id,username_snapshot,project_name,project_path,output_path,requested_output_path,
                   versions,status,progress_total,log_path,settings_json,created_at)
                   VALUES (?,?,?,?,?,?,?,?,? ,?,?,?,?)""",
                (
                    job_id, user["id"], user["username"], Path(request["project_path"]).name,
                    request["project_path"], request["output_path"], request["requested_output_path"],
                    int(request["versions"]), "准备中", int(request["versions"]), str(log_path),
                    json.dumps(request, ensure_ascii=False), stamp,
                ),
            )
            cancel_event = threading.Event()
            thread = threading.Thread(target=lambda: None, daemon=True, name=f"mixer-{job_id[:8]}")
            self._active[job_id] = ActiveJob(job_id, int(user["id"]), cancel_event, thread)
            return job_id

    def start(self, job_id: str) -> None:
        with self._lock:
            active = self._active.get(job_id)
            row = self.database.fetch_one("SELECT settings_json FROM jobs WHERE id=?", (job_id,))
            if not active or not row:
                raise RuntimeError("任务预留信息不存在。")
            request = json.loads(row["settings_json"])
            thread = threading.Thread(
                target=self._run, args=(job_id, request, active.cancel_event),
                daemon=True, name=f"mixer-{job_id[:8]}",
            )
            active.thread = thread
            thread.start()

    def release_reservation(self, job_id: str, message: str) -> None:
        with self._lock:
            self._active.pop(job_id, None)
        self.database.execute(
            "UPDATE jobs SET status='失败', finished_at=?, current_message='任务创建失败', error_message=? WHERE id=?",
            (now_text(), message, job_id),
        )

    def submit(self, user: dict[str, Any], request: dict[str, Any]) -> str:
        job_id = self.reserve(user, request)
        self.start(job_id)
        return job_id

    def _run(self, job_id: str, request: dict[str, Any], cancel_event: threading.Event) -> None:
        log_path = self.log_dir / f"{job_id}.log"
        log_lock = threading.Lock()

        def log(message: str) -> None:
            line = f"[{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}] {message}"
            with log_lock:
                with log_path.open("a", encoding="utf-8") as stream:
                    stream.write(line + "\n")

        def progress(**changes: Any) -> None:
            mapping = {
                "current": "progress_current", "total": "progress_total", "item": "current_item",
                "message": "current_message", "success": "success_count", "failure": "failure_count",
            }
            fields, values = [], []
            for key, value in changes.items():
                if key in mapping:
                    fields.append(f"{mapping[key]}=?")
                    values.append(value)
            if fields:
                self.database.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE id=?", (*values, job_id))

        self.database.execute(
            "UPDATE jobs SET status='运行中', started_at=?, current_message='任务已在主机开始运行' WHERE id=?",
            (now_text(), job_id),
        )
        log(f"任务启动，FFmpeg 每任务线程数：{self.ffmpeg_threads()}")
        try:
            result = self.mixer_service.run(
                job_id, request, cancel_event, log, progress, self.ffmpeg_threads()
            )
            errors = "\n".join(result.get("errors") or [])
            self.database.execute(
                """UPDATE jobs SET status=?, success_count=?, failure_count=?, progress_current=?,
                   finished_at=?, current_message=?, error_message=? WHERE id=?""",
                (
                    result["status"], result["success"], result["failure"], int(request["versions"]),
                    now_text(), f"任务结束：成功 {result['success']}，失败 {result['failure']}", errors, job_id,
                ),
            )
            log(f"任务结束：{result['status']}，成功 {result['success']}，失败 {result['failure']}。")
        except MixerCancelled as exc:
            self.database.execute(
                """UPDATE jobs SET status='已取消', finished_at=?, current_message='任务已安全取消',
                   error_message='' WHERE id=?""", (now_text(), job_id)
            )
            log(str(exc))
        except Exception as exc:
            message = str(exc).strip() or repr(exc)
            self.database.execute(
                """UPDATE jobs SET status='失败', finished_at=?, current_message='任务执行失败',
                   error_message=? WHERE id=?""", (now_text(), message, job_id)
            )
            log(f"任务失败：{message}\n{''.join(traceback.format_exception(exc))}")
        finally:
            with self._lock:
                self._active.pop(job_id, None)

    def shutdown_all(self, timeout: float = 20.0) -> None:
        """服务器正常关闭时通知所有任务，并等待 FFmpeg 进程树完成清理。"""
        with self._lock:
            active = list(self._active.values())
        for item in active:
            item.cancel_event.set()
            self.database.execute(
                "UPDATE jobs SET cancel_requested=1, current_message='服务器正在关闭，任务安全停止中' WHERE id=?",
                (item.job_id,),
            )
        deadline = time.monotonic() + max(1.0, float(timeout))
        for item in active:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            item.thread.join(remaining)

    def cancel(self, job_id: str, requester: dict[str, Any]) -> bool:
        row = self.database.fetch_one("SELECT user_id, status FROM jobs WHERE id=?", (job_id,))
        if not row:
            return False
        if int(row["user_id"]) != int(requester["id"]) and not requester["is_admin"]:
            raise PermissionError("不能取消其他员工的任务。")
        if row["status"] not in {"准备中", "运行中"}:
            return False
        self.database.execute(
            "UPDATE jobs SET cancel_requested=1, current_message='正在安全停止当前处理' WHERE id=?", (job_id,)
        )
        with self._lock:
            active = self._active.get(job_id)
            if active:
                active.cancel_event.set()
                return True
        return False
