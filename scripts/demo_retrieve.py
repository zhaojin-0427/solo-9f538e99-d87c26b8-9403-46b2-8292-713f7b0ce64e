#!/usr/bin/env python3
"""命令行演示：对运行中的服务发起一次取回并保存 WAV。

用法：
  python3 -I scripts/demo_retrieve.py --base http://127.0.0.1:8000 \
      --mode low-io --out out.wav
摘要、文件名、采样率默认从 data/recorder.json 读取。
"""
from __future__ import annotations

import argparse
import json
import urllib.request
from pathlib import Path


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="http://127.0.0.1:8000")
    ap.add_argument("--meta", default="data/recorder.json")
    ap.add_argument("--mode", choices=["low-io", "zero-tmp"], default="low-io")
    ap.add_argument("--out", required=True)
    args = ap.parse_args()

    meta = json.loads(Path(args.meta).read_text())
    payload = {
        "image": Path(meta["image"]).name,
        "left_name": meta["left"]["name83"],
        "right_name": meta["right"]["name83"],
        "left_sha256": meta["left"]["sha256"],
        "right_sha256": meta["right"]["sha256"],
        "sample_rate": meta["sample_rate"],
        "mode": args.mode,
    }
    req = urllib.request.Request(
        args.base + "/retrieve",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        blob = resp.read()
        job_id = resp.headers.get("X-Job-Id")
    Path(args.out).write_bytes(blob)
    print(f"saved {len(blob)} bytes -> {args.out} (job={job_id})")
    if job_id:
        with urllib.request.urlopen(args.base + f"/counters/{job_id}") as r:
            print(json.dumps(json.loads(r.read()), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
