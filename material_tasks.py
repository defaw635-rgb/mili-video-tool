# -*- coding: utf-8 -*-
"""统一、可取消并持久化的素材后台任务队列。"""
from __future__ import annotations

import json
import os
import queue
import subprocess
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable


def _decode_output(data: bytes) -> str:
    for encoding in ("utf-8", "gb18030", "mbcs"):
        try:
            return data.decode(encoding)
        except Exception:
            continue
    return data.decode("utf-8", errors="replace")


class TaskCancelled(RuntimeError):
    pass


@dataclass
class TaskRecord:
    id: str
    kind: str
    title: str
    status: str = "等待中"
    progress: float = 0.0
    message: str = ""
    input_path: str = ""
    output_path: str = ""
    created_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    updated_at: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))


class TaskRuntime:
    def __init__(self, queue_owner: "BackgroundTaskQueue", task_id: str):
        self.owner = queue_owner
        self.task_id = task_id
        self.cancel_event = threading.Event()
        self.process: subprocess.Popen | None = None

    def check_cancelled(self):
        if self.cancel_event.is_set():
            raise TaskCancelled("任务已取消")

    def update(self, progress: float, message: str = ""):
        self.owner._update(self.task_id, progress=max(0.0, min(1.0, progress)), message=message)

    def log(self, message: str):
        self.owner._emit("log", self.task_id, str(message))

    def run_process(
        self,
        command: list[str],
        log: Callable[[str], None] | None = None,
        show_command: bool = True,
    ) -> str:
        self.check_cancelled()
        command = [str(x) for x in command]
        if show_command:
            self.log("执行：" + " ".join(command))
        self.owner._write_detail(self.task_id, "执行：" + " ".join(command))
        env = os.environ.copy()
        env["PATH"] = str(Path(command[0]).resolve().parent) + os.pathsep + env.get("PATH", "")
        self.process = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=env,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        chunks: list[bytes] = []

        def drain_output():
            assert self.process is not None and self.process.stdout is not None
            while True:
                chunk = self.process.stdout.read(8192)
                if not chunk:
                    break
                chunks.append(chunk)

        reader = threading.Thread(target=drain_output, name=f"task-output-{self.task_id}", daemon=True)
        reader.start()
        while self.process.poll() is None:
            if self.cancel_event.is_set():
                self.process.terminate()
                try:
                    self.process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    self.process.kill()
                reader.join(timeout=2)
                self.process = None
                raise TaskCancelled("任务已取消，FFmpeg 进程已终止")
            time.sleep(0.04)
        reader.join(timeout=3)
        raw_output = b"".join(chunks)
        code = self.process.returncode
        output = _decode_output(raw_output)
        self.owner._write_detail(self.task_id, output)
        if output.strip() and log:
            log(output.strip())
        self.process = None
        if code:
            raise RuntimeError((output.strip() or f"命令失败，返回码 {code}")[-5000:])
        return output

    def cancel(self):
        self.cancel_event.set()


class BackgroundTaskQueue:
    def __init__(
        self,
        history_file: Path | None = None,
        workers: int = 1,
        detail_log_file: Path | None = None,
    ):
        self.history_file = Path(history_file) if history_file else None
        self.workers = max(1, min(4, int(workers)))
        self.detail_log_file = Path(detail_log_file) if detail_log_file else None
        self.records: dict[str, TaskRecord] = {}
        self.runtimes: dict[str, TaskRuntime] = {}
        self.callbacks: dict[str, Callable] = {}
        self.pending: queue.Queue = queue.Queue()
        self.events: queue.Queue = queue.Queue()
        self.lock = threading.RLock()
        self._load()
        for index in range(self.workers):
            threading.Thread(target=self._worker, name=f"material-worker-{index}", daemon=True).start()

    def _write_detail(self, task_id: str, text: str):
        if not self.detail_log_file or not str(text).strip():
            return
        try:
            with self.lock:
                self.detail_log_file.parent.mkdir(parents=True, exist_ok=True)
                with self.detail_log_file.open("a", encoding="utf-8") as handle:
                    handle.write(f"\n[{datetime.now().isoformat(timespec='seconds')}] {task_id}\n{text}\n")
        except Exception:
            pass

    def _load(self):
        if not self.history_file:
            self.records = {}
            return
        try:
            rows = json.loads(self.history_file.read_text(encoding="utf-8"))
            for row in rows:
                record = TaskRecord(**row)
                if record.status in {"等待中", "处理中"}:
                    record.status = "失败"
                    record.message = "程序上次关闭时任务尚未完成"
                self.records[record.id] = record
        except Exception:
            self.records = {}

    def _save(self):
        if not self.history_file:
            return
        self.history_file.parent.mkdir(parents=True, exist_ok=True)
        rows = [asdict(item) for item in sorted(self.records.values(), key=lambda x: x.created_at)]
        temp = self.history_file.with_suffix(".tmp")
        temp.write_text(json.dumps(rows[-500:], ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.history_file)

    def submit(
        self,
        kind: str,
        title: str,
        callback: Callable[[TaskRuntime], str | Path | None],
        *,
        input_path: str = "",
    ) -> str:
        task_id = uuid.uuid4().hex[:12]
        record = TaskRecord(id=task_id, kind=kind, title=title, input_path=input_path)
        runtime = TaskRuntime(self, task_id)
        with self.lock:
            self.records[task_id] = record
            self.runtimes[task_id] = runtime
            self.callbacks[task_id] = callback
            self._save()
        self.pending.put(task_id)
        self._emit("change", task_id, "")
        return task_id

    def _worker(self):
        while True:
            task_id = self.pending.get()
            try:
                runtime = self.runtimes[task_id]
                callback = self.callbacks[task_id]
                runtime.check_cancelled()
                self._update(task_id, status="处理中", progress=0.01)
                output = callback(runtime)
                runtime.check_cancelled()
                self._update(
                    task_id,
                    status="已完成",
                    progress=1.0,
                    output_path=str(output or self.records[task_id].output_path),
                    message="处理完成",
                )
            except TaskCancelled as exc:
                self._update(task_id, status="已取消", message=str(exc))
            except Exception as exc:
                self._update(task_id, status="失败", message=str(exc).strip() or repr(exc))
                self._emit("log", task_id, f"任务失败：{exc}")
            finally:
                with self.lock:
                    self.callbacks.pop(task_id, None)
                self.pending.task_done()

    def _update(self, task_id: str, **changes):
        with self.lock:
            record = self.records[task_id]
            for key, value in changes.items():
                setattr(record, key, value)
            record.updated_at = datetime.now().isoformat(timespec="seconds")
            self._save()
        self._emit("change", task_id, "")

    def _emit(self, kind: str, task_id: str, message: str):
        self.events.put((kind, task_id, message))

    def cancel(self, task_id: str) -> bool:
        runtime = self.runtimes.get(task_id)
        if not runtime:
            return False
        runtime.cancel()
        self._update(task_id, message="正在取消…")
        return True

    def retry(self, task_id: str) -> str:
        raise RuntimeError("程序重启后的历史任务不保留执行参数，请从素材页重新提交。")

    def list_records(self, status: str = "", keyword: str = "") -> list[TaskRecord]:
        keyword = keyword.strip().lower()
        rows = list(self.records.values())
        if status and status != "全部":
            rows = [x for x in rows if x.status == status]
        if keyword:
            rows = [
                x for x in rows
                if keyword in f"{x.title} {x.kind} {x.input_path} {x.output_path} {x.message}".lower()
            ]
        return sorted(rows, key=lambda x: x.created_at, reverse=True)

    def shutdown(self):
        for runtime in list(self.runtimes.values()):
            runtime.cancel()
