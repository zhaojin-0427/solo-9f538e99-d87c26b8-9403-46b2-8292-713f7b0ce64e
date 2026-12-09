"""暂存卷注册、在线切换，以及作业级 WAV 临时文件的写途中迁移。

场景：低读量档会把整份约 96 MiB 的 WAV 暂存到一个挂载卷上；旧卷剩余
空间不足时，值班员调用切换接口把新作业导向另一块已挂载卷。本模块保证：

* 新作业只在“当前活跃卷”上创建暂存文件；``create_stage`` 与 ``switch``
  由同一把控制锁串行化，切换确认后不会再有新写入落到退下卷；
* 已经写到一半的作业通过 :class:`StagedWav` 抽象写入。切换时把已写前缀
  复制到目标卷、校验字节数后把写句柄换到新文件（追加），写入循环无需
  感知，WAV 字节流不丢不重，作业最终仍返回完整 WAV；
* 已经写完、正由 FileResponse 发送的文件不迁移：留在原卷供下载收完，
  发送结束后由后台清理删除。退下卷因此只剩“读取在途下载 + 清理残留”；
* 目标卷不可写（权限/只读挂载/探针失败）时切换被拒绝，活跃卷与所有
  在途作业保持原样。

本模块只做文件与卷状态管理，不依赖 FastAPI，也不读取分区镜像。
"""
from __future__ import annotations

import errno
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Iterable, Optional

from .config import SpillVolumeSpec

if TYPE_CHECKING:  # 仅用于类型标注，避免与 main 循环导入
    from .main import Job

# 暂存文件名约定：wav_<job_id>.wav.tmp（与 main.py 旧命名一致）
STAGE_PREFIX = "wav_"
STAGE_SUFFIX = ".wav.tmp"

# StagedWav.phase 取值
PHASE_WRITING = "writing"    # 写入循环进行中（可迁移）
PHASE_SEALED = "sealed"      # 写入+核哈希完成，FileResponse 即将/正在发送
PHASE_SERVING = "serving"    # FileResponse 发送中
PHASE_DONE = "done"          # 发送后清理完成
PHASE_DISCARDED = "discarded"  # 作业失败，临时文件已删


class SwitchError(Exception):
    """切换被拒绝（未知卷/目标只读/迁移失败等），携带 HTTP 状态码与错误码。"""

    def __init__(self, status_code: int, error: str, message: str, **extra: Any):
        super().__init__(message)
        self.status_code = status_code
        self.error = error
        self.message = message
        self.extra = extra


@dataclass
class Volume:
    """一个已挂载的暂存卷（对应配置中的一个目录挂载点）。"""

    spec: SpillVolumeSpec
    _probe_cache: tuple[float, bool, str] = field(default=(0.0, False, ""), repr=False)
    _probe_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def id(self) -> str:
        return self.spec.id

    @property
    def path(self) -> Path:
        return self.spec.path

    def ensure_dir(self) -> None:
        """确保挂载点目录存在（只读卷上目录已存在时 mkdir(exist_ok=True) 无害）。"""
        self.path.mkdir(parents=True, exist_ok=True)

    def probe_writable(self, ttl: float = 1.5, force: bool = False) -> tuple[bool, str]:
        """实际创建并删除一个探针文件，检测写权限与只读挂载。

        ``os.access(W_OK)`` 无法发现只读挂载（权限位不变），所以必须真写。
        结果缓存 ``ttl`` 秒，避免状态轮询频繁造文件；切换路径用 ``force=True``
        取最新结果。
        """
        now = time.monotonic()
        with self._probe_lock:
            ts, ok, reason = self._probe_cache
            if not force and ttl > 0 and now - ts < ttl:
                return ok, reason
            ok, reason = self._probe_probe()
            self._probe_cache = (now, ok, reason)
            return ok, reason

    def _probe_probe(self) -> tuple[bool, str]:
        if self.spec.read_only:
            return False, "卷在配置中标记为只读（:ro）"
        try:
            self.path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return False, f"挂载点目录不可用：{exc!r}"
        probe = self.path / f".wprobe-{os.getpid()}-{uuid.uuid4().hex[:8]}"
        try:
            fd = os.open(probe, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            try:
                os.write(fd, b"ok")
                os.fsync(fd)
            finally:
                os.close(fd)
            probe.unlink(missing_ok=True)
            return True, ""
        except OSError as exc:
            try:
                probe.unlink(missing_ok=True)
            except OSError:
                pass
            return False, f"{exc.strerror or repr(exc)}（errno={exc.errno}）"

    def status_writable(self, is_active: bool) -> tuple[bool, str]:
        """状态查询用的可写性判断。

        活跃卷做（缓存的）真实写探针，以便值班员及时发现当前卷变只读/满；
        非活跃卷（已退下或备用）**不主动写探针**——切换确认后退下卷只供
        读取与清理，查询本身不应再向它写任何东西。非活跃卷沿用近期探针
        缓存，否则用 ``os.access`` 做权限位判断；真正切换时
        :meth:`probe_writable(force=True)` 仍会做权威探测。
        """
        if self.spec.read_only:
            return False, "卷在配置中标记为只读（:ro）"
        if is_active:
            return self.probe_writable()
        with self._probe_lock:
            ts, ok, reason = self._probe_cache
        if ts > 0 and time.monotonic() - ts < 60.0:
            return ok, reason
        try:
            writable = os.access(self.path, os.W_OK)
        except OSError as exc:
            return False, f"权限判断失败：{exc!r}"
        if not writable:
            return False, "当前进程对该目录无写权限（查询未做写探针）"
        return True, ""

    def disk_usage(self) -> dict[str, int]:
        """statfs 容量（字节）；路径异常时返回全 0。"""
        try:
            usage = shutil.disk_usage(self.path)
            return {
                "total_bytes": usage.total,
                "used_bytes": usage.used,
                "free_bytes": usage.free,
            }
        except OSError:
            return {"total_bytes": 0, "used_bytes": 0, "free_bytes": 0}

    def scan_staging(self) -> tuple[int, int, list[dict[str, Any]]]:
        """统计本卷上服务暂存文件的总字节、个数与明细（非递归，文件名固定扁平）。"""
        files: list[dict[str, Any]] = []
        total = 0
        try:
            entries = list(os.scandir(self.path))
        except FileNotFoundError:
            return 0, 0, files
        except OSError:
            return 0, 0, files
        for entry in entries:
            try:
                if not entry.is_file(follow_symlinks=False):
                    continue
                name = entry.name
                if not (name.startswith(STAGE_PREFIX) and name.endswith(STAGE_SUFFIX)):
                    continue
                st = entry.stat(follow_symlinks=False)
            except OSError:
                continue
            job_id = name[len(STAGE_PREFIX): -len(STAGE_SUFFIX)] or None
            total += st.st_size
            files.append({"name": name, "bytes": st.st_size, "job_id": job_id})
        return total, len(files), files


def _write_all(fh: Any, data: bytes) -> None:
    """对裸 FileIO 做完整写，处理短写。"""
    view = memoryview(data)
    while len(view):
        n = fh.write(view)
        if not n:
            raise OSError(errno.EIO, "写暂存文件返回 0 字节")
        view = view[n:]


class StagedWav:
    """单个 low-io 作业的 WAV 临时文件句柄，支持写途中跨卷迁移。

    所有写入都经过内部锁串行化；:meth:`relocate` 持有同一把锁复制前缀并
    更换底层文件，因此与写入循环天然互斥，迁移期间写入会短暂等待。
    """

    def __init__(self, job_id: str, volume: Volume):
        self.job_id = job_id
        self.volume = volume
        self.path: Path = volume.path / f"{STAGE_PREFIX}{job_id}{STAGE_SUFFIX}"
        self._lock = threading.RLock()
        self._fh: Any = open(self.path, "wb", buffering=0)
        self.logical_bytes = 0          # 经 write() 写入的逻辑字节（含 WAV 头）
        self.phase = PHASE_WRITING
        self.origin_volume_id = volume.id
        self.relocations: list[dict[str, Any]] = []
        self.legacy_paths: list[Path] = []
        self._closed = False

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        with self._lock:
            if self._closed:
                raise OSError(errno.EBADF, "暂存 WAV 句柄已关闭")
            _write_all(self._fh, data)
            self.logical_bytes += len(data)
            return len(data)

    def seal(self) -> None:
        """写入与核哈希完成，文件不再变化。"""
        with self._lock:
            if self.phase == PHASE_WRITING:
                self.phase = PHASE_SEALED

    def mark_serving(self) -> None:
        with self._lock:
            if self.phase == PHASE_WRITING:
                self.phase = PHASE_SEALED
            self.phase = PHASE_SERVING

    def brief(self) -> dict[str, Any]:
        with self._lock:
            return {
                "volume_id": self.volume.id,
                "phase": self.phase,
                "logical_bytes": self.logical_bytes,
                "path": str(self.path),
                "relocations": list(self.relocations),
            }

    def relocate(self, target: Volume) -> dict[str, Any]:
        """把当前已写前缀复制到 ``target`` 并把后续写入改到新卷。

        仅 ``writing`` 阶段可迁移。复制/校验/换柄任一失败都抛出异常且
        保持原句柄与原卷不变（调用方据此中止切换，活跃卷不翻转）。
        成功后旧前缀文件立即删除（它已被新文件取代）；删除失败则记入
        ``legacy_paths``，由最终清理或清理接口回收。
        """
        with self._lock:
            if self.phase != PHASE_WRITING:
                raise SwitchError(
                    409,
                    "job_not_relocatable",
                    f"作业 {self.job_id} 处于 {self.phase} 阶段，只有写入中的作业可迁移",
                )
            old_path = self.path
            from_volume_id = self.volume.id
            new_path = target.path / old_path.name
            if new_path.exists():
                raise SwitchError(
                    409,
                    "staging_file_exists",
                    f"目标卷已存在同名暂存文件 {new_path.name}，拒绝覆盖",
                )

            copied = 0
            try:
                with open(old_path, "rb", buffering=0) as src, open(
                    new_path, "wb", buffering=0
                ) as dst:
                    while True:
                        chunk = src.read(1 << 20)
                        if not chunk:
                            break
                        _write_all(dst, chunk)
                        copied += len(chunk)
                    os.fsync(dst.fileno())
                old_size = old_path.stat().st_size
                if copied != old_size:
                    raise OSError(f"迁移复制字节数不一致：复制 {copied} / 原文件 {old_size}")
            except BaseException:
                # 复制失败：删掉不完整的目标文件，原句柄/原路径保持可用
                try:
                    new_path.unlink(missing_ok=True)
                except OSError:
                    pass
                raise

            # 前缀完整：关闭旧写句柄，以追加方式打开新文件（前缀已在其中）
            self._fh.close()
            self._fh = open(new_path, "ab", buffering=0)
            self.volume = target
            self.path = new_path
            info = {
                "job_id": self.job_id,
                "from_volume": from_volume_id,
                "to_volume": target.id,
                "bytes_copied": copied,
                "old_path": str(old_path),
                "new_path": str(new_path),
            }
            self.relocations.append(info)
            try:
                old_path.unlink()
            except OSError:
                self.legacy_paths.append(old_path)
            return info

    def _close_handle(self) -> None:
        if not self._closed:
            try:
                self._fh.close()
            except OSError:
                pass
            self._closed = True

    def discard(self) -> None:
        """作业失败：关闭句柄并删除当前/遗留临时文件。"""
        with self._lock:
            self._close_handle()
            for p in [self.path, *self.legacy_paths]:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            self.phase = PHASE_DISCARDED

    def cleanup_after_send(self) -> None:
        """FileResponse 完整发送后的清理：关句柄、删临时文件。"""
        with self._lock:
            self._close_handle()
            for p in [self.path, *self.legacy_paths]:
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            self.phase = PHASE_DONE


class VolumeManager:
    """进程内暂存卷注册表与切换协调者（单 worker 下的进程内单例）。"""

    def __init__(self, specs: list[SpillVolumeSpec], active_id: str):
        self._volumes: dict[str, Volume] = {}
        self._order: list[str] = []
        for spec in specs:
            if spec.id in self._volumes:
                continue
            volume = Volume(spec)
            volume.ensure_dir()
            self._volumes[spec.id] = volume
            self._order.append(spec.id)
        if active_id not in self._volumes:
            active_id = self._order[0]
        self._active_id = active_id
        # 控制锁：串行化“选活跃卷+建 stage”与“切换+迁移”，关闭建作业与
        # 切换之间的竞态。
        self._ctl = threading.RLock()
        self._stages: dict[str, StagedWav] = {}

    # ------------------------------------------------------------ 基础访问

    @property
    def order(self) -> list[str]:
        return list(self._order)

    def get(self, volume_id: str) -> Optional[Volume]:
        return self._volumes.get(volume_id)

    def active(self) -> Volume:
        with self._ctl:
            return self._volumes[self._active_id]

    def active_id(self) -> str:
        with self._ctl:
            return self._active_id

    def create_stage(self, job_id: str) -> StagedWav:
        """为新作业在当前活跃卷上创建 WAV 暂存句柄（与切换互斥）。"""
        with self._ctl:
            volume = self._volumes[self._active_id]
            stage = StagedWav(job_id, volume)
            self._stages[job_id] = stage
            return stage

    def unregister_stage(self, job_id: str) -> None:
        with self._ctl:
            self._stages.pop(job_id, None)

    # ------------------------------------------------------------ 切换

    def switch(self, target_id: str, jobs: dict[str, "Job"]) -> dict[str, Any]:
        """把活跃卷切到 ``target_id``，并迁移所有仍在写入旧卷的作业。

        目标不可写或迁移失败时抛 :class:`SwitchError`，活跃卷不变。
        切到当前卷是幂等 no-op。
        """
        with self._ctl:
            target = self._volumes.get(target_id)
            if target is None:
                raise SwitchError(
                    404,
                    "unknown_volume",
                    f"未知暂存卷 {target_id!r}；已配置：{', '.join(self._order)}",
                    available=self._order,
                )

            previous_id = self._active_id
            if target_id == previous_id:
                return {
                    "changed": False,
                    "previous_volume_id": previous_id,
                    "target_volume_id": target_id,
                    "migrated_job_ids": [],
                    "migrations": [],
                }

            # 切换前强制探测目标可写性；失败则一切照旧
            writable, reason = target.probe_writable(force=True)
            if not writable:
                raise SwitchError(
                    409,
                    "target_volume_not_writable",
                    f"目标卷 {target_id} 只读或不可写，拒绝切换：{reason}",
                    current_volume_id=previous_id,
                    target_volume_id=target_id,
                )

            old = self._volumes[previous_id]
            migrated_ids: list[str] = []
            migrations: list[dict[str, Any]] = []
            # 先迁移在途写入作业（持 _ctl，create_stage 无法穿插）
            for job_id, stage in list(self._stages.items()):
                if stage.volume.id != previous_id:
                    continue
                if stage.phase != PHASE_WRITING:
                    continue  # 已写完的下载作业留在原卷读完
                job = jobs.get(job_id)
                if job is not None and job.status not in ("running",):
                    continue
                info = stage.relocate(target)
                info["from_volume"] = previous_id
                info["to_volume"] = target_id
                migrations.append(info)
                migrated_ids.append(job_id)
                if job is not None:
                    job.tmp_path = stage.path

            # 迁移全部成功后才翻转活跃指针：之后的新作业落到目标卷
            self._active_id = target_id
            return {
                "changed": True,
                "previous_volume_id": previous_id,
                "target_volume_id": target_id,
                "old_volume_id": previous_id,
                "current_volume_id": target_id,
                "migrated_job_ids": migrated_ids,
                "migrations": migrations,
                "extra_staging_bytes": sum(m["bytes_copied"] for m in migrations),
            }

    # ------------------------------------------------------------ 状态查询

    def _job_volume_and_phase(self, job: "Job") -> Optional[dict[str, Any]]:
        stage = getattr(job, "stage", None)
        if stage is None:
            return None
        brief = stage.brief()
        return brief

    def status_payload(self, jobs: Iterable["Job"]) -> dict[str, Any]:
        """构造 ``GET /spill/volumes`` 的完整状态体。

        ``jobs`` 应为调用方在 JOBS_LOCK 下快照出的 Job 引用列表，
        避免遍历时作业表被并发插入修改。
        """
        with self._ctl:
            active_id = self._active_id

        volumes: list[dict[str, Any]] = []
        for vid in self._order:
            volume = self._volumes[vid]
            usage = volume.disk_usage()
            staged_bytes, staged_files, staging_files = volume.scan_staging()
            writable, writable_reason = volume.status_writable(vid == active_id)

            job_refs: list[dict[str, Any]] = []
            vpath = volume.path.resolve()
            for job in jobs:
                brief = self._job_volume_and_phase(job)
                on_volume = False
                phase = None
                logical = 0
                tmp_path = None
                if brief is not None and brief["volume_id"] == vid:
                    on_volume = True
                    phase = brief["phase"]
                    logical = brief["logical_bytes"]
                    tmp_path = brief["path"]
                elif job.tmp_path is not None:
                    # 兜底：按 tmp_path 归属（例如 stage 已注销但 Job 仍在）
                    try:
                        Path(job.tmp_path).resolve().relative_to(vpath)
                        on_volume = True
                        phase = "serving" if job.status == "succeeded" else "writing"
                        tmp_path = str(job.tmp_path)
                    except (ValueError, OSError):
                        pass
                if not on_volume:
                    continue
                if phase in (PHASE_DONE, PHASE_DISCARDED):
                    continue
                job_refs.append(
                    {
                        "job_id": job.id,
                        "status": job.status,
                        "mode": job.mode,
                        "phase": phase,
                        "started_at": job.started_at,
                        "logical_bytes": logical,
                        "logical_bytes_mib": round(logical / 2 ** 20, 3),
                        "tmp_path": tmp_path,
                    }
                )

            is_active = vid == active_id
            volumes.append(
                {
                    "id": vid,
                    "name": vid,
                    "volume_id": vid,
                    "path": str(volume.path),
                    "mounted": volume.path.exists(),
                    "configured_read_only": volume.spec.read_only,
                    "writable": writable,
                    "writable_reason": writable_reason,
                    "read_only": (not writable) or volume.spec.read_only,
                    "active": is_active,
                    "current": is_active,
                    "is_active": is_active,
                    "state": "active" if is_active else "retired",
                    **usage,
                    "total": usage["total_bytes"],
                    "used": usage["used_bytes"],
                    "free": usage["free_bytes"],
                    "total_bytes_mib": round(usage["total_bytes"] / 2 ** 20, 3),
                    "used_bytes_mib": round(usage["used_bytes"] / 2 ** 20, 3),
                    "free_bytes_mib": round(usage["free_bytes"] / 2 ** 20, 3),
                    "staged_bytes": staged_bytes,
                    "bytes_staged": staged_bytes,
                    "staged_bytes_mib": round(staged_bytes / 2 ** 20, 3),
                    "staged_files": staged_files,
                    "staging_files": staging_files,
                    "in_use_jobs": len(job_refs),
                    "job_count": len(job_refs),
                    "jobs": job_refs,
                }
            )

        return {
            "ok": True,
            "current_volume_id": active_id,
            "active_volume_id": active_id,
            "current_volume": active_id,
            "active_volume": active_id,
            "current": active_id,
            "active": active_id,
            "volume": active_id,
            "volumes": volumes,
        }

    # ------------------------------------------------------------ 清理

    def cleanup(self, volume_id: Optional[str]) -> dict[str, Any]:
        """删除卷上无在用作业引用的 ``wav_*.wav.tmp`` 残留。

        仍被 writing/sealed/serving 阶段 stage 引用的文件（含正在发送的
        下载）一律跳过；因此值班员可在确认 ``in_use_jobs == 0`` 后安全清理
        退下卷，也可清理历史进程崩溃留下的孤儿临时文件。
        """
        if volume_id is not None:
            target = self._volumes.get(volume_id)
            if target is None:
                raise SwitchError(
                    404,
                    "unknown_volume",
                    f"未知暂存卷 {volume_id!r}；已配置：{', '.join(self._order)}",
                    available=self._order,
                )
            targets = [target]
        else:
            targets = list(self._volumes.values())

        live_paths: set[Path] = set()
        with self._ctl:
            stages = list(self._stages.values())
        for stage in stages:
            if stage.phase in (PHASE_WRITING, PHASE_SEALED, PHASE_SERVING):
                live_paths.add(stage.path.resolve())
                live_paths.update(p.resolve() for p in stage.legacy_paths)

        result: dict[str, Any] = {"ok": True, "volumes": []}
        freed_total = 0
        deleted_total = 0
        for volume in targets:
            staged_bytes, _, files = volume.scan_staging()
            deleted: list[dict[str, Any]] = []
            skipped: list[dict[str, Any]] = []
            freed = 0
            for f in files:
                p = volume.path / f["name"]
                try:
                    rp = p.resolve()
                except OSError:
                    rp = p
                if rp in live_paths:
                    skipped.append({"name": f["name"], "bytes": f["bytes"],
                                    "reason": "in_use"})
                    continue
                try:
                    size = p.stat().st_size
                    p.unlink()
                except OSError as exc:
                    skipped.append({"name": f["name"], "bytes": f["bytes"],
                                   "reason": f"delete_failed: {exc!r}"})
                    continue
                freed += size
                deleted.append({"name": f["name"], "bytes": size})
            freed_total += freed
            deleted_total += len(deleted)
            result["volumes"].append(
                {
                    "volume_id": volume.id,
                    "path": str(volume.path),
                    "deleted_files": len(deleted),
                    "deleted_bytes": freed,
                    "deleted_bytes_mib": round(freed / 2 ** 20, 3),
                    "deleted": deleted,
                    "skipped": skipped,
                    "staged_bytes_before": staged_bytes,
                }
            )
        result["deleted_files"] = deleted_total
        result["deleted_bytes"] = freed_total
        result["deleted_bytes_mib"] = round(freed_total / 2 ** 20, 3)
        return result
