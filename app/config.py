"""运行配置，全部来自环境变量，带安全默认值。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

# 只允许从该只读目录下选择分区镜像
IMAGE_ROOT = Path(os.environ.get("IMAGE_ROOT", "/data")).resolve()

# 低读量档的落盘临时区（旧的单卷配置，保留兼容；未配置 SPILL_VOLUMES 时
# 它就是唯一的暂存卷）
SPILL_DIR = Path(os.environ.get("SPILL_DIR", "/spill")).resolve()

# 交织/哈希分块大小：1 MiB，保证常驻内存远低于 96 MiB
CHUNK_BYTES = int(os.environ.get("CHUNK_BYTES", 1 << 20))

# FAT 项按页读取，避免为少量簇链读整张 FAT
FAT_PAGE_BYTES = int(os.environ.get("FAT_PAGE_BYTES", 1 << 15))


@dataclass(frozen=True)
class SpillVolumeSpec:
    """一个已挂载暂存卷的静态配置。"""

    id: str
    path: Path
    read_only: bool = False


def sanitize_volume_id(raw: str) -> str:
    """把外部传入的卷标识规整为 [a-z0-9_-] 形式。"""
    vid = "".join(c if (c.isalnum() or c in "-_") else "-" for c in raw.strip().lower())
    vid = vid.strip("-_")
    return vid or "volume"


def _resolve_path(raw: str) -> Path:
    p = Path(raw).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    # strict=False：卷挂载点可能尚未由本进程创建，后续 Volume.ensure_dir 会建
    return p.resolve()


def parse_spill_volumes() -> list[SpillVolumeSpec]:
    """解析两个（或多个）已挂载暂存卷。

    支持的环境变量（按优先级）：

    * ``SPILL_VOLUMES`` / ``STAGING_VOLUMES``：逗号分隔清单，每项形如
      ``old:/spill-old``、``new=/spill-new`` 或裸路径 ``/spill-new``；
      路径后可加 ``:ro`` 声明只读（如 ``ro:/mnt/ro:ro``）。
    * ``SPILL_VOLUME_A`` + ``SPILL_VOLUME_B``（或 ``SPILL_DIR_A/B``）：
      两个路径分别作为 id 为 ``a``/``b`` 的卷。
    * 旧的单卷 ``SPILL_DIR``，可再用 ``SPILL_DIR_2`` / ``SPILL_DIR_B`` /
      ``SPILL_DIR_ALT`` / ``SPILL_VOLUME_2`` / ``SPILL_VOLUME_B`` 指定第二卷。

    未做任何配置时回退到 ``SPILL_DIR``（默认 ``/spill``）单卷，保证老用法
    与 tests/selftest.py 行为不变。
    """
    specs: list[SpillVolumeSpec] = []
    seen: set[str] = set()

    def add(vid: str, path: str, read_only: bool = False) -> None:
        vid = sanitize_volume_id(vid)
        base = vid
        suffix = 2
        while vid in seen:
            vid = f"{base}-{suffix}"
            suffix += 1
        seen.add(vid)
        specs.append(SpillVolumeSpec(id=vid, path=_resolve_path(path), read_only=read_only))

    raw = (
        os.environ.get("SPILL_VOLUMES")
        or os.environ.get("STAGING_VOLUMES")
        or os.environ.get("SPILL_DIRS")
        or os.environ.get("SPILL_PATHS")
        or os.environ.get("STAGING_DIRS")
    )
    if raw and raw.strip():
        for item in raw.split(","):
            item = item.strip()
            if not item:
                continue
            read_only = False
            if item.lower().endswith(":ro"):
                read_only = True
                item = item[:-3].strip()
            if ":" in item:
                vid, path = item.split(":", 1)
            elif "=" in item:
                vid, path = item.split("=", 1)
            else:
                path, vid = item, Path(item).name
            add(vid or Path(path).name, path.strip(), read_only)
        return specs

    vol_a = os.environ.get("SPILL_VOLUME_A") or os.environ.get("SPILL_DIR_A")
    vol_b = os.environ.get("SPILL_VOLUME_B") or os.environ.get("SPILL_DIR_B")
    if vol_a and vol_b:
        add("a", vol_a)
        add("b", vol_b)
        return specs

    add("spill", str(SPILL_DIR))
    for env_name in (
        "SPILL_DIR_2",
        "SPILL_DIR2",
        "SPILL_DIR_B",
        "SPILL_DIR_ALT",
        "SPILL_DIR_SECOND",
        "SPILL_VOLUME_2",
        "SPILL_VOLUME_B",
        "SPILL_ALT_DIR",
    ):
        second = os.environ.get(env_name)
        if second and second.strip():
            add("new", second.strip())
            break
    return specs


SPILL_VOLUME_SPECS: list[SpillVolumeSpec] = parse_spill_volumes()

# 启动时的当前活跃卷；默认清单中的第一个（compose 里即“旧卷”）
ACTIVE_SPILL_VOLUME = (
    os.environ.get("SPILL_ACTIVE_VOLUME")
    or os.environ.get("SPILL_CURRENT_VOLUME")
    or os.environ.get("ACTIVE_SPILL_VOLUME")
    or SPILL_VOLUME_SPECS[0].id
)
