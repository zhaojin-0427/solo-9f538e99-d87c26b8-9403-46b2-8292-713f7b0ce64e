"""录音机 FAT16 双路 PCM 取回服务。

流程：只读打开分区镜像 -> 校验引导扇区 -> 根目录定位左右 8.3 文件 ->
分别在两张 FAT 上尝试完整簇链 -> 跨表配对且两路簇不共用 ->
两路 SHA-256 全部核准 -> 输出 16 位立体声 WAV。

两档：
* low-io   ：单遍顺序读镜像（读 <=98 MiB 档），先落 WAV 临时文件再回传；
* zero-tmp ：两遍按链读（读 <=194 MiB 档），先核哈希、再流式直发，正文零写盘。
"""
from __future__ import annotations

import hashlib
import resource
import threading
import time
import uuid
from array import array
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import AsyncIterator, Iterator, Optional

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, StreamingResponse
from pydantic import BaseModel, Field, field_validator
from starlette.background import BackgroundTask

from . import audio
from .config import (
    ACTIVE_SPILL_VOLUME,
    CHUNK_BYTES,
    FAT_PAGE_BYTES,
    IMAGE_ROOT,
    SPILL_DIR,
    SPILL_VOLUME_SPECS,
)
from .fat16 import (
    ChainError,
    FatError,
    RootEntry,
    Fat16Image,
    find_root_entry,
    open_fat16,
    walk_fat_chain,
)
from .reader import CountingReader
from .volumes import StagedWav, SwitchError, VolumeManager

# 预算（字节），与任务约束一致
LOW_IO_READ_BUDGET = 98 * 2 ** 20
LOW_IO_WRITE_BUDGET = 98 * 2 ** 20
ZERO_TMP_READ_BUDGET = 194 * 2 ** 20

# 暂存卷管理器：进程内单例，持有两个（或多个）已挂载卷与当前活跃卷。
# 单 worker 部署（Dockerfile CMD 固定 --workers 1），状态全部在进程内。
VOLUME_MANAGER = VolumeManager(SPILL_VOLUME_SPECS, ACTIVE_SPILL_VOLUME)


# ---------------------------------------------------------------- 数据模型


class RetrieveRequest(BaseModel):
    image: str = Field(
        ...,
        description="IMAGE_ROOT 下的分区镜像文件名（不允许绝对路径或 ..）",
        examples=["recorder.img"],
    )
    left_name: str = Field(..., description="左声道根目录 8.3 文件名", examples=["LEFTCHNL.WAV"])
    right_name: str = Field(..., description="右声道根目录 8.3 文件名", examples=["RGHTCHNL.WAV"])
    left_sha256: str = Field(..., description="左声道原始 PCM 的期望 SHA-256（hex）")
    right_sha256: str = Field(..., description="右声道原始 PCM 的期望 SHA-256（hex）")
    sample_rate: int = Field(..., gt=0, le=192000, description="两路共同采样率 Hz", examples=[48000])
    mode: str = Field(
        "low-io",
        description="low-io：低读量档（镜像读/正文写各 <=98MiB）；"
        "zero-tmp：零落盘档（镜像读 <=194MiB，正文不写盘）",
    )

    @field_validator("left_sha256", "right_sha256")
    @classmethod
    def _hex64(cls, v: str) -> str:
        v = v.strip().lower()
        if len(v) != 64 or any(c not in "0123456789abcdef" for c in v):
            raise ValueError("SHA-256 必须是 64 位小写 hex")
        return v

    @field_validator("mode")
    @classmethod
    def _mode(cls, v: str) -> str:
        if v not in ("low-io", "zero-tmp"):
            raise ValueError("mode 只能是 low-io 或 zero-tmp")
        return v


# ---------------------------------------------------------------- 作业记账


@dataclass
class Job:
    id: str
    started_at: float
    mode: str
    status: str = "running"                     # running|succeeded|rejected|error
    detail: str = ""
    image_bytes_read: int = 0
    body_bytes_written: int = 0      # WAV 正文实际写盘字节（zero-tmp 恒为 0）
    body_bytes_served: int = 0       # WAV 正文经 HTTP 发出的字节（下载阶段累计）
    wav_bytes: int = 0
    digest_left: str = ""
    digest_right: str = ""
    pair: Optional[dict] = None
    reader: Optional[CountingReader] = field(default=None, repr=False)
    tmp_path: Optional[Path] = None
    stage: Optional[StagedWav] = field(default=None, repr=False)
    lock: threading.Lock = field(default_factory=threading.Lock)

    def volume_info(self) -> dict:
        """该作业当前暂存卷与迁移信息（zero-tmp 无暂存文件，返回空）。"""
        if self.stage is None:
            return {"volume_id": None, "stage_phase": None, "relocations": []}
        brief = self.stage.brief()
        return {
            "volume_id": brief["volume_id"],
            "stage_phase": brief["phase"],
            "relocations": brief["relocations"],
        }

    def snapshot(self) -> dict:
        read_budget = LOW_IO_READ_BUDGET if self.mode == "low-io" else ZERO_TMP_READ_BUDGET
        write_budget = LOW_IO_WRITE_BUDGET if self.mode == "low-io" else 0
        volume_info = self.volume_info()
        return {
            "job_id": self.id,
            "status": self.status,
            "mode": self.mode,
            "detail": self.detail,
            "image_bytes_read": self.image_bytes_read,
            "image_bytes_read_mib": round(self.image_bytes_read / 2 ** 20, 3),
            "body_bytes_written": self.body_bytes_written,
            "body_bytes_written_mib": round(self.body_bytes_written / 2 ** 20, 3),
            "body_bytes_served": self.body_bytes_served,
            "body_bytes_served_mib": round(self.body_bytes_served / 2 ** 20, 3),
            "wav_bytes": self.wav_bytes,
            "digest_left": self.digest_left,
            "digest_right": self.digest_right,
            "pair": self.pair,
            "volume_id": volume_info["volume_id"],
            "stage_phase": volume_info["stage_phase"],
            "volume_relocations": volume_info["relocations"],
            "budgets_ok": (
                self.image_bytes_read <= read_budget
                and self.body_bytes_written <= write_budget
            ),
            "read_budget_mib": read_budget // 2 ** 20,
            "write_budget_mib": write_budget // 2 ** 20,
        }


JOBS: dict[str, Job] = {}
JOBS_LOCK = threading.Lock()


def _new_job(mode: str) -> Job:
    job = Job(id=uuid.uuid4().hex, started_at=time.time(), mode=mode)
    with JOBS_LOCK:
        JOBS[job.id] = job
        # 进程内只保留最近 100 个作业，避免长期运行无限增长
        if len(JOBS) > 100:
            for old_id in sorted(JOBS, key=lambda k: JOBS[k].started_at)[: len(JOBS) - 100]:
                JOBS.pop(old_id, None)
    return job


def _safe_image_path(name: str) -> Path:
    if not name or name in (".", ".."):
        raise HTTPException(status_code=400, detail="镜像文件名非法")
    p = Path(name)
    if p.is_absolute() or any(part == ".." for part in p.parts):
        raise HTTPException(status_code=400, detail="只允许给出 IMAGE_ROOT 内的相对文件名")
    full = (IMAGE_ROOT / p).resolve()
    try:
        full.relative_to(IMAGE_ROOT)
    except ValueError:
        raise HTTPException(status_code=400, detail="镜像路径越出 IMAGE_ROOT")
    if not full.is_file():
        raise HTTPException(status_code=404, detail=f"镜像 {name} 不存在或不是普通文件")
    return full


# ---------------------------------------------------------------- 簇链配对


def _choose_pair(
    img: Fat16Image,
    left: RootEntry,
    right: RootEntry,
) -> tuple[list[int], list[int], dict]:
    """每张表各试一路，允许跨表；返回第一组两路簇不共用的完整链配对。"""
    attempts: list[str] = []
    chains: dict[tuple[str, int], list[int]] = {}

    for side, entry in (("left", left), ("right", right)):
        for fat_index in (0, 1):
            try:
                chains[(side, fat_index)] = walk_fat_chain(
                    img, fat_index, entry, FAT_PAGE_BYTES
                )
            except ChainError as exc:
                attempts.append(f"{side} via FAT{fat_index + 1}: {exc}")

    for fat_l in (0, 1):
        for fat_r in (0, 1):
            cl = chains.get(("left", fat_l))
            cr = chains.get(("right", fat_r))
            if cl is None or cr is None:
                continue
            if set(cl).isdisjoint(cr):
                return cl, cr, {
                    "left_fat": fat_l + 1,
                    "right_fat": fat_r + 1,
                    "left_clusters": len(cl),
                    "right_clusters": len(cr),
                }
    reasons = "; ".join(attempts) or "两张表上都没有走出完整簇链"
    raise ChainError("找不到两路簇不共用的完整链配对 -> " + reasons)


# ---------------------------------------------------------------- 服务主体

app = FastAPI(
    title="FAT16 双路 PCM 录音取回服务",
    version="1.0.0",
    description="只读 FAT16 镜像，双分配表交叉配对簇链，双路 SHA-256 核准后发立体声 WAV。",
)


@app.get("/health")
def health() -> dict:
    return {
        "status": "ok",
        "image_root": str(IMAGE_ROOT),
        "spill_dir": str(SPILL_DIR),
        "spill_volumes": VOLUME_MANAGER.order,
        "active_spill_volume": VOLUME_MANAGER.active_id(),
    }


# ---------------------------------------------------------- 暂存卷在线切换


class SwitchVolumeRequest(BaseModel):
    """切换目标卷。

    目标卷 id 可放在 ``volume`` / ``target`` / ``target_volume`` /
    ``volume_id`` / ``id`` / ``to`` 任一字段（兼容不同调用方命名）；
    也可以用查询参数 ``?volume=old`` 或路径 ``/spill/switch/{volume_id}``。
    ``confirm`` 仅为值班流程的显式确认标记，缺省即视为确认执行。
    """

    model_config = {"extra": "allow"}

    volume: Optional[str] = None
    target: Optional[str] = None
    target_volume: Optional[str] = None
    volume_id: Optional[str] = None
    id: Optional[str] = None
    to: Optional[str] = None
    source: Optional[str] = None
    from_volume: Optional[str] = None
    confirm: Optional[bool] = None

    def target_id(self) -> Optional[str]:
        extra = self.model_extra or {}
        for value in (
            self.volume,
            self.target,
            self.target_volume,
            self.volume_id,
            self.id,
            self.to,
            extra.get("volume_name"),
            extra.get("name"),
        ):
            if isinstance(value, str) and value.strip():
                return value.strip()
        return None


class CleanupVolumesRequest(BaseModel):
    """清理暂存卷残留；``volume`` 缺省表示清理所有卷上的无主临时文件。"""

    model_config = {"extra": "allow"}

    volume: Optional[str] = None
    volume_id: Optional[str] = None


def _jobs_snapshot() -> list[Job]:
    """在 JOBS_LOCK 下复制作业引用列表，供卷状态遍历（避免并发改字典）。"""
    with JOBS_LOCK:
        return list(JOBS.values())


def _switch_to(target_id: str) -> dict:
    """执行切换并把结果并入完整卷状态返回；SwitchError 转成 HTTP 错误。"""
    try:
        result = VOLUME_MANAGER.switch(target_id, JOBS)
    except SwitchError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={
                "error": exc.error,
                "message": exc.message,
                **exc.extra,
                "current_volume_id": VOLUME_MANAGER.active_id(),
                "volumes": VOLUME_MANAGER.order,
            },
        )
    payload = VOLUME_MANAGER.status_payload(_jobs_snapshot())
    payload.update(result)
    return payload


@app.get("/spill/volumes", summary="查询暂存卷状态（当前卷/各卷暂存字节/在用作业）")
@app.get("/spill", summary="查询暂存卷状态（别名 /spill/volumes）")
@app.get("/spill/status", summary="查询暂存卷状态（别名 /spill/volumes）")
@app.get("/volumes", summary="查询暂存卷状态（别名 /spill/volumes）")
def spill_volumes() -> dict:
    """值班员据此判断当前用卷、各卷已暂存字节与在用作业，以及何时可卸旧卷。"""
    return VOLUME_MANAGER.status_payload(_jobs_snapshot())


@app.post(
    "/spill/switch",
    summary="在线切换活跃暂存卷（写中作业自动迁移，下载中作业留在原卷读完）",
)
def switch_spill(
    body: Optional[SwitchVolumeRequest] = None,
    volume: Optional[str] = Query(default=None, description="目标卷 id（查询参数形式）"),
) -> dict:
    target_id = None
    if body is not None:
        target_id = body.target_id()
    if not target_id and volume:
        target_id = volume.strip()
    if not target_id:
        raise HTTPException(
            status_code=422,
            detail={
                "error": "missing_target_volume",
                "message": "请求体或查询参数必须给出目标卷 id，如 {\"volume\": \"new\"}",
                "available": VOLUME_MANAGER.order,
                "current_volume_id": VOLUME_MANAGER.active_id(),
            },
        )
    return _switch_to(target_id)


@app.post(
    "/spill/switch/{volume_id}",
    summary="在线切换活跃暂存卷（路径参数形式）",
)
def switch_spill_by_path(volume_id: str) -> dict:
    return _switch_to(volume_id.strip())


@app.post("/volumes/switch", summary="在线切换活跃暂存卷（别名 /spill/switch）")
def switch_volumes_alias(
    body: Optional[SwitchVolumeRequest] = None,
    volume: Optional[str] = Query(default=None),
) -> dict:
    return switch_spill(body=body, volume=volume)


@app.post(
    "/spill/cleanup",
    summary="清理暂存卷上无在用作业引用的 WAV 临时文件（退下卷回收空间）",
)
def spill_cleanup(body: Optional[CleanupVolumesRequest] = None) -> dict:
    volume_id = None
    if body is not None:
        volume_id = body.volume or body.volume_id
    try:
        return VOLUME_MANAGER.cleanup(volume_id)
    except SwitchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


@app.post(
    "/spill/volumes/{volume_id}/cleanup",
    summary="清理指定暂存卷上的无主临时文件",
)
def spill_volume_cleanup(volume_id: str) -> dict:
    try:
        return VOLUME_MANAGER.cleanup(volume_id.strip())
    except SwitchError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message)


@app.get("/counters/{job_id}")
def counters(job_id: str) -> dict:
    """随时查询某作业的镜像实读/正文实写字节（下载阶段实时刷新）。"""
    with JOBS_LOCK:
        job = JOBS.get(job_id)
    if job is None:
        raise HTTPException(status_code=404, detail="job 不存在")
    with job.lock:
        snap = job.snapshot()
        if job.reader is not None:
            snap["image_bytes_read_live"] = job.reader.bytes_read
            snap["image_bytes_read_live_mib"] = round(
                job.reader.bytes_read / 2 ** 20, 3
            )
    return snap


@app.get("/jobs")
def list_jobs() -> dict:
    with JOBS_LOCK:
        return {"jobs": [j.snapshot() for j in JOBS.values()]}


@app.get("/debug/memory")
def debug_memory() -> dict:
    """自测用：进程峰值 RSS（KiB，来自 getrusage；含解释器基线）。"""
    ru = resource.getrusage(resource.RUSAGE_SELF)
    return {
        "ru_maxrss_kib": ru.ru_maxrss,
        "ru_maxrss_mib": round(ru.ru_maxrss / 1024, 2),
        "limit_mib": 96,
    }


def _open_validated_image(path: Path) -> tuple[CountingReader, Fat16Image]:
    reader = CountingReader(path)
    try:
        img = open_fat16(reader)
    except FatError:
        reader.close()
        raise
    return reader, img


@contextmanager
def _job_scope(job: Job, keep_reader: bool = False) -> Iterator[None]:
    try:
        yield
    except HTTPException:
        if not keep_reader:
            _close_job_reader(job)
        raise
    except FatError as exc:
        job.status = "rejected"
        job.detail = str(exc)
        _close_job_reader(job)
        raise HTTPException(status_code=422, detail=str(exc))
    except Exception as exc:  # 防御性
        job.status = "error"
        job.detail = repr(exc)
        _close_job_reader(job)
        raise HTTPException(status_code=500, detail=f"服务内部错误: {exc!r}")
    finally:
        if not keep_reader:
            _close_job_reader(job)


def _close_job_reader(job: Job) -> None:
    if job.reader is not None:
        job.image_bytes_read = job.reader.bytes_read
        job.reader.close()
        job.reader = None


def _prepare(
    req: RetrieveRequest, job: Job
) -> tuple[Fat16Image, RootEntry, RootEntry, list[int], list[int], dict]:
    path = _safe_image_path(req.image)
    reader, img = _open_validated_image(path)
    job.reader = reader

    left = find_root_entry(img, req.left_name)
    right = find_root_entry(img, req.right_name)
    if left.file_size != right.file_size:
        raise ChainError(
            f"两路 PCM 长度不一致：{left.file_size} != {right.file_size}，无法组立体声"
        )
    if left.file_size % 2:
        raise ChainError("PCM 长度为奇数，不符合 16 位小端格式")

    chain_l, chain_r, pair = _choose_pair(img, left, right)
    job.pair = pair
    return img, left, right, chain_l, chain_r, pair


# ---------------------------------------------------------- 零落盘档（流式）


def _zero_tmp_response(
    request: "Request",
    job: Job,
    img: Fat16Image,
    chain_l: list[int],
    chain_r: list[int],
    size: int,
    sample_rate: int,
) -> StreamingResponse:
    header = audio.build_wav_header(sample_rate, size)
    # 阻塞式簇读/交织生成器，逐块在线程里取，事件循环保持可响应；
    # 每块前显式探测 ASGI 断连事件（spec>=2.4 下 send 不会立即报错）。
    block_iter = iter(audio.iter_stereo_blocks(img, chain_l, img, chain_r, size))

    def _next_or_none() -> Optional[bytes]:
        # 不能在线程里直接抛 StopIteration：Future 不允许传递该异常
        try:
            return next(block_iter)
        except StopIteration:
            return None

    async def generator() -> AsyncIterator[bytes]:
        import asyncio

        served = 0
        aborted = False
        try:
            yield header
            served += len(header)
            while True:
                if await request.is_disconnected():
                    aborted = True
                    return
                out = await asyncio.to_thread(_next_or_none)
                if out is None:
                    break
                served += len(out)
                with job.lock:
                    job.body_bytes_served = served
                yield out
            job.status = "succeeded"
            job.detail = "摘要核准，流式直发（WAV 正文零落盘）"
            job.wav_bytes = served
        except GeneratorExit:
            aborted = True
            raise
        except Exception as exc:
            job.status = "error"
            job.detail = f"流式输出中断: {exc!r}"
            raise
        finally:
            if aborted:
                job.status = "aborted"
                job.detail = f"客户端在下载 {served} 字节后断开"
            # 下载阶段的实读也计入计数器；reader 生命周期延迟到流结束。
            # zero-tmp 从不写盘：body_bytes_written 保持 0，只累计网络发送量。
            with job.lock:
                job.body_bytes_served = served
                _close_job_reader(job)

    return StreamingResponse(
        generator(),
        media_type="audio/wav",
        headers={
            "Content-Disposition": f'attachment; filename="stereo_{job.id}.wav"',
            "X-Job-Id": job.id,
        },
    )


# ---------------------------------------------------------- 低读量档（单遍）


def _low_io_retrieve(
    job: Job,
    req: RetrieveRequest,
    img: Fat16Image,
    left: RootEntry,
    right: RootEntry,
    chain_l: list[int],
    chain_r: list[int],
) -> FileResponse:
    # 在当前活跃卷上创建作业专属暂存文件；create_stage 与切换互斥，
    # 因此本作业要么落在切换前的旧卷（写途中可被 switch 迁移），
    # 要么落在切换后的新卷，不会出现“切换后仍往退下卷写”的竞态。
    stage = VOLUME_MANAGER.create_stage(job.id)
    job.stage = stage
    job.tmp_path = stage.path
    h_l = hashlib.sha256()
    h_r = hashlib.sha256()
    written = 0

    def _fail_stage() -> None:
        stage.discard()
        VOLUME_MANAGER.unregister_stage(job.id)
        job.tmp_path = None

    try:
        # WAV 头与正文都经 StagedWav 写入：切换迁移时换柄对本循环透明
        stage.write(audio.build_wav_header(req.sample_rate, left.file_size))
        written += 44
        job.body_bytes_written = written

        remaining = left.file_size
        pos = 0
        # 每次按物理块大小推进，簇链顺序读，整盘只过一遍
        step = max(1, CHUNK_BYTES // img.cluster_size)
        while remaining:
            idx1 = min(pos + step, len(chain_l))
            raw_l = b"".join(
                img.reader.pread(img.cluster_offset(c), img.cluster_size)
                for c in chain_l[pos:idx1]
            )
            raw_r = b"".join(
                img.reader.pread(img.cluster_offset(c), img.cluster_size)
                for c in chain_r[pos:idx1]
            )
            take = min(remaining, len(raw_l), len(raw_r))
            raw_l, raw_r = raw_l[:take], raw_r[:take]
            h_l.update(raw_l)
            h_r.update(raw_r)

            a_l = array("h")
            a_l.frombytes(raw_l)
            a_r = array("h")
            a_r.frombytes(raw_r)
            stereo = array("h", bytes(4 * len(a_l)))
            stereo[0::2] = a_l
            stereo[1::2] = a_r
            payload = stereo.tobytes()
            stage.write(payload)
            written += len(payload)
            # 实时记账：值班员轮询卷状态/计数器即可看到约半份进度
            job.body_bytes_written = written

            remaining -= take
            pos = idx1
    except BaseException:
        _fail_stage()
        raise

    digest_l, digest_r = h_l.hexdigest(), h_r.hexdigest()
    job.digest_left, job.digest_right = digest_l, digest_r
    job.body_bytes_written = written
    job.image_bytes_read = img.reader.bytes_read

    if digest_l != req.left_sha256 or digest_r != req.right_sha256:
        _fail_stage()
        job.status = "rejected"
        job.detail = "SHA-256 核准失败，已删除临时 WAV，拒绝输出"
        raise HTTPException(
            status_code=422,
            detail={
                "error": "digest_mismatch",
                "left_expected": req.left_sha256,
                "left_actual": digest_l,
                "right_expected": req.right_sha256,
                "right_actual": digest_r,
            },
        )

    # 全文写完且摘要核准：文件封板，之后切换不再迁移它，
    # FileResponse 直接按当前路径（可能已随写中迁移位于新卷）发送。
    stage.seal()
    stage.mark_serving()
    job.status = "succeeded"
    job.detail = "摘要核准，临时 WAV 回传后即删"
    job.wav_bytes = written

    def _cleanup() -> None:
        # FileResponse 完整发送后才执行：回写网络发送量并删除临时文件
        job.body_bytes_served = written
        stage.cleanup_after_send()
        VOLUME_MANAGER.unregister_stage(job.id)
        job.tmp_path = None

    return FileResponse(
        stage.path,
        media_type="audio/wav",
        filename=f"stereo_{job.id}.wav",
        background=BackgroundTask(_cleanup),
    )


# ---------------------------------------------------------------- 入口


@app.post("/retrieve")
def retrieve(req: RetrieveRequest, request: Request):
    """按请求档取回立体声 WAV；任何校验不过返回 4xx 且不输出音频。"""
    job = _new_job(req.mode)
    keep_reader = req.mode == "zero-tmp"
    with _job_scope(job, keep_reader=keep_reader):
        img, left, right, chain_l, chain_r, _pair = _prepare(req, job)

        if req.mode == "zero-tmp":
            # 第一遍：按链读，核两路摘要。不过则 422，且从未产生 WAV 正文。
            digest_l = audio.hash_channel(img, chain_l, left.file_size)
            digest_r = audio.hash_channel(img, chain_r, right.file_size)
            job.digest_left, job.digest_right = digest_l, digest_r
            if digest_l != req.left_sha256 or digest_r != req.right_sha256:
                _close_job_reader(job)
                job.status = "rejected"
                job.detail = "SHA-256 核准失败，拒绝输出"
                raise HTTPException(
                    status_code=422,
                    detail={
                        "error": "digest_mismatch",
                        "left_expected": req.left_sha256,
                        "left_actual": digest_l,
                        "right_expected": req.right_sha256,
                        "right_actual": digest_r,
                    },
                )
            # 第二遍读发生在响应体生成期间，下载阶段计数仍持续累计；
            # reader 由 StreamingResponse 生成器在流结束时关闭
            return _zero_tmp_response(
                request, job, img, chain_l, chain_r, left.file_size, req.sample_rate
            )

        return _low_io_retrieve(job, req, img, left, right, chain_l, chain_r)
