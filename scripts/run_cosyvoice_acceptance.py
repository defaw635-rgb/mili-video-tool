from __future__ import annotations

import hashlib
import http.cookiejar
import json
import os
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path


BASE = "http://127.0.0.1:18081"
ROOT = Path(__file__).resolve().parent.parent


def main() -> int:
    username = os.environ.get("SMARTCUT_TEST_USERNAME", "")
    password = os.environ.get("SMARTCUT_TEST_PASSWORD", "")
    if not username or not password:
        raise RuntimeError("请通过 SMARTCUT_TEST_USERNAME / SMARTCUT_TEST_PASSWORD 提供测试账号。")
    jar = http.cookiejar.CookieJar()
    opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))
    csrf = ""

    def request(route: str, method="GET", body=None):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"}
        if csrf:
            headers["X-CSRF-Token"] = csrf
        call = urllib.request.Request(BASE + route, data=data, headers=headers, method=method)
        try:
            with opener.open(call, timeout=30) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"{route}: {exc.read().decode('utf-8', 'replace')}") from None

    login = request("/api/auth/login", "POST", {"username": username, "password": password})
    csrf = login["csrf_token"]
    voices = request("/api/copywriting/voices")["voices"]
    voice = next((item for item in voices if item.get("voice_type") == "cloned"), None)
    if not voice:
        raise RuntimeError("没有可用于验收的已授权克隆音色。")
    lines = [
        "孩子做事总是磨磨蹭蹭？",
        "其实很多时候，",
        "是因为他根本不知道十分钟到底有多久。",
        "这个双屏计时器，",
        "左边可以直接看时间，",
        "右边一拧就是可视化倒计时。",
    ]
    title = "CosyVoice真实验收-" + datetime.now().strftime("%Y%m%d-%H%M%S")
    project = request("/api/copywriting/projects", "POST", {"title": title, "original_text": "\n".join(lines)})
    project_id = project["id"]
    version_ids = [item["id"] for item in project["versions"]]

    def wait_task(task_id, timeout=1200):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            task = next(item for item in request(f"/api/copywriting/tasks?project_id={project_id}")["tasks"] if item["id"] == task_id)
            if task["status"] not in {"等待中", "处理中"}:
                if task["status"] not in {"已完成"}:
                    raise RuntimeError(f"任务 {task['status']}：{task.get('error_message') or task.get('message')}")
                return task
            time.sleep(1)
        raise TimeoutError("验收任务超时。")

    def task_result(task):
        value = task.get("result", task.get("result_json", {}))
        return value if isinstance(value, dict) else json.loads(value or "{}")

    job = request(f"/api/copywriting/projects/{project_id}/tts", "POST", {
        "version_ids": version_ids, "segment_ids": [], "targets": [], "voice_id": voice["id"],
        "speed": 1.0, "style": "douyin_ecommerce_natural", "gap_ms": 150,
        "custom_instruct": "", "resume": True,
    })
    first = wait_task(job["task_id"])
    project = request(f"/api/copywriting/projects/{project_id}")
    completed = [item for item in project["voice_outputs"] if item["status"] == "已完成"]
    if len(completed) != 18:
        raise RuntimeError(f"应生成 18 个逐句文件，实际完成 {len(completed)} 个。")
    hashes = {item["version_id"] + ":" + item["segment_id"]: hashlib.sha256(Path(item["audio_path"]).read_bytes()).hexdigest()
              for item in completed}
    target_version = project["versions"][0]
    target_segment = target_version["segments"][3]
    target_key = target_version["id"] + ":" + target_segment["segment_id"]
    retry = request(f"/api/copywriting/projects/{project_id}/tts", "POST", {
        "version_ids": [target_version["id"]], "segment_ids": [], "targets": [target_key],
        "voice_id": voice["id"], "speed": 1.0, "style": "douyin_ecommerce_natural",
        "gap_ms": 150, "custom_instruct": "", "resume": False,
    })
    second = wait_task(retry["task_id"])
    updated = request(f"/api/copywriting/projects/{project_id}")
    after = {item["version_id"] + ":" + item["segment_id"]: hashlib.sha256(Path(item["audio_path"]).read_bytes()).hexdigest()
             for item in updated["voice_outputs"] if item["status"] == "已完成"}
    changed_others = [key for key, digest in hashes.items() if key != target_key and after.get(key) != digest]
    if changed_others:
        raise RuntimeError("单句重生成改动了其他音频：" + ", ".join(changed_others[:3]))
    result = task_result(second)
    projects = result.get("projects") or []
    mix_path = Path(projects[0]["mix_project_path"] if projects else task_result(first)["projects"][0]["mix_project_path"])
    chapters = [folder for folder in mix_path.iterdir() if folder.is_dir()]
    if len(chapters) != 6 or any(len(list(folder.glob("voice_V*.wav"))) != 3 for folder in chapters):
        raise RuntimeError("混剪分镜文件夹未保持每个分镜三条版本配音。")
    manifests = [ROOT / "output" / "copywriting" / f"{title}_{project_id[:8]}" / "tts" / f"V{n}" / "merged.wav" for n in (1, 2, 3)]
    if not all(path.is_file() for path in manifests):
        raise RuntimeError("三个版本的 merged.wav 未全部生成。")
    print(json.dumps({"ok": True, "project_id": project_id, "voice": voice["name"], "sentences": 18,
                      "single_regenerated": target_key, "other_hashes_unchanged": True,
                      "chapters": len(chapters), "voices_per_chapter": 3, "mix_path": str(mix_path)}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
