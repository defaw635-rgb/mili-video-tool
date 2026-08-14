from __future__ import annotations

import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

from app.auth import AuthService
from app.config import ServerConfig
from app.main import create_app
from app.material_service import MediaMetadata
from tests.test_web_platform import FakeMixerService


class MaterialWorkbenchTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parent.parent
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.media_dir = self.root / "media"
        self.media_dir.mkdir()
        self.video = self.media_dir / "sample.mp4"
        self.video.write_bytes(b"0123456789abcdef")
        self.cfg = ServerConfig(
            base_dir=base,
            database_path=self.root / "web.db",
            log_dir=self.root / "logs" / "jobs",
            runtime_dir=self.root / "runtime" / "jobs",
            ffmpeg_path=base / "ffmpeg.exe",
            ffprobe_path=base / "ffprobe.exe",
            host="127.0.0.1",
            port=8000,
            allowed_roots=(str(self.root),),
            include_local_drives=False,
            session_hours=12,
            max_concurrent_jobs=2,
            ffmpeg_threads_per_job=2,
        )
        self.app = create_app(self.cfg, FakeMixerService())
        self.db = self.app.state.services.database
        auth = AuthService(self.db)
        auth.create_user("wang", "WangPass88")
        auth.create_user("li", "LiPass888")
        self.wang = TestClient(self.app)
        self.li = TestClient(self.app)
        self.wang_csrf = self._login(self.wang, "wang", "WangPass88")
        self.li_csrf = self._login(self.li, "li", "LiPass888")

    def tearDown(self):
        self.app.state.services.material_jobs.shutdown_all(2)
        self.wang.close()
        self.li.close()
        self.temp.cleanup()

    @staticmethod
    def _login(client: TestClient, username: str, password: str) -> str:
        response = client.post("/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]

    @staticmethod
    def _headers(csrf: str) -> dict[str, str]:
        return {"X-CSRF-Token": csrf}

    def _wait_task(self, client: TestClient, task_id: str, timeout: float = 5) -> dict:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            tasks = client.get("/api/materials/tasks").json()["tasks"]
            task = next(row for row in tasks if row["id"] == task_id)
            if task["status"] not in {"等待中", "处理中"}:
                return task
            time.sleep(0.02)
        self.fail("素材任务未按时结束")

    def test_material_page_and_user_isolation(self):
        self.assertEqual(self.wang.get("/materials").status_code, 200)
        self.assertIn("素材处理工作台", self.wang.get("/materials").text)
        service = self.app.state.services.material_jobs.service
        wang_id = self.db.fetch_one("SELECT id FROM users WHERE username='wang'")["id"]
        item = service.create_pending_material(wang_id, self.video)
        self.assertEqual(len(self.wang.get("/api/materials").json()["items"]), 1)
        self.assertEqual(len(self.li.get("/api/materials").json()["items"]), 0)
        self.assertEqual(self.li.get(f"/api/materials/{item['id']}").status_code, 404)
        self.assertEqual(self.li.get(f"/api/materials/{item['id']}/media").status_code, 404)

    def test_background_scan_range_stream_and_restart_recovery(self):
        metadata = MediaMetadata(
            path=str(self.video), name=self.video.name, duration=4.0, width=720, height=1280,
            fps=30.0, size=self.video.stat().st_size, codec="h264", has_audio=True,
        )
        with patch("app.material_service.probe_media", return_value=metadata):
            response = self.wang.post(
                "/api/materials/import",
                headers=self._headers(self.wang_csrf),
                json={"paths": [str(self.video)]},
            )
            self.assertEqual(response.status_code, 200, response.text)
            task = self._wait_task(self.wang, response.json()["task_id"])
        self.assertEqual(task["status"], "已完成")
        item = self.wang.get("/api/materials").json()["items"][0]
        stream = self.wang.get(
            f"/api/materials/{item['id']}/media", headers={"Range": "bytes=2-5"}
        )
        self.assertEqual(stream.status_code, 206)
        self.assertEqual(stream.content, b"2345")
        self.db.execute(
            "UPDATE material_jobs SET status='处理中' WHERE id=?", (task["id"],)
        )
        self.assertEqual(self.app.state.services.material_jobs.recover_interrupted(), 1)
        self.assertEqual(
            self.db.fetch_one("SELECT status FROM material_jobs WHERE id=?", (task["id"],))["status"],
            "失败",
        )

    def test_transcript_split_chapter_state_and_settings_isolation(self):
        service = self.app.state.services.material_jobs.service
        wang_id = self.db.fetch_one("SELECT id FROM users WHERE username='wang'")["id"]
        item = service.create_pending_material(wang_id, self.video)
        metadata = MediaMetadata(
            path=str(self.video), name=self.video.name, duration=6.0, width=720, height=1280,
            fps=30.0, size=16, codec="h264", has_audio=True,
        )
        self.db.execute(
            "UPDATE material_items SET status='可用',metadata_json=? WHERE id=?",
            ('{"path":"%s","name":"sample.mp4","duration":6,"width":720,"height":1280,"fps":30,"size":16,"codec":"h264","has_audio":true}' % str(self.video).replace('\\','\\\\'), item["id"]),
        )
        headers = self._headers(self.wang_csrf)
        saved = self.wang.put(
            f"/api/materials/{item['id']}/segments",
            headers=headers,
            json={"segments": [
                {"segment_id": "a", "text": "第一段", "start": 0, "end": 3},
                {"segment_id": "b", "text": "第二段", "start": 3, "end": 6},
            ]},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        split = self.wang.post(
            f"/api/materials/{item['id']}/split-plan",
            headers=headers,
            json={"mock_segment_count": 3},
        )
        self.assertEqual(split.status_code, 200, split.text)
        self.assertEqual(len(split.json()["segments"]), 2)
        edited = self.wang.put(
            f"/api/materials/{item['id']}/transcript",
            headers=headers,
            json={"text": "手工重写后的完整文案"},
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()["transcript"]["segments"], [])
        settings = self.wang.put(
            "/api/materials/settings", headers=headers,
            json={"settings": {"transcription": {"selected_model": "small"}}},
        )
        self.assertEqual(settings.status_code, 200, settings.text)
        self.assertEqual(self.li.get("/api/materials/settings").json(), {})


if __name__ == "__main__":
    unittest.main(verbosity=2)
