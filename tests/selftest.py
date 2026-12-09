#!/usr/bin/env python3
"""端到端自测：对运行中的取回服务验证取回/拒收/预算/计数器/内存。

前置：服务已在 BASE 上监听（compose 或本地 uvicorn 均可）。
用法：python3 -I tests/selftest.py
"""
from __future__ import annotations

import hashlib
import io
import json
import os
import resource
import struct
import sys
import time
import urllib.error
import urllib.request
import wave
from pathlib import Path

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
DATA = Path(os.environ.get("DATA_DIR", "/workspace/data"))
META = json.loads((DATA / "recorder.json").read_text())
OUT = Path("/workspace/test_out")
OUT.mkdir(parents=True, exist_ok=True)

PASS, FAIL = 0, 0
RESULTS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        RESULTS.append(f"PASS  {name} {detail}")
        print(f"PASS  {name} {detail}")
    else:
        FAIL += 1
        RESULTS.append(f"FAIL  {name} {detail}")
        print(f"FAIL  {name} {detail}")


def post_retrieve(payload: dict) -> tuple[int, dict, bytes | None, dict]:
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + "/retrieve", data=body, headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.status, dict(resp.headers), resp.read(), {}
    except urllib.error.HTTPError as exc:
        try:
            err = json.loads(exc.read().decode())
        except Exception:
            err = {"raw": "non-json"}
        return exc.code, dict(exc.headers), None, err


def get(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return json.loads(resp.read().decode())


def base_payload(mode: str) -> dict:
    return {
        "image": "recorder.img",
        "left_name": META["left"]["name83"],
        "right_name": META["right"]["name83"],
        "left_sha256": META["left"]["sha256"],
        "right_sha256": META["right"]["sha256"],
        "sample_rate": META["sample_rate"],
        "mode": mode,
    }


def verify_wav(blob: bytes, expected_pcm: int, rate: int, tag: str) -> None:
    check(f"{tag}: WAV 大小", len(blob) == 44 + 2 * expected_pcm,
          f"{len(blob)} vs {44 + 2 * expected_pcm}")
    with wave.open(io.BytesIO(blob), "rb") as wf:
        check(f"{tag}: WAV 参数",
              wf.getnchannels() == 2 and wf.getsampwidth() == 2
              and wf.getframerate() == rate and wf.getnframes() == expected_pcm // 2,
              f"ch={wf.getnchannels()} rate={wf.getframerate()} frames={wf.getnframes()}")
        frames = wf.readframes(wf.getnframes())

    # 拆出左右声道，分别哈希，应等于镜像 sidecar 的原始 PCM 摘要
    n = expected_pcm // 2
    left = b"".join(frames[i * 4:i * 4 + 2] for i in range(min(n, 1 << 16)))
    # 全量拆分（array 切片更快）
    from array import array
    st = array("h")
    st.frombytes(frames)
    l = array("h", st[0::2]).tobytes()
    r = array("h", st[1::2]).tobytes()
    hl = hashlib.sha256(l).hexdigest()
    hr = hashlib.sha256(r).hexdigest()
    check(f"{tag}: 左声道 SHA-256", hl == META["left"]["sha256"], hl[:16] + "...")
    check(f"{tag}: 右声道 SHA-256", hr == META["right"]["sha256"], hr[:16] + "...")
    check(f"{tag}: 左右内容不同", l != r)
    check(f"{tag}: 前 8 字节结构", blob[:4] == b"RIFF" and blob[8:12] == b"WAVE")


def job_id_from(headers: dict) -> str | None:
    for k, v in headers.items():
        if k.lower() == "x-job-id":
            return v
    return None


def main() -> int:
    print("== 健康检查 ==")
    h = get("/health")
    check("health", h["status"] == "ok", str(h))

    pcm = META["pcm_bytes_per_channel"]
    wav_total = 44 + 2 * pcm

    # ---------- 1. low-io 取回 ----------
    print("\n== 1. low-io 取回 ==")
    code, headers, blob, err = post_retrieve(base_payload("low-io"))
    check("low-io HTTP 200", code == 200, f"code={code} err={err}")
    if blob:
        (OUT / "low_io.wav").write_bytes(blob)
        verify_wav(blob, pcm, META["sample_rate"], "low-io")
    # low-io 是 FileResponse，无 X-Job-Id，改查 /jobs 最新一条
    jobs = get("/jobs")["jobs"]
    succ = [j for j in jobs if j["mode"] == "low-io" and j["status"] == "succeeded"]
    check("low-io job 记账", bool(succ))
    if succ:
        j = succ[-1]
        print("   counters:", json.dumps(j, ensure_ascii=False))
        check("low-io 镜像读 <=98MiB", j["image_bytes_read"] <= 98 * 2 ** 20,
              f"{j['image_bytes_read_mib']} MiB")
        check("low-io 正文写盘 <=98MiB", j["body_bytes_written"] <= 98 * 2 ** 20,
              f"{j['body_bytes_written_mib']} MiB")
        check("low-io 写盘=WAV 长度", j["body_bytes_written"] == wav_total,
              str(j["body_bytes_written"]))
        check("low-io 网络发送=WAV 长度", j["body_bytes_served"] == wav_total,
              str(j["body_bytes_served"]))
        check("low-io budgets_ok", j["budgets_ok"] is True, str(j["budgets_ok"]))
        check("low-io 临时文件已清理",
              not list(Path(os.environ.get("SPILL_DIR", "/workspace/spill")).glob("*.tmp")))
        check("low-io 配对 FAT1+FAT2",
              j["pair"] == {"left_fat": 1, "right_fat": 2,
                            "left_clusters": 12288, "right_clusters": 12288},
              str(j["pair"]))

    # ---------- 2. zero-tmp 取回（边下边查计数器） ----------
    print("\n== 2. zero-tmp 取回 ==")
    payload = base_payload("zero-tmp")
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + "/retrieve", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    with urllib.request.urlopen(req, timeout=300) as resp:
        check("zero-tmp HTTP 200", resp.status == 200)
        jid = resp.headers.get("X-Job-Id")
        check("zero-tmp 返回 X-Job-Id", bool(jid), str(jid))
        chunks: list[bytes] = []
        mid_counters = None
        total = 0
        while True:
            chunk = resp.read(1 << 20)
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if mid_counters is None and total > wav_total // 2:
                mid_counters = get(f"/counters/{jid}")
        blob = b"".join(chunks)
    check("zero-tmp 下载长度", total == wav_total, str(total))
    verify_wav(blob, pcm, META["sample_rate"], "zero-tmp")
    (OUT / "zero_tmp.wav").write_bytes(blob)
    final = get(f"/counters/{jid}")
    print("   下载中 counters:", json.dumps(mid_counters, ensure_ascii=False))
    print("   完成后 counters:", json.dumps(final, ensure_ascii=False))
    check("zero-tmp 镜像读 <=194MiB",
          final["image_bytes_read"] <= 194 * 2 ** 20,
          f"{final['image_bytes_read_mib']} MiB")
    check("zero-tmp 正文写盘为 0",
          final["body_bytes_written"] == 0, str(final["body_bytes_written"]))
    check("zero-tmp 网络发送=WAV 长度",
          final["body_bytes_served"] == wav_total, str(final["body_bytes_served"]))
    check("zero-tmp budgets_ok", final["budgets_ok"] is True, str(final["budgets_ok"]))
    check("zero-tmp 下载阶段计数器在增长",
          mid_counters and mid_counters.get("image_bytes_read_live", 0) > 0
          and mid_counters["image_bytes_read_live"] < final["image_bytes_read"],
          f"mid={mid_counters.get('image_bytes_read_live') if mid_counters else None}")
    check("zero-tmp 下载中网络发送量可见",
          mid_counters and mid_counters.get("body_bytes_served", 0) > 0,
          str(mid_counters.get("body_bytes_served") if mid_counters else None))
    check("zero-tmp 配对 FAT1+FAT2",
          final["pair"] == {"left_fat": 1, "right_fat": 2,
                            "left_clusters": 12288, "right_clusters": 12288},
          str(final["pair"]))
    check("两档 WAV 完全一致",
          (OUT / "low_io.wav").read_bytes() == (OUT / "zero_tmp.wav").read_bytes())
    leftovers = [
        p for p in Path(os.environ.get("SPILL_DIR", "/workspace/spill")).rglob("*")
        if p.is_file() and p.name != ".gitkeep"
    ]
    check("零落盘档 spill 目录无任何文件", not leftovers, str(leftovers))

    # ---------- 3. 拒收：错误哈希 ----------
    print("\n== 3. 拒收场景 ==")
    bad = base_payload("low-io")
    bad["left_sha256"] = "00" * 32
    code, _, _, err = post_retrieve(bad)
    check("错误左哈希被拒(422)", code == 422, f"code={code} err={err}")
    check("错误返回带实际摘要",
          err and err.get("detail", {}).get("error") == "digest_mismatch"
          and err["detail"].get("left_actual") == META["left"]["sha256"],
          str(err)[:120])

    bad = base_payload("zero-tmp")
    bad["right_sha256"] = "11" * 32
    code, _, _, err = post_retrieve(bad)
    check("错误右哈希被拒(422, zero-tmp)", code == 422, f"code={code} err={err}")
    check("zero-tmp 拒收无正文",
          err and err.get("detail", {}).get("right_actual") == META["right"]["sha256"])

    # 不存在的 8.3 文件
    bad = base_payload("low-io")
    bad["left_name"] = "NOPE.DAT"
    code, _, _, err = post_retrieve(bad)
    check("文件不存在被拒(422)", code == 422, str(err)[:100])

    # 不存在的镜像
    bad = base_payload("low-io")
    bad["image"] = "nope.img"
    code, _, _, err = post_retrieve(bad)
    check("镜像不存在被拒(404)", code == 404, str(err)[:100])

    # 路径穿越
    bad = base_payload("low-io")
    bad["image"] = "../../etc/passwd"
    code, _, _, err = post_retrieve(bad)
    check("路径穿越被拒(400)", code == 400, str(err)[:100])

    # 非法 mode / 非法哈希格式
    bad = base_payload("weird")
    code, _, _, err = post_retrieve(bad)
    check("非法 mode 被拒(422 校验)", code == 422, str(err)[:80])
    bad = base_payload("low-io")
    bad["left_sha256"] = "xyz"
    code, _, _, err = post_retrieve(bad)
    check("非法哈希格式被拒(422)", code == 422, str(err)[:80])

    # ---------- 4. 无效镜像头 ----------
    print("\n== 4. 无效镜像头 ==")
    (DATA / "badheader.img").write_bytes(b"\x00" * 1024)
    bad = base_payload("low-io")
    bad["image"] = "badheader.img"
    code, _, _, err = post_retrieve(bad)
    check("坏引导扇区签名被拒(422)", code == 422, str(err)[:100])
    (DATA / "badheader.img").unlink()

    # ---------- 5. 无合格配对：克隆样盘后把剩余一张好表也破坏 ----------
    print("\n== 5. 无合格配对 ==")
    img2 = DATA / "broken_pairs.img"
    raw = bytearray((DATA / "recorder.img").read_bytes())
    # 几何与样盘相同：FAT1 在 512 起、FAT2 在 512+49664；把 FAT1 的左链首项清零，
    # 则左路在两张表都没有完整链
    struct.pack_into("<H", raw, 512 + 2 * 2, 0)  # 左链第二个簇指向处断
    img2.write_bytes(bytes(raw))
    bad = base_payload("low-io")
    bad["image"] = "broken_pairs.img"
    code, _, _, err = post_retrieve(bad)
    check("双表皆损无配对被拒(422)", code == 422, str(err)[:140])
    img2.unlink()

    # 5b. 两路唯一可用链共用同一批簇 -> 不交叠检查必须拒收
    ov = DATA / "overlap.img"
    raw = bytearray((DATA / "recorder.img").read_bytes())
    fat2_off = 512 + META["geometry"]["fat_size_sectors"] * 512
    n = META["geometry"]["clusters_per_file"]
    # 右路目录项起始簇仍是 12290；让 FAT2 从该槽位起转入左路簇区 3..12289，
    # 于是右链 = {12290, 3, 4, ..., 12289}，与左链 {2..12289} 大面积重叠。
    # 注意 3..12289 这些槽位在样盘 FAT2 中原本为空闲，必须一并补成链。
    struct.pack_into("<H", raw, fat2_off + 12290 * 2, 3)
    for c in range(3, 12289):
        struct.pack_into("<H", raw, fat2_off + c * 2, c + 1)
    struct.pack_into("<H", raw, fat2_off + 12289 * 2, 0xFFFF)
    ov.write_bytes(bytes(raw))
    bad = base_payload("zero-tmp")
    bad["image"] = "overlap.img"
    code, _, _, err = post_retrieve(bad)
    check("簇重叠配对被拒(422)", code == 422 and "配对" in json.dumps(err, ensure_ascii=False),
          str(err)[:140])
    ov.unlink()

    # 5c. 签名正确但 BPB 字段非法
    bh = DATA / "badbpb.img"
    raw = bytearray((DATA / "recorder.img").read_bytes())
    struct.pack_into("<H", raw, 11, 520)  # 每扇区 520 字节，非 2 的幂
    bh.write_bytes(bytes(raw))
    bad = base_payload("low-io")
    bad["image"] = "badbpb.img"
    code, _, _, err = post_retrieve(bad)
    check("非法 BPB 被拒(422)", code == 422, str(err)[:100])
    bh.unlink()

    # ---------- 6. 下一张盘照常取回 ----------
    print("\n== 6. 下一张盘（同服务再取一次样盘） ==")
    code, _, blob, err = post_retrieve(base_payload("zero-tmp"))
    check("再次取回 HTTP 200", code == 200, f"err={err}")
    if blob:
        check("再次取回内容一致", len(blob) == wav_total
              and hashlib.sha256(blob).hexdigest()
              == hashlib.sha256((OUT / "zero_tmp.wav").read_bytes()).hexdigest())

    # 6b. 客户端下载中途断开 -> 作业应转为 aborted 且停止读盘。
    # 放在独立子进程里执行：父进程内残留的 socket 引用会延迟 FIN 发送。
    import subprocess
    abort_code = r'''
import http.client, json, sys
meta = json.loads(open(sys.argv[1]).read())
payload = {"image":"recorder.img","left_name":meta["left"]["name83"],
 "right_name":meta["right"]["name83"],"left_sha256":meta["left"]["sha256"],
 "right_sha256":meta["right"]["sha256"],"sample_rate":meta["sample_rate"],
 "mode":"zero-tmp"}
conn = http.client.HTTPConnection("127.0.0.1", 8000, timeout=30)
conn.request("POST", "/retrieve", body=json.dumps(payload).encode(),
             headers={"Content-Type": "application/json"})
r = conn.getresponse()
print(r.getheader("X-Job-Id"), flush=True)
r.read(1 << 20)
if conn.sock is not None:
    conn.sock.close()
conn.close()
'''
    proc = subprocess.run(
        [sys.executable, "-I", "-c", abort_code, str(DATA / "recorder.json")],
        capture_output=True, text=True, timeout=60,
    )
    abort_jid = proc.stdout.strip()
    aborted_ok = False
    for _ in range(30):
        c = get(f"/counters/{abort_jid}")
        if c["status"] != "running":
            aborted_ok = c["status"] == "aborted"
            check("中途断连标记 aborted", aborted_ok, f"{c['status']} {c['detail']}")
            check("断连后正文写盘仍为 0", c["body_bytes_written"] == 0)
            check("断连后停止读盘（未触 194MiB 上限）",
                  c["image_bytes_read"] < 194 * 2 ** 20,
                  f"{c['image_bytes_read_mib']} MiB")
            break
        time.sleep(1)
    else:
        check("中途断连标记 aborted", False, "超时未转换")

    # ---------- 7. 服务峰值 RSS ----------
    print("\n== 7. 内存 ==")
    mem = get("/debug/memory")
    check("峰值 RSS <=96MiB", mem["ru_maxrss_mib"] <= 96, str(mem))

    print("\n" + "=" * 60)
    print(f"总计 {PASS} 通过 / {FAIL} 失败")
    Path("/workspace/test_out/selftest_result.txt").write_text(
        "\n".join(RESULTS) + f"\n\n{PASS} passed, {FAIL} failed\n"
    )
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
