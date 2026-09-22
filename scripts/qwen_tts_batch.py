from __future__ import annotations

import argparse
import json
import os
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--model", default="Qwen/Qwen3-TTS-12Hz-0.6B-CustomVoice")
    parser.add_argument("--batch-size", type=int, default=4)
    args = parser.parse_args()

    import soundfile as sf
    import torch
    from qwen_tts import Qwen3TTSModel

    manifest_path = Path(args.manifest).resolve()
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    items = list(payload.get("items") or [])
    if not items:
        raise RuntimeError("Qwen3-TTS 批次没有待生成内容。")

    # CPU 模式只使用少量线程并以低优先级子进程运行，避免影响正式版混剪服务。
    torch.set_num_threads(max(1, min(6, int(os.cpu_count() or 4))))
    model = Qwen3TTSModel.from_pretrained(
        args.model,
        device_map="cpu",
        dtype=torch.float32,
        attn_implementation="sdpa",
    )

    batch_size = max(1, min(6, int(args.batch_size)))
    for offset in range(0, len(items), batch_size):
        group = items[offset : offset + batch_size]
        wavs, sample_rate = model.generate_custom_voice(
            text=[str(item["text"]) for item in group],
            language=["Chinese"] * len(group),
            speaker=[str(item["speaker"]) for item in group],
            max_new_tokens=4096,
        )
        if len(wavs) != len(group):
            raise RuntimeError(f"Qwen3-TTS 返回 {len(wavs)} 条音频，预期 {len(group)} 条。")
        for item, wav in zip(group, wavs):
            output = Path(item["raw_output"])
            output.parent.mkdir(parents=True, exist_ok=True)
            sf.write(str(output), wav, sample_rate)
            print(json.dumps({"status": "generated", "output": str(output)}, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
