from __future__ import annotations

import json
import shutil
import time
import uuid
from pathlib import Path
from typing import Any

from .copywriting_service import CopywritingService
from .database import now_text
from .workspace_service import WorkspaceNotFoundError, WorkspaceService


class CopywritingSyncService:
    def __init__(self, copywriting: CopywritingService, workspace: WorkspaceService):
        self.copywriting = copywriting
        self.workspace = workspace
        self.database = copywriting.database

    def _wait_scan(self, user_id: int, project_id: int, timeout: float = 90) -> dict[str, Any]:
        deadline = time.monotonic() + timeout
        latest: dict[str, Any] = {}
        while time.monotonic() < deadline:
            latest = self.workspace.scan_status(user_id, project_id)
            if latest.get("status") not in {"等待扫描", "扫描中"}:
                return latest
            time.sleep(0.2)
        raise RuntimeError(f"项目扫描超时：{latest.get('message') or project_id}")

    def _ensure_workspace(self, user_id: int, path: str) -> dict[str, Any]:
        try:
            detail = self.workspace.detail_by_path(user_id, path)
            detail = self.workspace.refresh_project(user_id, int(detail["id"]))
        except WorkspaceNotFoundError:
            detail = self.workspace.open_project(user_id, path)
        project_id = int(detail["id"])
        self._wait_scan(user_id, project_id)
        return self.workspace.project_detail(user_id, project_id)

    def _copy_visual_references(self, user_id: int, source_path: str, target_id: int) -> int:
        if not source_path:
            return 0
        source = self._ensure_workspace(user_id, source_path)
        source_id = int(source["id"])
        source_chapters = self.database.fetch_all("SELECT * FROM workspace_chapters WHERE project_id=? ORDER BY sort_order,id", (source_id,))
        target_chapters = self.database.fetch_all("SELECT * FROM workspace_chapters WHERE project_id=? ORDER BY sort_order,id", (target_id,))
        copied = 0
        for index, target in enumerate(target_chapters):
            if index >= len(source_chapters):
                break
            assets = self.database.fetch_all("SELECT * FROM workspace_assets WHERE chapter_id=? AND media_type IN ('video','image')", (source_chapters[index]["id"],))
            for asset in assets:
                if self.database.fetch_one("SELECT id FROM workspace_assets WHERE chapter_id=? AND source_key=?", (target["id"], asset["source_key"])):
                    continue
                stamp = now_text()
                self.database.execute(
                    """INSERT INTO workspace_assets(id,project_id,chapter_id,source_path,source_key,name,media_type,enabled,
                       duration,width,height,fps,size_bytes,file_created_at,metadata_status,error_message,thumbnail_path,
                       sort_order,added_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (uuid.uuid4().hex, target_id, target["id"], asset["source_path"], asset["source_key"], asset["name"],
                     asset["media_type"], asset["enabled"], asset["duration"], asset["width"], asset["height"], asset["fps"],
                     asset["size_bytes"], asset["file_created_at"], asset["metadata_status"], asset["error_message"],
                     asset["thumbnail_path"], asset["sort_order"], stamp, stamp),
                )
                copied += 1
        return copied

    def sync_versions(self, user_id: int, project_id: str, version_ids: list[str], source_project_path: str = "") -> dict[str, Any]:
        project = self.copywriting.get_project(user_id, project_id)
        selected = [version for version in project["versions"] if version["id"] in set(version_ids)]
        if not selected:
            raise RuntimeError("请至少选择一个需要同步的配音版本。")
        self.copywriting.write_project_files(user_id, project_id)
        mix_path = self.copywriting.combined_directory(user_id, project_id)
        missing: list[str] = []
        outputs = {(row["version_id"], row["segment_id"]): row for row in project["voice_outputs"]}
        for version in selected:
            for segment in version["segments"]:
                output = outputs.get((version["id"], segment["segment_id"]))
                source_audio = Path(output["audio_path"]) if output and output.get("audio_path") else None
                if not output or output["status"] != "已完成" or source_audio is None or not source_audio.is_file():
                    missing.append(f"{version['name']} / {segment['name']}")
                else:
                    try:
                        metadata = json.loads((source_audio.parent / "metadata.json").read_text(encoding="utf-8"))
                    except (OSError, ValueError):
                        metadata = {}
                    if metadata.get("script", metadata.get("text", segment["text"])) != segment["text"]:
                        missing.append(f"{version['name']} / {segment['name']}（文案已修改，请重配此句）")
        if missing:
            raise RuntimeError(f"以下章节尚未生成配音：{'、'.join(missing[:5])}")

        for segment in project["segments"]:
            folder = self.copywriting.combined_segment_directory(user_id, project_id, segment)
            # 只清理本功能自己生成的明确文件名；用户添加的视频、图片和其他文件均不触碰。
            for version in project["versions"]:
                number = int(version["version_number"])
                for name in (f"voice_V{number}.wav", f"script_V{number}.txt", f"metadata_V{number}.json"):
                    (folder / name).unlink(missing_ok=True)
            version_metadata: list[dict[str, Any]] = []
            for version in selected:
                cell = next(row for row in version["segments"] if row["segment_id"] == segment["id"])
                output = outputs[(version["id"], cell["segment_id"])]
                source_audio = Path(output["audio_path"])
                number = int(version["version_number"])
                audio_target = folder / f"voice_V{number}.wav"
                shutil.copy2(source_audio, audio_target)
                (folder / f"script_V{number}.txt").write_text(cell["text"], encoding="utf-8")
                try:
                    metadata = json.loads((source_audio.parent / "metadata.json").read_text(encoding="utf-8"))
                except Exception:
                    metadata = {}
                metadata.update({
                    "version_id": version["id"],
                    "version": number,
                    "audio_path": str(audio_target),
                    "pooled_for_balanced_mix": True,
                })
                (folder / f"metadata_V{number}.json").write_text(
                    json.dumps(metadata, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                version_metadata.append(metadata)
            summary = {
                "project_name": project["title"],
                "copy_project_id": project_id,
                "segment_id": segment["id"],
                "segment_index": segment["sort_order"],
                "segment_name": segment["name"],
                "audio_selection": "balanced_round_robin",
                "voice_count": len(version_metadata),
                "versions": version_metadata,
            }
            if len(version_metadata) == 1:
                summary.update(version_metadata[0])
            (folder / "metadata.json").write_text(
                json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8"
            )

        target = self._ensure_workspace(user_id, str(mix_path))
        target_id = int(target["id"])
        copied = self._copy_visual_references(user_id, source_project_path, target_id)
        version_reference = ",".join(str(version["version_number"]) for version in selected)
        self.database.execute(
            "UPDATE workspace_projects SET source_type='copy_production',source_reference=?,updated_at=? WHERE id=?",
            (f"{project_id}:versions:{version_reference}", now_text(), target_id),
        )
        message = f"已合并 {len(selected)} 个版本；{len(project['segments'])} 个分镜各含 {len(selected)} 条配音，混剪时均衡轮换"
        if source_project_path:
            message += f"，引用 {copied} 条原视频素材"
        for version in selected:
            self.copywriting.record_sync(project_id, version["id"], target_id, str(mix_path), source_project_path, "已同步", message)
        return {
            "version_ids": [version["id"] for version in selected],
            "version_numbers": [version["version_number"] for version in selected],
            "mix_project_id": target_id,
            "mix_project_path": str(mix_path),
            "copied_visuals": copied,
            "message": message,
        }

    def sync_version(self, user_id: int, project_id: str, version_id: str, source_project_path: str = "") -> dict[str, Any]:
        """Compatibility wrapper for callers that sync one version."""
        result = self.sync_versions(user_id, project_id, [version_id], source_project_path)
        result.update({"version_id": version_id, "version_number": result["version_numbers"][0]})
        return result

    @staticmethod
    def _chapter_name(value: str) -> str:
        cleaned = "".join(" " if char in '\\/:*?\"<>|' else char for char in str(value or ""))
        return (" ".join(cleaned.split()).strip() or "未命名章节")[:30]
