from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.config import ServerConfig
from app.main import create_app
from app.mixer_service import MixerCancelled
from app.path_service import PathService


class FakeMixerService:
    """不调用真实 FFmpeg，但保留后台运行、并发、取消和隔离语义。"""

    def __init__(self):
        self.release = threading.Event()
        self.started: dict[str, threading.Event] = {}
        self.requests: dict[str, dict] = {}
        self.cancelled: set[str] = set()
        self.lock = threading.Lock()

    def scan(self, project_path: Path, log=None):
        return {
            "name": Path(project_path).name,
            "path": str(project_path),
            "bgms": [],
            "chapters": [
                {"name": "1-场景", "path": str(Path(project_path) / "1-场景"), "video_count": 2, "audio_count": 1},
                {"name": "2-展示", "path": str(Path(project_path) / "2-展示"), "video_count": 3, "audio_count": 0},
            ],
        }

    def run(self, job_id, request, cancel_event, log, progress, ffmpeg_threads):
        with self.lock:
            self.requests[job_id] = json.loads(json.dumps(request, ensure_ascii=False))
            event = self.started.setdefault(job_id, threading.Event())
        event.set()
        log(f"mock 开始，线程数 {ffmpeg_threads}")
        progress(current=0, total=request["versions"], item=1, message="mock 正在处理")
        deadline = time.monotonic() + 5
        while not self.release.is_set() and time.monotonic() < deadline:
            if cancel_event.is_set():
                self.cancelled.add(job_id)
                raise MixerCancelled("mock 已取消")
            time.sleep(0.01)
        if cancel_event.is_set():
            self.cancelled.add(job_id)
            raise MixerCancelled("mock 已取消")
        output = Path(request["output_path"])
        output.mkdir(parents=True, exist_ok=True)
        (output / "mock_result.txt").write_text(job_id, encoding="utf-8")
        progress(
            current=request["versions"], total=request["versions"], item=request["versions"],
            success=request["versions"], failure=0, message="mock 已完成",
        )
        return {"status": "已完成", "success": request["versions"], "failure": 0, "errors": []}


class WebPlatformTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parent.parent
        self.temp = tempfile.TemporaryDirectory(prefix="web_test_", dir=base / "tests")
        self.root = Path(self.temp.name)
        self.project = self.root / "共享素材" / "项目A"
        self.output = self.root / "共享输出"
        (self.project / "1-场景").mkdir(parents=True)
        (self.project / "2-展示").mkdir(parents=True)
        self.output.mkdir(parents=True)
        ffmpeg = self.root / "ffmpeg.exe"
        ffprobe = self.root / "ffprobe.exe"
        ffmpeg.write_bytes(b"mock")
        ffprobe.write_bytes(b"mock")
        config = ServerConfig(
            base_dir=base,
            database_path=self.root / "test.db",
            log_dir=self.root / "logs",
            runtime_dir=self.root / "runtime",
            ffmpeg_path=ffmpeg,
            ffprobe_path=ffprobe,
            host="127.0.0.1",
            port=8000,
            allowed_roots=(str(self.root),),
            include_local_drives=False,
            session_hours=12,
            max_concurrent_jobs=2,
            ffmpeg_threads_per_job=2,
        )
        self.mixer = FakeMixerService()
        self.app = create_app(config, mixer_service=self.mixer)
        self.db = self.app.state.services.database
        self.auth = self.app.state.services.auth
        self.auth.create_user("admin_user", "AdminPass88", True)
        self.auth.create_user("xiaowang", "WangPass88", False)
        self.auth.create_user("xiaoli", "LiPass888", False)
        self.admin = TestClient(self.app)
        self.wang = TestClient(self.app)
        self.li = TestClient(self.app)
        self.admin_csrf = self.login(self.admin, "admin_user", "AdminPass88")
        self.wang_csrf = self.login(self.wang, "xiaowang", "WangPass88")
        self.li_csrf = self.login(self.li, "xiaoli", "LiPass888")

    def tearDown(self):
        self.mixer.release.set()
        deadline = time.monotonic() + 3
        while self.app.state.services.jobs.active_snapshot() and time.monotonic() < deadline:
            time.sleep(0.02)
        self.admin.close()
        self.wang.close()
        self.li.close()
        self.temp.cleanup()

    @staticmethod
    def login(client: TestClient, username: str, password: str) -> str:
        response = client.post("/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]

    @staticmethod
    def headers(csrf: str) -> dict[str, str]:
        return {"X-CSRF-Token": csrf}

    def payload(self, versions=1, crf=6, fixed_pick=1):
        return {
            "project_path": str(self.project),
            "requested_output_path": str(self.output),
            "versions": versions,
            "width": 1080,
            "height": 1920,
            "fps": 30,
            "crf": crf,
            "random_seed": 42,
            "bgm_volume": 0.18,
            "bgm_same": True,
            "bgm_start_chapter": 1,
            "chapter_rules": {
                "1-场景": {"mode": "为配音填充画面", "distribution_mode": "智能降重", "pick_count": 1},
                "2-展示": {"mode": "无配音 固定素材数", "distribution_mode": "严格均衡", "pick_count": fixed_pick},
            },
        }

    def wait_started(self, job_id: str):
        deadline = time.monotonic() + 3
        while job_id not in self.mixer.started and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertIn(job_id, self.mixer.started)
        self.assertTrue(self.mixer.started[job_id].wait(1))

    def wait_status(self, client: TestClient, job_id: str, expected: set[str]):
        deadline = time.monotonic() + 4
        last = None
        while time.monotonic() < deadline:
            response = client.get(f"/api/jobs/{job_id}")
            if response.status_code == 200:
                last = response.json()
                if last["status"] in expected:
                    return last
            time.sleep(0.02)
        self.fail(f"任务未进入 {expected}，最后状态：{last}")

    def test_login_pages_and_password_hash(self):
        self.assertEqual(self.wang.get("/").status_code, 200)
        anonymous = TestClient(self.app)
        self.assertEqual(anonymous.get("/", follow_redirects=False).status_code, 303)
        user = self.db.fetch_one("SELECT password_hash FROM users WHERE username='xiaowang'")
        self.assertTrue(user["password_hash"].startswith("pbkdf2_sha256$"))
        self.assertNotIn("WangPass88", user["password_hash"])

    def test_path_browse_allows_root_and_blocks_escape(self):
        allowed = self.wang.get("/api/paths/browse", params={"path": str(self.root)})
        self.assertEqual(allowed.status_code, 200, allowed.text)
        escaped = str(self.root / ".." / "outside")
        blocked = self.wang.get("/api/paths/browse", params={"path": escaped})
        self.assertEqual(blocked.status_code, 400)
        self.assertIn("不在管理员允许", blocked.text)

    def test_path_permission_error_returns_clear_message_instead_of_500(self):
        with patch("app.path_service.os.scandir", side_effect=PermissionError("access denied")):
            response = self.wang.get("/api/paths/browse", params={"path": str(self.root)})
        self.assertEqual(response.status_code, 400, response.text)
        self.assertIn("连接NAS.cmd", response.text)

    def test_admin_can_update_storage_roots_and_employees_cannot(self):
        extra = self.root / "另一个共享目录"
        extra.mkdir()
        denied = self.wang.put(
            "/api/admin/storage",
            headers=self.headers(self.wang_csrf),
            json={"allowed_roots": [str(self.root), str(extra)]},
        )
        self.assertEqual(denied.status_code, 403)

        updated = self.admin.put(
            "/api/admin/storage",
            headers=self.headers(self.admin_csrf),
            json={"allowed_roots": [str(self.root), str(extra)]},
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        self.assertEqual(len(updated.json()["configured_roots"]), 2)
        self.assertEqual(
            self.db.server_setting("allowed_roots", []),
            list(self.app.state.services.paths.configured_roots),
        )
        status = self.admin.get("/api/admin/storage")
        self.assertEqual(status.status_code, 200, status.text)
        self.assertEqual(status.json()["accessible_count"], status.json()["total_count"])

    def test_path_browse_keeps_dot_and_locked_directories_with_status(self):
        dot_folder = self.root / ".hidden-materials"
        locked_folder = self.root / "locked-materials"
        dot_folder.mkdir()
        locked_folder.mkdir()
        original_probe = PathService._probe_directory

        def probe(value: str):
            if Path(value).name == locked_folder.name:
                return False, "服务器账号没有权限访问该目录"
            return original_probe(value)

        with patch.object(PathService, "_probe_directory", side_effect=probe):
            response = self.wang.get("/api/paths/browse", params={"path": str(self.root)})

        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        folders = {item["name"]: item for item in payload["folders"]}
        self.assertIn(dot_folder.name, folders)
        self.assertTrue(folders[dot_folder.name]["accessible"])
        self.assertIn(locked_folder.name, folders)
        self.assertFalse(folders[locked_folder.name]["accessible"])
        self.assertIn("没有权限", folders[locked_folder.name]["error"])
        self.assertEqual(payload["folder_count"], len(payload["folders"]))
        self.assertEqual(payload["skipped_count"], 0)
        self.assertTrue(any(locked_folder.name in warning for warning in payload["warnings"]))

    def test_path_browse_skips_only_broken_entry_and_keeps_following_entries(self):
        root = self.root

        class Entry:
            def __init__(self, name: str, broken: bool = False):
                self.name = name
                self.path = str(root / name)
                self.broken = broken

            def is_dir(self, *, follow_symlinks: bool = True):
                if self.broken and follow_symlinks:
                    raise OSError("broken reparse target")
                return not self.broken

        class Entries:
            def __enter__(self):
                return iter((Entry("first"), Entry("broken", True), Entry("last")))

            def __exit__(self, exc_type, exc, traceback):
                return False

        with (
            patch("app.path_service.os.scandir", return_value=Entries()),
            patch.object(PathService, "_probe_directory", return_value=(True, None)),
        ):
            payload = self.app.state.services.paths.browse(str(self.root))

        self.assertEqual([item["name"] for item in payload["folders"]], ["first", "last"])
        self.assertEqual(payload["folder_count"], 2)
        self.assertEqual(payload["skipped_count"], 1)
        self.assertTrue(any("broken" in warning for warning in payload["warnings"]))

    def test_path_files_lists_video_formats_and_subfolders(self):
        media_folder = self.root / "media-library"
        child = media_folder / ".archive"
        child.mkdir(parents=True)
        (media_folder / "clip.MP4").write_bytes(b"video")
        (media_folder / "clip.ts").write_bytes(b"transport")
        (media_folder / "notes.txt").write_text("ignore", encoding="utf-8")

        response = self.wang.get("/api/paths/files", params={"path": str(media_folder)})
        self.assertEqual(response.status_code, 200, response.text)
        payload = response.json()
        self.assertEqual([item["name"] for item in payload["files"]], ["clip.MP4", "clip.ts"])
        self.assertEqual(payload["count"], 2)
        self.assertEqual(payload["file_count"], 2)
        self.assertEqual(payload["folder_count"], 1)
        self.assertEqual(payload["folders"][0]["name"], child.name)
        self.assertTrue(all(item["accessible"] for item in payload["files"]))
        self.assertEqual(payload["skipped_count"], 0)

    def test_user_project_settings_are_isolated_on_same_project(self):
        wang_settings = {**self.payload(versions=2), "chapter_rules": self.payload(fixed_pick=1)["chapter_rules"]}
        li_settings = {**self.payload(versions=7), "chapter_rules": self.payload(fixed_pick=3)["chapter_rules"]}
        for client, csrf, settings in ((self.wang, self.wang_csrf, wang_settings), (self.li, self.li_csrf, li_settings)):
            response = client.put(
                "/api/projects/settings", headers=self.headers(csrf),
                json={"project_path": str(self.project), "output_path": str(self.output), "settings": settings},
            )
            self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.wang.get("/api/projects/settings", params={"path": str(self.project)}).json()["versions"], 2)
        li_result = self.li.get("/api/projects/settings", params={"path": str(self.project)}).json()
        self.assertEqual(li_result["versions"], 7)
        self.assertEqual(li_result["chapter_rules"]["2-展示"]["pick_count"], 3)

    def test_two_users_run_concurrently_and_outputs_logs_do_not_collide(self):
        first = self.wang.post("/api/jobs", headers=self.headers(self.wang_csrf), json=self.payload(2))
        second = self.li.post("/api/jobs", headers=self.headers(self.li_csrf), json=self.payload(3, fixed_pick=2))
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(second.status_code, 200, second.text)
        first_id, second_id = first.json()["job_id"], second.json()["job_id"]
        self.wait_started(first_id)
        self.wait_started(second_id)
        self.assertEqual(set(self.app.state.services.jobs.active_snapshot()), {first_id, second_id})
        self.assertEqual(self.wang.get(f"/api/jobs/{second_id}").status_code, 404)
        self.assertEqual(self.li.get(f"/api/jobs/{first_id}/log").status_code, 404)
        self.assertNotEqual(self.mixer.requests[first_id]["output_path"], self.mixer.requests[second_id]["output_path"])
        self.assertEqual(self.mixer.requests[first_id]["versions"], 2)
        self.assertEqual(self.mixer.requests[second_id]["chapter_rules"]["2-展示"]["pick_count"], 2)
        self.mixer.release.set()
        one = self.wait_status(self.wang, first_id, {"已完成"})
        two = self.wait_status(self.li, second_id, {"已完成"})
        self.assertNotEqual(one["log_path"], two["log_path"])
        self.assertTrue((Path(one["output_path"]) / "mock_result.txt").exists())
        self.assertTrue((Path(two["output_path"]) / "mock_result.txt").exists())

    def test_browser_request_finishes_while_background_job_continues(self):
        response = self.wang.post("/api/jobs", headers=self.headers(self.wang_csrf), json=self.payload(1))
        self.assertEqual(response.status_code, 200)
        job_id = response.json()["job_id"]
        self.wait_started(job_id)
        running = self.wang.get(f"/api/jobs/{job_id}").json()
        self.assertEqual(running["status"], "运行中")
        self.mixer.release.set()
        self.assertEqual(self.wait_status(self.wang, job_id, {"已完成"})["status"], "已完成")

    def test_cancel_only_own_job_and_ffmpeg_cancel_event_isolated(self):
        first = self.wang.post("/api/jobs", headers=self.headers(self.wang_csrf), json=self.payload()).json()["job_id"]
        second = self.li.post("/api/jobs", headers=self.headers(self.li_csrf), json=self.payload()).json()["job_id"]
        self.wait_started(first)
        self.wait_started(second)
        forbidden = self.li.post(f"/api/jobs/{first}/cancel", headers=self.headers(self.li_csrf))
        self.assertEqual(forbidden.status_code, 403)
        cancelled = self.wang.post(f"/api/jobs/{first}/cancel", headers=self.headers(self.wang_csrf))
        self.assertEqual(cancelled.status_code, 200, cancelled.text)
        self.wait_status(self.wang, first, {"已取消"})
        self.assertIn(first, self.mixer.cancelled)
        self.assertNotIn(second, self.mixer.cancelled)
        self.assertEqual(self.li.get(f"/api/jobs/{second}").json()["status"], "运行中")
        self.mixer.release.set()
        self.wait_status(self.li, second, {"已完成"})

    def test_max_concurrent_jobs_rejects_extra_submit(self):
        first = self.wang.post("/api/jobs", headers=self.headers(self.wang_csrf), json=self.payload())
        second = self.li.post("/api/jobs", headers=self.headers(self.li_csrf), json=self.payload())
        self.wait_started(first.json()["job_id"])
        self.wait_started(second.json()["job_id"])
        third = self.admin.post("/api/jobs", headers=self.headers(self.admin_csrf), json=self.payload())
        self.assertEqual(third.status_code, 429)
        self.assertIn("达到上限", third.text)

    def test_csrf_and_admin_authorization(self):
        without_csrf = self.wang.post("/api/jobs", json=self.payload())
        self.assertEqual(without_csrf.status_code, 403)
        self.assertEqual(self.wang.get("/api/admin/users").status_code, 403)
        created = self.admin.post(
            "/api/admin/users", headers=self.headers(self.admin_csrf),
            json={"username": "xiaozhang", "password": "ZhangPass88", "is_admin": False},
        )
        self.assertEqual(created.status_code, 200, created.text)

    def test_restart_marks_running_job_failed(self):
        self.db.execute(
            """INSERT INTO jobs(id,user_id,username_snapshot,project_name,project_path,output_path,
               requested_output_path,versions,status,progress_total,log_path,settings_json,created_at)
               SELECT 'old_running',id,username,'旧任务',?,?,?,1,'运行中',1,?,'{}',? FROM users WHERE username='xiaowang'""",
            (str(self.project), str(self.output / "old"), str(self.output), str(self.root / "logs" / "old.log"), now_iso()),
        )
        count = self.app.state.services.jobs.recover_interrupted()
        self.assertEqual(count, 1)
        row = self.db.fetch_one("SELECT status,error_message FROM jobs WHERE id='old_running'")
        self.assertEqual(row["status"], "失败")
        self.assertIn("服务器重启", row["error_message"])


def now_iso() -> str:
    from datetime import datetime
    return datetime.now().astimezone().isoformat(timespec="seconds")


if __name__ == "__main__":
    unittest.main(verbosity=2)
