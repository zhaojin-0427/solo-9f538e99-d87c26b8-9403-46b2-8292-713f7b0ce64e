"""最小只读 FAT16 解析器。

只实现本任务需要的能力：
* 校验引导扇区（镜像头）是否为合法 FAT16；
* 枚举根目录中的 8.3 文件项（忽略卷标、LFN、已删除项）；
* 沿指定的一张 FAT（0 或 1）走簇链，并按文件长度校验链是否完整；
* 把簇号换算为镜像内字节偏移，供上层按簇读取。

不做任何写操作，也不依赖第三方库。
"""
from __future__ import annotations

from dataclasses import dataclass

from .reader import CountingReader

FAT16_MIN_CLUSTERS = 4085          # 簇数 < 4085 属 FAT12，拒收
FAT16_MAX_CLUSTERS = 65524         # 簇数 >= 65525 属 FAT32，拒收
FAT_ENTRY_MASK = 0xFFFF
FAT_EOC_MIN = 0xFFF8               # >= 0xFFF8：链结束
FAT_BAD_CLUSTER = 0xFFF7
FAT16_SECTOR_SIZE = 512


class FatError(ValueError):
    """镜像头无效或 FAT/目录结构不合法。"""


class ChainError(FatError):
    """簇链不完整或与文件长度不吻合。"""


@dataclass(frozen=True)
class RootEntry:
    """根目录中的一个 8.3 文件项。"""

    name83: str          # 形如 LEFT_.WAV
    start_cluster: int
    file_size: int


@dataclass(frozen=True)
class Fat16Image:
    reader: CountingReader
    bytes_per_sector: int
    sectors_per_cluster: int
    reserved_sectors: int
    num_fats: int
    root_entries: int
    total_sectors: int
    media: int
    fat_size_sectors: int

    # 派生几何（单位均为字节/扇区）
    fat0_offset: int
    fat_size_bytes: int
    root_dir_sectors: int
    root_dir_offset: int
    data_offset: int
    cluster_size: int
    total_clusters: int

    def cluster_offset(self, cluster: int) -> int:
        return self.data_offset + (cluster - 2) * self.cluster_size


def _u16(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 2], "little")


def _u32(buf: bytes, off: int) -> int:
    return int.from_bytes(buf[off:off + 4], "little")


def open_fat16(reader: CountingReader) -> Fat16Image:
    """读取并校验引导扇区，返回 FAT16 几何描述；无效则抛 :class:`FatError`。"""
    if reader.size() < FAT16_SECTOR_SIZE:
        raise FatError("镜像小于一个扇区，无有效引导扇区")

    bs = reader.pread(0, FAT16_SECTOR_SIZE)
    if bs[510:512] != b"\x55\xaa":
        raise FatError("引导扇区签名 55 AA 缺失，镜像头无效")

    bytes_per_sector = _u16(bs, 11)
    if bytes_per_sector not in (512, 1024, 2048, 4096):
        raise FatError(f"每扇区字节数 {bytes_per_sector} 非法")

    sectors_per_cluster = bs[13]
    if sectors_per_cluster == 0 or sectors_per_cluster & (sectors_per_cluster - 1):
        raise FatError(f"每簇扇区数 {sectors_per_cluster} 非法（须为 2 的幂）")

    reserved_sectors = _u16(bs, 14)
    if reserved_sectors == 0:
        raise FatError("保留扇区数为 0，镜像头无效")

    num_fats = bs[16]
    if num_fats != 2:
        raise FatError(f"FAT 表份数为 {num_fats}，本任务要求恰好 2 张分配表")

    root_entries = _u16(bs, 17)
    if root_entries == 0 or root_entries % 16:
        raise FatError(f"根目录项数 {root_entries} 非法（须为 16 的倍数）")

    media = bs[21]
    if media & 0xF0 != 0xF0:
        raise FatError(f"介质描述符 0x{media:02X} 非法")

    total_sectors_16 = _u16(bs, 19)
    total_sectors_32 = _u32(bs, 32)
    # FAT 规范：16 位字段为 0 时使用 32 位总扇区（大于 32 MiB 的 FAT16 卷）
    if total_sectors_16 == 0:
        if total_sectors_32 == 0:
            raise FatError("16/32 位总扇区数均为 0，镜像头无效")
        total_sectors = total_sectors_32
    elif total_sectors_32 in (0, total_sectors_16):
        total_sectors = total_sectors_16
    else:
        raise FatError("16/32 位总扇区数互相矛盾，镜像头无效")

    fat_size_sectors = _u16(bs, 22)
    if fat_size_sectors == 0:
        raise FatError("每张 FAT 占用扇区数为 0（FAT32 形态），镜像头无效")

    # FAT16 的 EBPB 类型串（54..61）。信息性字段，但本任务镜像均规范填写，
    # 空白或其它类型串一律视为非本服务支持的 FAT16 卷。
    fs_type = bs[54:62].rstrip(b" ")
    if fs_type != b"FAT16":
        raise FatError(f"文件系统类型串 {fs_type!r} 不是 FAT16，镜像头无效")

    image_size = reader.size()
    if image_size < total_sectors * bytes_per_sector:
        raise FatError("镜像实际长度小于 BPB 声明的总扇区数，镜像头无效")

    root_dir_sectors = (root_entries * 32 + bytes_per_sector - 1) // bytes_per_sector
    fat0_offset = reserved_sectors * bytes_per_sector
    fat_size_bytes = fat_size_sectors * bytes_per_sector
    root_dir_offset = fat0_offset + num_fats * fat_size_bytes
    data_offset = root_dir_offset + root_dir_sectors * bytes_per_sector

    if data_offset >= image_size:
        raise FatError("保留区/FAT/根目录已超出镜像范围，镜像头无效")

    data_bytes = total_sectors * bytes_per_sector - data_offset
    cluster_size = sectors_per_cluster * bytes_per_sector
    if data_bytes < cluster_size:
        raise FatError("数据区不足一个簇，无法构成 FAT16 卷")
    total_clusters = data_bytes // cluster_size
    if not (FAT16_MIN_CLUSTERS <= total_clusters <= FAT16_MAX_CLUSTERS):
        raise FatError(
            f"簇数 {total_clusters} 不在 FAT16 区间 "
            f"[{FAT16_MIN_CLUSTERS}, {FAT16_MAX_CLUSTERS}]"
        )

    # 两张 FAT 的首项应与介质描述符一致（低 8 位）
    fat0_head = reader.pread(fat0_offset, 2)
    fat1_head = reader.pread(fat0_offset + fat_size_bytes, 2)
    if fat0_head[0] != media or fat1_head[0] != media:
        raise FatError("FAT 首项低字节与介质描述符不符，镜像头无效")
    if _u16(fat0_head, 0) != _u16(fat1_head, 0):
        raise FatError("两张 FAT 的保留首项不一致，镜像头无效")

    return Fat16Image(
        reader=reader,
        bytes_per_sector=bytes_per_sector,
        sectors_per_cluster=sectors_per_cluster,
        reserved_sectors=reserved_sectors,
        num_fats=num_fats,
        root_entries=root_entries,
        total_sectors=total_sectors,
        media=media,
        fat_size_sectors=fat_size_sectors,
        fat0_offset=fat0_offset,
        fat_size_bytes=fat_size_bytes,
        root_dir_sectors=root_dir_sectors,
        root_dir_offset=root_dir_offset,
        data_offset=data_offset,
        cluster_size=cluster_size,
        total_clusters=total_clusters,
    )


def normalize_8_3(name: str) -> str:
    """把用户输入规范化为目录项里的 11 字节大写 8.3 形式，再转回展示串。"""
    if not name or name != name.strip():
        raise FatError("文件名不能为空或带首尾空白")
    upper = name.upper()
    if "." in upper:
        base, ext = upper.split(".", 1)
    else:
        base, ext = upper, ""
    if not base or len(base) > 8 or len(ext) > 3:
        raise FatError(f"{name!r} 不是合法的 8.3 文件名")
    allowed = set("ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789!#$%&'()-@^_`{}~")
    if any(ch not in allowed for ch in base + ext):
        raise FatError(f"{name!r} 含 8.3 不允许的字符")
    raw = (base.ljust(8) + ext.ljust(3)).encode("ascii")
    return _raw_to_name83(raw)


def _raw_to_name83(raw: bytes) -> str:
    base = raw[:8].rstrip(b" ").decode("ascii")
    ext = raw[8:11].rstrip(b" ").decode("ascii")
    return f"{base}.{ext}" if ext else base


def list_root(img: Fat16Image) -> list[RootEntry]:
    """枚举根目录中的普通 8.3 文件项。"""
    entries: list[RootEntry] = []
    dir_bytes = img.root_dir_sectors * img.bytes_per_sector
    raw = img.reader.pread(img.root_dir_offset, dir_bytes)
    for i in range(0, len(raw), 32):
        rec = raw[i:i + 32]
        first = rec[0]
        if first == 0x00:
            break                       # 后续全空，目录结束
        if first == 0xE5:
            continue                    # 已删除项
        attr = rec[11]
        if attr & 0x0F == 0x0F:
            continue                    # LFN 项，本服务只认 8.3
        if attr & 0x08:
            continue                    # 卷标
        if attr & 0x10:
            continue                    # 子目录（根目录里只取文件）
        start_cluster = _u16(rec, 26)
        file_size = _u32(rec, 28)
        if file_size == 0:
            continue
        entries.append(
            RootEntry(
                name83=_raw_to_name83(rec[0:11]),
                start_cluster=start_cluster,
                file_size=file_size,
            )
        )
    return entries


def find_root_entry(img: Fat16Image, name83: str) -> RootEntry:
    wanted = normalize_8_3(name83)
    matches = [e for e in list_root(img) if e.name83 == wanted]
    if not matches:
        raise FatError(f"根目录中找不到 8.3 文件 {wanted}")
    if len(matches) > 1:
        raise FatError(f"根目录中 {wanted} 出现多次，存在歧义，拒收")
    return matches[0]


class _FatPageCache:
    """对一张 FAT 按页惰性读取；一次链遍历内复用，避免重复实读。"""

    def __init__(self, img: Fat16Image, fat_index: int, page_bytes: int):
        self._img = img
        self._base = img.fat0_offset + fat_index * img.fat_size_bytes
        self._page_bytes = page_bytes
        self._pages: dict[int, bytes] = {}

    def entry(self, cluster: int) -> int:
        ent_off = cluster * 2
        page_idx = ent_off // self._page_bytes
        page = self._pages.get(page_idx)
        if page is None:
            page_start = self._base + page_idx * self._page_bytes
            page = self._img.reader.pread(page_start, self._page_bytes)
            self._pages[page_idx] = page
        within = ent_off - page_idx * self._page_bytes
        return int.from_bytes(page[within:within + 2], "little") & FAT_ENTRY_MASK


def expected_cluster_count(entry: RootEntry, cluster_size: int) -> int:
    return (entry.file_size + cluster_size - 1) // cluster_size


def walk_fat_chain(
    img: Fat16Image,
    fat_index: int,
    entry: RootEntry,
    page_bytes: int,
) -> list[int]:
    """沿第 fat_index 张 FAT 走完整簇链。

    合格条件：起点在数据簇范围；链中无空闲/坏簇/越界项/自环/重复；
    簇数恰好等于按文件大小算出的占用簇数（最后一簇允许部分填充）。
    """
    if fat_index not in (0, 1):
        raise ChainError("FAT 索引只能是 0 或 1")
    expected = expected_cluster_count(entry, img.cluster_size)
    if not (2 <= entry.start_cluster < 2 + img.total_clusters):
        raise ChainError(
            f"{entry.name83} 起始簇 {entry.start_cluster} 越界"
        )

    fat = _FatPageCache(img, fat_index, page_bytes)
    chain: list[int] = []
    seen: set[int] = set()
    cluster = entry.start_cluster

    while True:
        if not (2 <= cluster < 2 + img.total_clusters):
            raise ChainError(
                f"{entry.name83} 在 FAT{fat_index + 1} 中走到越界簇 {cluster}，链损坏"
            )
        if cluster in seen:
            raise ChainError(
                f"{entry.name83} 在 FAT{fat_index + 1} 中出现簇环（{cluster}），链损坏"
            )
        seen.add(cluster)
        chain.append(cluster)
        if len(chain) > expected:
            raise ChainError(
                f"{entry.name83} 在 FAT{fat_index + 1} 的簇链长于文件长度，拒收"
            )

        nxt = fat.entry(cluster)
        if nxt == 0:
            raise ChainError(
                f"{entry.name83} 在 FAT{fat_index + 1} 中遇到空闲项，链断裂"
            )
        if nxt == FAT_BAD_CLUSTER:
            raise ChainError(
                f"{entry.name83} 在 FAT{fat_index + 1} 中遇到坏簇标记，链损坏"
            )
        if nxt >= FAT_EOC_MIN:
            break
        cluster = nxt

    if len(chain) != expected:
        raise ChainError(
            f"{entry.name83} 在 FAT{fat_index + 1} 的链簇数 {len(chain)} "
            f"与文件长度所需 {expected} 不吻合"
        )
    return chain
