#!/usr/bin/env python3
"""换卷在线切换端到端自测：复现任务规定的盘满换卷场景。

场景（与任务描述一一对应）：
  * 服务以两个已挂载暂存卷启动（SPILL_VOLUMES=old:/... ,new:/...），
    启动时活跃卷为 old（演练环境可把 old 做成仅 64 MiB 的小卷）；
  * 第一单 low-io 写到约半份 WAV（old 卷 staged_bytes ≈ 48 MiB）时，
    调用 POST /spill/switch 切到 new；写中作业由服务自动迁移续写；
  * 第一单客户端先只收 1 MiB 后暂停接收，此时第二单在 new 上完整取回；
  * 恢复第一单后，两单 WAV 左右 PCM 的 SHA-256 均与 recorder.json 相符；
  * 每单累计实读镜像 <= 98 MiB；
  * 可切回 old；目标卷只读时切换被拒且当前卷/在途状态不变；
  * 清理接口可回收退下卷无主临时文件。

前置：服务已在 BASE 上以双卷配置监听。
用法：
  python3 -I tests/switch_selftest.py
可调环境变量：BASE、DATA_DIR、OLD_VOLUME、NEW_VOLUME、RO_VOLUME、
SWITCH_AT_MIB（默认 48）、PAUSE_READ_BYTES（默认 1 MiB）。
"""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
import wave
from array import array
from pathlib import Path

BASE = os.environ.get("BASE", "http://127.0.0.1:8000")
REPO_ROOT = Path(__file__).resolve().parent.parent
DATA = Path(os.environ.get("DATA_DIR", REPO_ROOT / "data"))
META = json.loads((DATA / "recorder.json").read_text())
OUT = Path(os.environ.get("OUT_DIR", REPO_ROOT / "test_out"))
OUT.mkdir(parents=True, exist_ok=True)

SWITCH_AT_BYTES = int(float(os.environ.get("SWITCH_AT_MIB", "48")) * 2 ** 20)
PAUSE_READ_BYTES = int(os.environ.get("PAUSE_READ_BYTES", str(1 << 20)))
POLL_INTERVAL = 0.01
WAIT_TIMEOUT = 180

PASS, FAIL = 0, 0
RESULTS: list[str] = []


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        RESULTS.append(f"PASS  {name} {detail}")
        print(f"PASS  {name} {detail}", flush=True)
    else:
        FAIL += 1
        RESULTS.append(f"FAIL  {name} {detail}")
        print(f"FAIL  {name} {detail}", flush=True)


def get_json(path: str) -> dict:
    with urllib.request.urlopen(BASE + path, timeout=30) as resp:
        return json.loads(resp.read().decode())


def post_json(path: str, payload: dict | None = None, timeout: int = 300):
    body = json.dumps(payload or {}).encode()
    req = urllib.request.Request(
        BASE + path, data=body, headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            try:
                return resp.status, dict(resp.headers), json.loads(raw.decode())
            except json.JSONDecodeError:
                return resp.status, dict(resp.headers), raw
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, dict(exc.headers), json.loads(raw.decode())
        except json.JSONDecodeError:
            return exc.code, dict(exc.headers), raw


def post_retrieve(payload: dict, timeout: int = 300):
    """POST /retrieve 并按二进制 WAV 读取（错误体尝试解析 JSON）。"""
    body = json.dumps(payload).encode()
    req = urllib.request.Request(
        BASE + "/retrieve", data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, resp.headers, resp.read(), None
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            err = json.loads(raw.decode())
        except json.JSONDecodeError:
            err = {"raw": raw[:200].decode(errors="replace")}
        return exc.code, exc.headers, None, err


def base_payload(mode: str = "low-io") -> dict:
    return {
        "image": "recorder.img",
        "left_name": META["left"]["name83"],
        "right_name": META["right"]["name83"],
        "left_sha256": META["left"]["sha256"],
        "right_sha256": META["right"]["sha256"],
        "sample_rate": META["sample_rate"],
        "mode": mode,
    }


def job_id_from_disposition(headers: dict) -> str | None:
    for k, v in headers.items():
        if k.lower() == "content-disposition" and "stereo_" in v:
            name = v.split("filename=", 1)[1].strip().strip('"')
            return name[len("stereo_"):-len(".wav")]
    return None


def verify_wav(blob: bytes, tag: str) -> None:
    pcm = META["pcm_bytes_per_channel"]
    check(f"{tag}: WAV 大小", len(blob) == 44 + 2 * pcm, f"{len(blob)}")
    with wave.open(io.BytesIO(blob), "rb") as wf:
        check(
            f"{tag}: WAV 参数",
            wf.getnchannels() == 2 and wf.getsampwidth() == 2
            and wf.getframerate() == META["sample_rate"]
            and wf.getnframes() == pcm // 2,
            f"ch={wf.getnchannels()} rate={wf.getframerate()} frames={wf.getnframes()}",
        )
        frames = wf.readframes(wf.getnframes())
    st = array("h")
    st.frombytes(frames)
    left = array("h", st[0::2]).tobytes()
    right = array("h", st[1::2]).tobytes()
    hl = hashlib.sha256(left).hexdigest()
    hr = hashlib.sha256(right).hexdigest()
    check(f"{tag}: 左声道 SHA-256", hl == META["left"]["sha256"], hl[:16] + "...")
    check(f"{tag}: 右声道 SHA-256", hr == META["right"]["sha256"], hr[:16] + "...")


class PausedRetrieve(threading.Thread):
    """后台发起一单 low-io；读到 PAUSE_READ_BYTES 后暂停，等 resume 再收完。"""

    def __init__(self, tag: str):
        super().__init__(daemon=True)
        self.tag = tag
        self.headers_event = threading.Event()
        self.paused_event = threading.Event()
        self.resume_event = threading.Event()
        self.job_id: str | None = None
        self.status: int | None = None
        self.headers: dict = {}
        self.blob = b""
        self.error: str = ""
        self._prefix = b""

    def run(self) -> None:
        try:
            conn = http.client.HTTPConnection(
                BASE.replace("http://", "").replace("https://", ""), timeout=300
            )
            conn.request(
                "POST",
                "/retrieve",
                body=json.dumps(base_payload("low-io")).encode(),
                headers={"Content-Type": "application/json"},
            )
            resp = conn.getresponse()
            self.status = resp.status
            self.headers = {k: v for k, v in resp.getheaders()}
            self.job_id = job_id_from_disposition(self.headers)
            self.headers_event.set()
            if resp.status != 200:
                self.error = resp.read().decode(errors="replace")[:500]
                self.paused_event.set()
                return
            # 先收一小块，制造“第一单暂停接收”
            got = 0
            while got < PAUSE_READ_BYTES:
                chunk = resp.read(min(1 << 20, PAUSE_READ_BYTES - got))
                if not chunk:
                    break
                self._prefix += chunk
                got += len(chunk)
            self.paused_event.set()
            if not self.resume_event.wait(timeout=WAIT_TIMEOUT):
                self.error = "resume timeout"
                return
            rest = resp.read()
            self.blob = self._prefix + (rest or b"")
            conn.close()
        except Exception as exc:  # noqa: BLE001 - 测试线程需记录任何失败
            self.error = repr(exc)
            self.headers_event.set()
            self.paused_event.set()


def wait_volume_status() -> dict:
    return get_json("/spill/volumes")


def find_volume(status: dict, vid: str) -> dict:
    for v in status["volumes"]:
        if v["id"] == vid:
            return v
    raise KeyError(vid)


def main() -> int:
    print("== 0. 健康与卷清单 ==", flush=True)
    h = get_json("/health")
    check("health ok", h.get("status") == "ok", str(h))
    st0 = wait_volume_status()
    check("查询返回卷列表", isinstance(st0.get("volumes"), list) and len(st0["volumes"]) >= 2,
          f"{[v['id'] for v in st0['volumes']]}")
    for v in st0["volumes"]:
        print(f"   volume {v['id']}: path={v['path']} active={v['active']} "
              f"writable={v['writable']} free={v['free_bytes_mib']}MiB "
              f"staged={v['staged_bytes_mib']}MiB jobs={v['in_use_jobs']}", flush=True)

    old_id = os.environ.get("OLD_VOLUME") or st0["current_volume_id"]
    new_id = os.environ.get("NEW_VOLUME")
    if not new_id:
        candidates = [v["id"] for v in st0["volumes"] if v["id"] != old_id and v["writable"]]
        check("存在第二个可写目标卷", bool(candidates), str([(v['id'], v['writable']) for v in st0['volumes']]))
        new_id = candidates[0] if candidates else st0["volumes"][1]["id"]
    ro_id = os.environ.get("RO_VOLUME")
    if not ro_id:
        ro = next((v["id"] for v in st0["volumes"] if not v["writable"] and v["id"] != old_id), None)
        ro_id = ro
    check("启动时当前卷为旧卷", st0["current_volume_id"] == old_id,
          f"current={st0['current_volume_id']} old={old_id}")
    print(f"   角色：old={old_id} new={new_id} ro={ro_id}", flush=True)

    wav_total = 44 + 2 * META["pcm_bytes_per_channel"]

    # ---------- 1. 第一单在旧卷写到约半份 ----------
    print("\n== 1. 第一单启动，等待旧卷暂存到约半份 WAV ==", flush=True)
    job1 = PausedRetrieve("job1")
    job1.start()
    # 注意：不能在这里等 headers_event —— low-io 的响应头在整份 WAV 写完后
    # 才到达，而换卷必须发生在写途中。卷状态轮询本身会发现该 writing 作业。

    captured_job_id: str | None = None
    old_staged_at_switch = 0
    saw_growth = False
    deadline = time.monotonic() + WAIT_TIMEOUT
    while time.monotonic() < deadline:
        try:
            st = wait_volume_status()
            oldv = find_volume(st, old_id)
        except Exception:
            time.sleep(POLL_INTERVAL)
            continue
        sb = oldv["staged_bytes"]
        if sb > 0:
            saw_growth = True
            refs = [j["job_id"] for j in oldv.get("jobs", []) if j.get("phase") == "writing"]
            if refs:
                captured_job_id = refs[0]
        if sb >= SWITCH_AT_BYTES:
            old_staged_at_switch = sb
            if not captured_job_id and oldv.get("jobs"):
                captured_job_id = oldv["jobs"][0]["job_id"]
            break
        time.sleep(POLL_INTERVAL)

    check("旧卷暂存字节确实增长", saw_growth, "")
    check(
        "换卷时机约为半份 WAV（40~60 MiB）",
        40 * 2 ** 20 <= old_staged_at_switch <= 60 * 2 ** 20,
        f"switch at {old_staged_at_switch / 2**20:.2f} MiB "
        f"(WAV={wav_total / 2**20:.2f} MiB, threshold={SWITCH_AT_BYTES / 2**20:.0f})",
    )
    check("状态中能看到旧卷在用作业", bool(captured_job_id), f"job={captured_job_id}")
    print(f"   换卷点旧卷暂存 {old_staged_at_switch/2**20:.2f} MiB，作业 {captured_job_id}", flush=True)

    # ---------- 2. 确认切换到新卷 ----------
    print(f"\n== 2. POST /spill/switch -> {new_id} ==", flush=True)
    code, _hdr, sw = post_json("/spill/switch", {"volume": new_id, "confirm": True})
    check("切换 HTTP 200", code == 200, f"code={code} body={str(sw)[:300]}")
    if isinstance(sw, dict):
        check("切换返回 changed=true", sw.get("changed") is True, str(sw.get("changed")))
        check("切换后当前卷为新卷", sw.get("current_volume_id") == new_id,
              str(sw.get("current_volume_id")))
        mig = sw.get("migrated_job_ids") or []
        check("写中第一单被迁移", captured_job_id in mig if captured_job_id else bool(mig),
              f"migrated={mig} captured={captured_job_id}")
        check("切换报告额外暂存写入（迁移复制字节）",
              (sw.get("extra_staging_bytes") or 0) >= 40 * 2 ** 20,
              f"extra={sw.get('extra_staging_bytes')}")
        migs = sw.get("migrations") or []
        if migs:
            m0 = migs[0]
            check("迁移记录 from=old to=new",
                  m0.get("from_volume") == old_id and m0.get("to_volume") == new_id,
                  json.dumps(m0, ensure_ascii=False)[:240])
            check("迁移复制字节与半份前缀吻合",
                  40 * 2 ** 20 <= m0.get("bytes_copied", 0) <= 60 * 2 ** 20,
                  f"{m0.get('bytes_copied') / 2**20:.2f} MiB")

    st_after = wait_volume_status()
    check("查询接口当前卷已更新", st_after["current_volume_id"] == new_id,
          st_after["current_volume_id"])
    oldv_after = find_volume(st_after, old_id)
    newv_after = find_volume(st_after, new_id)
    check("退下卷状态为 retired", oldv_after["state"] == "retired" and oldv_after["active"] is False,
          f"state={oldv_after['state']}")
    check("新卷状态为 active", newv_after["state"] == "active" and newv_after["active"] is True,
          f"state={newv_after['state']}")
    check("迁移后旧卷半成品已移走（staged=0 或仅剩下载文件）",
          oldv_after["staged_bytes"] == 0 or oldv_after["in_use_jobs"] == 0,
          f"old staged={oldv_after['staged_bytes_mib']}MiB jobs={oldv_after['in_use_jobs']}")

    # ---------- 3. 等第一单进入“暂停接收” ----------
    print("\n== 3. 等待第一单响应头并暂停接收 ==", flush=True)
    if not job1.paused_event.wait(timeout=WAIT_TIMEOUT):
        check("第一单进入暂停", False, job1.error or "timeout")
    else:
        check("第一单 HTTP 200", job1.status == 200, f"status={job1.status} err={job1.error[:200]}")
        check("第一单 job id 与状态中的作业一致",
              job1.job_id is not None and (captured_job_id is None or job1.job_id == captured_job_id),
              f"header_jid={job1.job_id} captured={captured_job_id}")
        print(f"   第一单 {job1.job_id} 已接收 {len(job1._prefix)} 字节后暂停", flush=True)

    # ---------- 4. 第二单在新卷完成取回（第一单仍暂停） ----------
    print("\n== 4. 第二单在新卷完整取回 ==", flush=True)
    code2, h2, blob2, err2 = post_retrieve(base_payload("low-io"), timeout=300)
    check("第二单 HTTP 200", code2 == 200 and isinstance(blob2, bytes),
          f"code={code2} err={str(err2)[:200]}")
    jid2 = job_id_from_disposition(h2)
    check("第二单响应带 job 文件名", bool(jid2), str(h2.get("Content-Disposition")))
    if isinstance(blob2, bytes):
        (OUT / "switch_job2.wav").write_bytes(blob2)
        verify_wav(blob2, "第二单(新卷)")
    if jid2:
        c2 = get_json(f"/counters/{jid2}")
        print("   第二单 counters:", json.dumps(
            {k: c2.get(k) for k in ("status", "volume_id", "stage_phase",
                                    "image_bytes_read_mib", "body_bytes_written_mib",
                                    "body_bytes_served_mib", "budgets_ok")},
            ensure_ascii=False), flush=True)
        check("第二单落在新卷", c2.get("volume_id") == new_id, str(c2.get("volume_id")))
        check("第二单镜像实读 <=98MiB", c2["image_bytes_read"] <= 98 * 2 ** 20,
              f"{c2['image_bytes_read_mib']} MiB")
        check("第二单 budgets_ok", c2.get("budgets_ok") is True, str(c2.get("budgets_ok")))
        check("第二单正文写盘=WAV 长度", c2["body_bytes_written"] == wav_total,
              str(c2["body_bytes_written"]))

    # ---------- 5. 恢复第一单并收完 ----------
    print("\n== 5. 恢复第一单接收并校验 ==", flush=True)
    job1.resume_event.set()
    job1.join(timeout=WAIT_TIMEOUT)
    check("第一单线程正常结束", not job1.is_alive() and not job1.error, job1.error)
    if job1.blob:
        (OUT / "switch_job1.wav").write_bytes(job1.blob)
        verify_wav(job1.blob, "第一单(跨卷迁移)")
        check("两单 WAV 完全一致",
              hashlib.sha256(job1.blob).hexdigest()
              == hashlib.sha256((OUT / "switch_job2.wav").read_bytes()).hexdigest(),
              "")
    jid1 = job1.job_id or captured_job_id
    if jid1:
        # 等后台清理完成，再读最终计数
        c1 = None
        for _ in range(50):
            c1 = get_json(f"/counters/{jid1}")
            if c1.get("stage_phase") in ("done", "discarded") or c1.get("status") == "succeeded":
                # succeeded 在 FileResponse 返回时即置位；清理可能稍晚
                if c1.get("stage_phase") == "done":
                    break
            time.sleep(0.2)
        print("   第一单 counters:", json.dumps(
            {k: c1.get(k) for k in ("status", "volume_id", "stage_phase",
                                    "image_bytes_read_mib", "body_bytes_written_mib",
                                    "body_bytes_served_mib", "budgets_ok",
                                    "volume_relocations")},
            ensure_ascii=False)[:600], flush=True)
        check("第一单镜像实读 <=98MiB", c1["image_bytes_read"] <= 98 * 2 ** 20,
              f"{c1['image_bytes_read_mib']} MiB")
        check("第一单最终位于新卷（迁移生效）", c1.get("volume_id") == new_id,
              str(c1.get("volume_id")))
        relocs = c1.get("volume_relocations") or []
        check("第一单留有 old->new 迁移记录",
              any(r.get("from_volume") == old_id and r.get("to_volume") == new_id for r in relocs),
              json.dumps(relocs, ensure_ascii=False)[:300])
        check("第一单 budgets_ok", c1.get("budgets_ok") is True, str(c1.get("budgets_ok")))
        check("第一单网络发送=WAV 长度", c1.get("body_bytes_served") == wav_total,
              str(c1.get("body_bytes_served")))

    # ---------- 6. 切回旧卷 ----------
    print(f"\n== 6. 切回 {old_id} ==", flush=True)
    code, _h, swb = post_json("/spill/switch", {"volume": old_id})
    check("切回 HTTP 200", code == 200, f"code={code} body={str(swb)[:200]}")
    if isinstance(swb, dict):
        check("切回 changed=true 且当前=old",
              swb.get("changed") is True and swb.get("current_volume_id") == old_id,
              f"changed={swb.get('changed')} current={swb.get('current_volume_id')}")
    st_back = wait_volume_status()
    check("查询确认当前卷切回 old", st_back["current_volume_id"] == old_id,
          st_back["current_volume_id"])
    # 再切到新卷，验证往返与幂等
    code, _h, swc = post_json("/spill/switch", {"volume": new_id})
    check("再次切到 new HTTP 200", code == 200 and isinstance(swc, dict)
          and swc.get("current_volume_id") == new_id, f"code={code}")
    code, _h, swd = post_json("/spill/switch", {"volume": new_id})
    check("切到当前卷幂等 no-op", code == 200 and isinstance(swd, dict)
          and swd.get("changed") is False, f"code={code} changed={swd.get('changed') if isinstance(swd,dict) else None}")

    # 未知卷
    code, _h, swe = post_json("/spill/switch", {"volume": "does-not-exist"})
    check("未知卷切换被拒(4xx)", 400 <= code < 500, f"code={code}")
    st_unchanged = wait_volume_status()
    check("拒绝未知卷后当前卷不变", st_unchanged["current_volume_id"] == new_id,
          st_unchanged["current_volume_id"])

    # 缺少目标
    code, _h, _ = post_json("/spill/switch", {})
    check("缺少目标卷返回 422", code == 422, f"code={code}")

    # ---------- 7. 只读目标拒绝切换 ----------
    print(f"\n== 7. 只读目标 {ro_id} 拒绝切换 ==", flush=True)
    current_before_ro = wait_volume_status()["current_volume_id"]
    if ro_id:
        code, _h, ror = post_json("/spill/switch", {"volume": ro_id})
        check("只读目标切换被拒(4xx)", 400 <= code < 500, f"code={code} body={str(ror)[:240]}")
        st_ro = wait_volume_status()
        check("只读拒绝后当前卷保持不变", st_ro["current_volume_id"] == current_before_ro,
              f"before={current_before_ro} after={st_ro['current_volume_id']}")
        # 状态里该卷确实标记只读/不可写
        rov = find_volume(st_ro, ro_id)
        check("只读卷状态 writable=false", rov.get("writable") is False or rov.get("read_only") is True,
              f"writable={rov.get('writable')} reason={rov.get('writable_reason')}")
        # 之后向可写卷切换仍正常，证明状态未被污染
        code, _h, swok = post_json("/spill/switch", {"volume": old_id})
        check("只读拒绝后仍可正常切换", code == 200 and isinstance(swok, dict)
              and swok.get("current_volume_id") == old_id, f"code={code}")
        post_json("/spill/switch", {"volume": new_id})  # 恢复
    else:
        check("存在只读目标卷用于拒绝用例（可用 RO_VOLUME 指定）", False, "未发现只读卷")

    # ---------- 8. 清理与最终无残留 ----------
    print("\n== 8. 清理接口与临时文件回收 ==", flush=True)
    # 等后台清理把两个已完成作业的 tmp 删掉
    cleaned = False
    for _ in range(60):
        st = wait_volume_status()
        if all(v["staged_files"] == 0 for v in st["volumes"]):
            cleaned = True
            break
        time.sleep(0.25)
    check("完成后所有卷暂存文件清零（后台删除）", cleaned,
          json.dumps([(v["id"], v["staged_files"], v["staged_bytes_mib"])
                      for v in wait_volume_status()["volumes"]], ensure_ascii=False))

    code, _h, cl = post_json("/spill/cleanup", {"volume": old_id})
    check("清理旧卷 HTTP 200", code == 200 and isinstance(cl, dict), f"code={code} {str(cl)[:200]}")
    code, _h, clall = post_json("/spill/cleanup", {})
    check("清理全部卷 HTTP 200", code == 200 and isinstance(clall, dict), f"code={code}")
    code, _h, clbad = post_json("/spill/cleanup", {"volume": "nope"})
    check("清理未知卷返回 4xx", 400 <= code < 500, f"code={code}")

    # 磁盘上也不应有 wav_*.tmp 残留
    leftovers = []
    for v in wait_volume_status()["volumes"]:
        d = Path(v["path"])
        if d.exists():
            leftovers.extend(str(p) for p in d.glob("wav_*.wav.tmp"))
    check("磁盘无 wav_*.wav.tmp 残留", not leftovers, str(leftovers[:5]))

    print("\n" + "=" * 60)
    print(f"换卷场景总计 {PASS} 通过 / {FAIL} 失败")
    (OUT / "switch_selftest_result.txt").write_text(
        "\n".join(RESULTS) + f"\n\n{PASS} passed, {FAIL} failed\n"
    )
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
