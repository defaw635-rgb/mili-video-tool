from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import threading
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
CORE = ROOT / "core"
if str(CORE) not in sys.path:
    sys.path.insert(0, str(CORE))

from batch_video_mixer import (  # noqa: E402
    DISTRIBUTION_BALANCED,
    MODE_FIXED,
    ChapterMixer,
    ChapterRule,
    ExportOptions,
    MediaProbeCache,
    ffprobe_from_ffmpeg,
    scan_project,
)


def run(command: list[str]) -> None:
    completed = subprocess.run(
        command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120
    )
    if completed.returncode:
        raise RuntimeError((completed.stderr or completed.stdout)[-4000:])


def main() -> int:
    ffmpeg = ROOT / "ffmpeg.exe"
    ffprobe = ROOT / "ffprobe.exe"
    if not ffmpeg.exists() or not ffprobe.exists():
        raise SystemExit("缺少 V2 自带 FFmpeg/ffprobe")
    temp = Path(tempfile.mkdtemp(prefix="real_mixer_", dir=ROOT / "tests"))
    try:
        project_root = temp / "真实核心测试项目"
        chapter = project_root / "1-展示"
        output = temp / "输出"
        runtime = temp / "任务临时目录"
        chapter.mkdir(parents=True)
        output.mkdir()
        for index, color in enumerate(("#2d7ff9", "#21a36b"), start=1):
            run([
                str(ffmpeg), "-y", "-f", "lavfi", "-i", f"color=c={color}:s=360x640:d=1.2:r=15",
                "-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100",
                "-t", "1.2", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-shortest", str(chapter / f"素材{index}.mp4"),
            ])
        logs: list[str] = []
        cache = MediaProbeCache(str(ffprobe), logs.append)
        project = scan_project(project_root, cache)
        options = ExportOptions(output, 1, 360, 640, 15, 6, 20260813)
        mixer = ChapterMixer(
            str(ffmpeg), options, 0.18, True, 1, logs.append,
            media_cache=cache, cancel_event=threading.Event(),
            ffmpeg_threads=2, temp_root=runtime,
        )
        rules = {
            "1-展示": ChapterRule(
                mode=MODE_FIXED, distribution_mode=DISTRIBUTION_BALANCED,
                pick_count=1, remove_original_audio=True,
            )
        }
        mixer.prepare_distribution_plans(project, rules)
        prepared = mixer.prepare_version_plan(project, rules, 1)
        result = mixer.render_version(project, rules, 1, None, prepared=prepared)
        probe = subprocess.run(
            [str(ffprobe), "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", str(result)],
            capture_output=True, text=True, timeout=30, check=True,
        )
        duration = float(probe.stdout.strip())
        if not result.exists() or result.stat().st_size < 1024 or duration <= 0:
            raise RuntimeError("真实 ChapterMixer 输出验证失败")
        print(f"REAL_MIXER_OK path={result} size={result.stat().st_size} duration={duration:.3f}")
        print("THREAD_LIMIT_OK " + next(line for line in logs if "-threads 2" in line))
        return 0
    finally:
        shutil.rmtree(temp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
