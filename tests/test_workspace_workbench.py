from __future__ import annotations

import shutil
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import ServerConfig
from app.main import create_app


class ImmediateMixer:
    def scan(self, project_path: Path, log=None):
        return {"name": project_path.name, "path": str(project_path), "bgms": [], "chapters": []}

    def run(self, job_id, request, cancel_event, log, progress, ffmpeg_threads):
        del job_id, cancel_event, log, ffmpeg_threads
        progress(current=request["versions"], total=request["versions"], success=request["versions"], failure=0)
        return {"status": "已完成", "success": request["versions"], "failure": 0, "errors": []}


class WorkspaceWorkbenchTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parent.parent
        self.temp = tempfile.TemporaryDirectory(prefix="workspace_test_", dir=base / "tests")
        self.root = Path(self.temp.name)
        self.project = self.root / "引用项目"
        first = self.project / "01 开头"
        second = self.project / "02 展示"
        first.mkdir(parents=True)
        second.mkdir(parents=True)
        ffmpeg = base / "ffmpeg.exe"
        ffprobe = base / "ffprobe.exe"
        video = first / "蓝色视频.mp4"
        subprocess.run(
            [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "color=c=0x2864f0:s=320x180:d=0.35", "-an", "-c:v", "libx264", str(video)],
            check=True,
        )
        shutil.copy2(video, second / "展示视频.mp4")
        subprocess.run(
            [str(ffmpeg), "-hide_banner", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
             "sine=frequency=880:duration=0.35", str(first / "配音.wav")],
            check=True,
        )
        self.output = self.root / "output"
        self.output.mkdir()
        config = ServerConfig(
            base_dir=base,
            database_path=self.root / "workspace.db",
            log_dir=self.root / "logs",
            runtime_dir=self.root / "runtime",
            ffmpeg_path=ffmpeg,
            ffprobe_path=ffprobe,
            host="127.0.0.1",
            port=18091,
            allowed_roots=(str(self.root),),
            include_local_drives=False,
            session_hours=1,
            max_concurrent_jobs=1,
            ffmpeg_threads_per_job=1,
        )
        self.app = create_app(config, mixer_service=ImmediateMixer())
        self.app.state.services.workspace.thumbnail_root = self.root / "thumbnails"
        self.app.state.services.workspace.thumbnail_root.mkdir()
        auth = self.app.state.services.auth
        auth.create_user("workspace_user", "WorkspacePass88", False)
        auth.create_user("other_user", "OtherPass88", False)
        self.client = TestClient(self.app)
        self.other = TestClient(self.app)
        self.csrf = self._login(self.client, "workspace_user", "WorkspacePass88")
        self.other_csrf = self._login(self.other, "other_user", "OtherPass88")

    def tearDown(self):
        self.client.close()
        self.other.close()
        self.app.state.services.workspace.shutdown()
        self.temp.cleanup()

    @staticmethod
    def _login(client: TestClient, username: str, password: str) -> str:
        response = client.post("/api/auth/login", json={"username": username, "password": password})
        assert response.status_code == 200, response.text
        return response.json()["csrf_token"]

    def headers(self) -> dict[str, str]:
        return {"X-CSRF-Token": self.csrf}

    def wait_scan(self, project_id: int) -> dict:
        deadline = time.monotonic() + 20
        last = {}
        while time.monotonic() < deadline:
            response = self.client.get(f"/api/workspace/projects/{project_id}/scan")
            self.assertEqual(response.status_code, 200, response.text)
            last = response.json()
            if not last["running"] and last["status"] not in {"等待扫描", "扫描中"}:
                return last
            time.sleep(0.05)
        self.fail(f"工作台扫描超时：{last}")

    def test_workspace_crud_filters_reference_safety_and_isolation(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("章节管理", page.text)
        self.assertIn("添加素材", page.text)
        self.assertIn("素材总筛选池", page.text)
        self.assertIn("picker-roots-button", page.text)
        self.assertIn("SmartCut - 测试版", page.text)

        opened = self.client.post(
            "/api/workspace/open", json={"path": str(self.project)}, headers=self.headers()
        )
        self.assertEqual(opened.status_code, 200, opened.text)
        project = opened.json()
        scan = self.wait_scan(project["id"])
        self.assertEqual(scan["status"], "已完成")

        detail = self.client.get("/api/workspace/project", params={"path": str(self.project)}).json()
        self.assertEqual(len(detail["chapters"]), 2)
        self.assertEqual(detail["overview"]["usable_assets"], 2)
        first, second = detail["chapters"]
        assets = self.client.get(f"/api/workspace/chapters/{first['id']}/assets").json()
        self.assertEqual(assets["total"], 2)
        videos = self.client.get(
            f"/api/workspace/chapters/{first['id']}/assets", params={"media_type": "video"}
        ).json()
        self.assertEqual(videos["total"], 1)
        video_id = videos["items"][0]["id"]
        second_existing_id = self.client.get(
            f"/api/workspace/chapters/{second['id']}/assets", params={"media_type": "video"}
        ).json()["items"][0]["id"]

        updated = self.client.patch(
            f"/api/workspace/chapters/{first['id']}",
            json={"pick_count": 2, "pick_mode": "顺序", "allow_repeat": True,
                  "position_mode": "随机位置", "rules": {"remove_audio": False}},
            headers=self.headers(),
        )
        self.assertEqual(updated.status_code, 200, updated.text)
        updated_first = next(item for item in updated.json()["chapters"] if item["id"] == first["id"])
        self.assertEqual(updated_first["pick_count"], 2)
        self.assertTrue(updated_first["allow_repeat"])

        copied = self.client.post(
            "/api/workspace/assets/bulk",
            json={"asset_ids": [video_id], "action": "copy", "target_chapter_id": second["id"]},
            headers=self.headers(),
        )
        self.assertEqual(copied.status_code, 200, copied.text)
        self.assertTrue((self.project / "01 开头" / "蓝色视频.mp4").exists())
        project_pool = self.client.get(f"/api/workspace/projects/{project['id']}/assets")
        self.assertEqual(project_pool.status_code, 200, project_pool.text)
        self.assertEqual(project_pool.json()["total"], 3)
        pooled_blue = next(item for item in project_pool.json()["items"] if item["name"] == "蓝色视频.mp4")
        self.assertEqual(pooled_blue["assignment_count"], 2)
        self.assertEqual(len(pooled_blue["chapter_names"]), 2)

        disabled = self.client.post(
            "/api/workspace/assets/bulk",
            json={"asset_ids": [video_id], "action": "disable", "target_chapter_id": ""},
            headers=self.headers(),
        )
        self.assertEqual(disabled.status_code, 200, disabled.text)
        filtered = self.client.get(
            f"/api/workspace/chapters/{first['id']}/assets", params={"status": "disabled"}
        ).json()
        self.assertEqual(filtered["total"], 1)

        created = self.client.post(
            f"/api/workspace/projects/{project['id']}/chapters",
            json={"name": "临时素材池"},
            headers=self.headers(),
        )
        self.assertEqual(created.status_code, 200, created.text)
        pool = next(item for item in created.json()["chapters"] if item["name"] == "临时素材池")
        loose_file = self.root / "外部引用.mp4"
        shutil.copy2(self.project / "02 展示" / "展示视频.mp4", loose_file)
        picker = self.client.get("/api/workspace/files", params={"path": str(self.root)})
        self.assertEqual(picker.status_code, 200, picker.text)
        self.assertIn("外部引用.mp4", [item["name"] for item in picker.json()["files"]])
        added = self.client.post(
            f"/api/workspace/chapters/{pool['id']}/assets",
            json={"paths": [str(loose_file)]},
            headers=self.headers(),
        )
        self.assertEqual(added.status_code, 200, added.text)
        self.wait_scan(project["id"])
        pool_assets = self.client.get(f"/api/workspace/chapters/{pool['id']}/assets").json()
        self.assertEqual(pool_assets["total"], 1)
        loose_id = pool_assets["items"][0]["id"]
        relink = self.client.post(
            f"/api/workspace/assets/{loose_id}/relink",
            json={"path": str(self.project / "02 展示" / "展示视频.mp4")},
            headers=self.headers(),
        )
        self.assertEqual(relink.status_code, 200, relink.text)
        self.assertEqual(relink.json()["source_path"], str(self.project / "02 展示" / "展示视频.mp4"))
        moved = self.client.post(
            "/api/workspace/assets/bulk",
            json={"asset_ids": [loose_id], "action": "move", "target_chapter_id": second["id"]},
            headers=self.headers(),
        )
        self.assertEqual(moved.status_code, 200, moved.text)
        copied_chapter = self.client.post(
            f"/api/workspace/chapters/{second['id']}/copy",
            json={"name": "展示副本"},
            headers=self.headers(),
        )
        self.assertEqual(copied_chapter.status_code, 200, copied_chapter.text)
        duplicate = next(item for item in copied_chapter.json()["chapters"] if item["name"] == "展示副本")
        ids = [item["id"] for item in copied_chapter.json()["chapters"]][::-1]
        reordered = self.client.post(
            f"/api/workspace/projects/{project['id']}/chapters/reorder",
            json={"chapter_ids": ids},
            headers=self.headers(),
        )
        self.assertEqual(reordered.status_code, 200, reordered.text)
        self.assertEqual([item["id"] for item in reordered.json()["chapters"]], ids)
        cleared = self.client.post(
            f"/api/workspace/chapters/{duplicate['id']}/clear", headers=self.headers()
        )
        self.assertEqual(cleared.status_code, 200, cleared.text)
        deleted_duplicate = self.client.delete(
            f"/api/workspace/chapters/{duplicate['id']}", headers=self.headers()
        )
        self.assertEqual(deleted_duplicate.status_code, 200, deleted_duplicate.text)
        deleted = self.client.delete(
            f"/api/workspace/chapters/{pool['id']}", headers=self.headers()
        )
        self.assertEqual(deleted.status_code, 200, deleted.text)
        self.assertTrue(loose_file.exists())

        third_folder = self.project / "03 新目录"
        third_folder.mkdir()
        shutil.copy2(self.project / "01 开头" / "蓝色视频.mp4", third_folder / "新增.mp4")
        refreshed = self.client.post(
            f"/api/workspace/projects/{project['id']}/refresh", headers=self.headers()
        )
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.wait_scan(project["id"])
        detail = self.client.get("/api/workspace/project", params={"path": str(self.project)}).json()
        self.assertEqual(len(detail["chapters"]), 3)

        removed = self.client.post(
            "/api/workspace/assets/bulk",
            json={"asset_ids": [video_id], "action": "remove", "target_chapter_id": ""},
            headers=self.headers(),
        )
        self.assertEqual(removed.status_code, 200, removed.text)
        self.assertFalse(removed.json()["source_deleted"])
        self.assertTrue((self.project / "01 开头" / "蓝色视频.mp4").exists())

        hidden = self.other.get(f"/api/workspace/assets/{second_existing_id}")
        self.assertEqual(hidden.status_code, 404)


if __name__ == "__main__":
    unittest.main()
