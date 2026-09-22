from __future__ import annotations

import tempfile
import time
import unittest
from collections import Counter
from pathlib import Path

from fastapi.testclient import TestClient

from app.config import ServerConfig
from app.copywriting_ai import AIProviderInfo
from app.copywriting_tts import EdgeTTSProvider
from app.main import create_app
from app.tts_provider import CosyVoiceProvider
from core.batch_video_mixer import Chapter, ChapterMixer, ExportOptions


class ImmediateMixer:
    def scan(self, project_path: Path, log=None):
        return {"name": project_path.name, "path": str(project_path), "bgms": [], "chapters": []}

    def run(self, *args, **kwargs):
        return {"status": "已完成", "success": 1, "failure": 0, "errors": []}


class FakeAI:
    def info(self):
        return AIProviderInfo("FakeAI", "test", True, "可用")

    def rewrite(self, text: str, *, style: str, audience: str):
        return f"改写：{text}"


class FakeTTS:
    name = "fake-tts"

    def __init__(self):
        self.calls = []

    def info(self):
        return {"name": self.name, "available": True, "message": "可用", "requires_network": False}

    def voices(self):
        return [{"id": "fake", "name": "测试音色", "gender": "女", "scene": "测试", "language": "zh-CN"}]

    def synthesize(self, text, voice_id, speed, output_wav):
        self.calls.append((text, voice_id, speed, str(output_wav)))
        output_wav = Path(output_wav)
        output_wav.parent.mkdir(parents=True, exist_ok=True)
        output_wav.write_bytes(b"RIFF" + text.encode("utf-8"))
        return output_wav


class CopywritingWorkbenchTests(unittest.TestCase):
    def setUp(self):
        base = Path(__file__).resolve().parent.parent
        self.temp = tempfile.TemporaryDirectory(prefix="copywriting_test_", dir=base / "tests")
        self.root = Path(self.temp.name)
        config = ServerConfig(
            base_dir=base,
            database_path=self.root / "copywriting.db",
            log_dir=self.root / "logs",
            runtime_dir=self.root / "runtime",
            ffmpeg_path=base / "ffmpeg.exe",
            ffprobe_path=base / "ffprobe.exe",
            host="127.0.0.1", port=18101, allowed_roots=(str(self.root),), include_local_drives=False,
            session_hours=1, max_concurrent_jobs=1, ffmpeg_threads_per_job=1,
        )
        self.app = create_app(config, mixer_service=ImmediateMixer())
        services = self.app.state.services
        services.copywriting.output_root = self.root / "copywriting_output"
        services.copywriting_jobs.ai = FakeAI()
        self.fake_tts = FakeTTS()
        services.copywriting_jobs.tts = self.fake_tts
        services.copywriting_jobs.preview_dir = self.root / "previews"
        services.auth.create_user("copy_user", "CopyPass88", False)
        self.client = TestClient(self.app)
        response = self.client.post("/api/auth/login", json={"username": "copy_user", "password": "CopyPass88"})
        self.assertEqual(response.status_code, 200, response.text)
        self.headers = {"X-CSRF-Token": response.json()["csrf_token"]}

    def tearDown(self):
        self.client.close()
        self.app.state.services.copywriting_jobs.shutdown()
        self.app.state.services.workspace.shutdown()
        self.temp.cleanup()

    def wait_task(self, task_id: str):
        deadline = time.monotonic() + 10
        last = None
        while time.monotonic() < deadline:
            tasks = self.client.get("/api/copywriting/tasks").json()["tasks"]
            last = next(item for item in tasks if item["id"] == task_id)
            if last["status"] not in {"等待中", "处理中"}:
                return last
            time.sleep(0.05)
        self.fail(f"任务未结束：{last}")

    def test_full_copywriting_flow(self):
        created = self.client.post("/api/copywriting/projects", headers=self.headers, json={"title": "双屏计时器", "original_text": "开头钩子。\n展示痛点。\n介绍产品。"})
        self.assertEqual(created.status_code, 200, created.text)
        project = created.json()
        self.assertEqual(len(project["segments"]), 3)
        self.assertEqual(len(project["versions"]), 3)
        project_id = project["id"]
        original_import = project["original_text"]

        segments = project["segments"]
        segments[0]["original_text"] = segments[0]["original_text"] + " 已调整断句"
        saved = self.client.put(
            f"/api/copywriting/projects/{project_id}/segments", headers=self.headers,
            json={"segments": [{"id": row["id"], "name": row["name"], "original_text": row["original_text"]} for row in segments]},
        )
        self.assertEqual(saved.status_code, 200, saved.text)
        project = saved.json()
        self.assertEqual(project["original_text"], original_import)
        self.assertTrue(project["settings"]["rewrite_outdated"])

        locked = project["versions"][0]
        response = self.client.put(f"/api/copywriting/versions/{locked['id']}/segments/{project['segments'][0]['id']}", headers=self.headers, json={"text": "不应修改"})
        self.assertEqual(response.status_code, 400)

        editable = project["versions"][1]
        rewrite = self.client.post(f"/api/copywriting/projects/{project_id}/rewrite", headers=self.headers, json={"version_ids": [editable["id"]], "segment_ids": [], "style": "自然", "audience": "家长"})
        self.assertEqual(rewrite.status_code, 200, rewrite.text)
        self.assertEqual(self.wait_task(rewrite.json()["task_id"])["status"], "已完成")

        rewritten = self.client.get(f"/api/copywriting/projects/{project_id}").json()
        generated_text = next(item for item in rewritten["versions"] if item["id"] == editable["id"])["segments"][0]["text"]
        edited = self.client.put(
            f"/api/copywriting/versions/{editable['id']}/segments/{project['segments'][0]['id']}",
            headers=self.headers, json={"text": "人工修改后的文案"},
        )
        self.assertEqual(edited.status_code, 200, edited.text)
        restored = self.client.post(
            f"/api/copywriting/versions/{editable['id']}/segments/{project['segments'][0]['id']}/restore",
            headers=self.headers,
        )
        self.assertEqual(restored.status_code, 200, restored.text)
        restored_text = next(item for item in restored.json()["versions"] if item["id"] == editable["id"])["segments"][0]["text"]
        self.assertEqual(restored_text, generated_text)

        version_ids = [version["id"] for version in restored.json()["versions"]]
        voice_target = self.root / "voice_target"
        voice_target.mkdir()
        tts = self.client.post(f"/api/copywriting/projects/{project_id}/tts", headers=self.headers, json={"version_ids": version_ids, "voice_id": "fake", "speed": 1, "output_path": str(voice_target)})
        self.assertEqual(tts.status_code, 200, tts.text)
        self.assertEqual(self.wait_task(tts.json()["task_id"])["status"], "已完成")

        # Changing the selected storage location after generation must not orphan
        # completed audio.  Sync reads each recorded audio_path, while placing the
        # newly assembled mix project under the newly selected root.
        mix_target = self.root / "mix_target"
        mix_target.mkdir()
        changed_output = self.client.patch(
            f"/api/copywriting/projects/{project_id}", headers=self.headers,
            json={"settings": {"voice_output_root": str(mix_target)}},
        )
        self.assertEqual(changed_output.status_code, 200, changed_output.text)

        sync = self.client.post(f"/api/copywriting/projects/{project_id}/sync", headers=self.headers, json={"version_ids": version_ids, "source_project_path": ""})
        self.assertEqual(sync.status_code, 200, sync.text)
        result = self.wait_task(sync.json()["task_id"])
        self.assertEqual(result["status"], "已完成", result)
        mix_path = result["result"]["projects"][0]["mix_project_path"]
        manifest = self.app.state.services.workspace.mix_manifest(1, mix_path)
        self.assertEqual(len(manifest["chapters"]), 3)
        self.assertTrue(all(len(chapter["audios"]) == 3 for chapter in manifest["chapters"]))
        mix_detail = self.app.state.services.workspace.detail_by_path(1, mix_path)
        self.assertEqual(mix_detail["source_type"], "copy_production")

        project_root = self.app.state.services.copywriting.project_directory(1, project_id)
        self.assertEqual(project_root.parent, mix_target)
        self.assertTrue(all(Path(row["audio_path"]).is_relative_to(voice_target) for row in self.client.get(f"/api/copywriting/projects/{project_id}").json()["voice_outputs"]))
        self.assertTrue((project_root / "project.json").is_file())
        self.assertEqual((project_root / "原始文案.txt").read_text(encoding="utf-8"), original_import)
        first_folder = next(Path(mix_path).iterdir())
        metadata = __import__("json").loads((first_folder / "metadata.json").read_text(encoding="utf-8"))
        self.assertEqual(metadata["segment_name"], project["segments"][0]["name"])
        self.assertEqual(metadata["voice_count"], 3)
        self.assertEqual(metadata["versions"][0]["voice_provider"], "fake-tts")
        self.assertEqual(sorted(path.name for path in first_folder.glob("voice_V*.wav")), ["voice_V1.wav", "voice_V2.wav", "voice_V3.wav"])
        preserved = first_folder / "user-added-video.mp4"
        preserved.write_bytes(b"user-video-reference")
        resync = self.client.post(f"/api/copywriting/projects/{project_id}/sync", headers=self.headers, json={"version_ids": version_ids, "source_project_path": ""})
        self.assertEqual(resync.status_code, 200, resync.text)
        self.assertEqual(self.wait_task(resync.json()["task_id"])["status"], "已完成")
        self.assertTrue(preserved.is_file(), "再次同步不得删除用户后来添加的视频素材")

        duplicate = self.client.post(f"/api/copywriting/projects/{project_id}/duplicate", headers=self.headers)
        self.assertEqual(duplicate.status_code, 200, duplicate.text)
        self.assertIn("副本", duplicate.json()["title"])
        removed = self.client.delete(f"/api/copywriting/projects/{duplicate.json()['id']}", headers=self.headers)
        self.assertEqual(removed.status_code, 200, removed.text)

    def test_voice_selection_is_balanced_for_eight_outputs(self):
        options = ExportOptions(self.root / "mix", 8, 360, 640, 30, 23, 42)
        mixer = ChapterMixer(str(self.root / "ffmpeg.exe"), options, 0.18, False, 1, lambda _message: None)
        voices = [self.root / f"voice_V{number}.wav" for number in (1, 2, 3)]
        chapter = Chapter(self.root / "01_开头", voices, [])
        selected = [mixer.select_balanced_audio(chapter, voices, index, 1).name for index in range(1, 9)]
        counts = Counter(selected)
        self.assertEqual(set(counts), {"voice_V1.wav", "voice_V2.wav", "voice_V3.wav"})
        self.assertLessEqual(max(counts.values()) - min(counts.values()), 1)

    def test_qwen_preview_uses_windows_safe_cache_name(self):
        target = self.app.state.services.copywriting_jobs.preview(
            1, "这是一条电商音色试听。", "qwen:Vivian", 1.0
        )
        self.assertTrue(target.is_file())
        self.assertNotIn(":", target.name)
        self.assertIn("qwen_Vivian", target.name)

    def test_tts_uses_complete_sentence_and_natural_tail_without_short_fade(self):
        self.assertEqual(EdgeTTSProvider._prepare_tts_text("现在就来看看"), "现在就来看看。")
        self.assertEqual(EdgeTTSProvider._prepare_tts_text("现在就来看看！"), "现在就来看看！")
        audio_filter = EdgeTTSProvider._natural_trim_filter()
        self.assertNotIn("afade", audio_filter)
        self.assertIn("start_silence=0.08", audio_filter)
        self.assertIn("apad=pad_dur=0.32", audio_filter)

    def test_original_voice_catalog_remains_available_with_cloning(self):
        base = Path(__file__).resolve().parent.parent
        provider = CosyVoiceProvider(base / "ffmpeg.exe", base)
        voices = provider.list_voices(-999)
        by_id = {item["id"]: item for item in voices}
        self.assertIn("qwen:Vivian", by_id)
        self.assertIn("zh-CN-XiaoxiaoNeural", by_id)
        self.assertEqual(by_id["qwen:Vivian"]["source_group"], "原有内置音色")
        self.assertFalse(by_id["zh-CN-XiaoxiaoNeural"]["editable"])
        self.assertEqual(provider.config["audio"]["natural_release_ms"], 180)


if __name__ == "__main__":
    unittest.main()
