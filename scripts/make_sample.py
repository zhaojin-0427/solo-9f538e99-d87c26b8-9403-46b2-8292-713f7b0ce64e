#!/usr/bin/env python3
"""FAT16 双路录音样盘造样脚本（纯标准库）。

生成一张可读的 FAT16 分区镜像，内含两个各 48 MiB 的 16 位小端 PCM 文件：
  * LEFTCHNL.WAV：完整簇链只写在第 1 张分配表（FAT1），FAT2 对应项清零；
  * RGHTCHNL.WAV：完整簇链只写在第 2 张分配表（FAT2），FAT1 对应项清零。

两张表的保留首项都规范填写，其余无关簇均为空闲，模拟录音机断电后
“两张 FAT 各坏一路”的现场。另输出 sidecar JSON，含两路 SHA-256 与采样率。

用法：
  python3 -I scripts/make_sample.py --out data/recorder.img [--sample-rate 48000]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import struct
from pathlib import Path

BYTES_PER_SECTOR = 512
SECTORS_PER_CLUSTER = 8
CLUSTER_SIZE = BYTES_PER_SECTOR * SECTORS_PER_CLUSTER   # 4096
RESERVED_SECTORS = 1
NUM_FATS = 2
ROOT_ENTRIES = 512
ROOT_DIR_SECTORS = (ROOT_ENTRIES * 32 + BYTES_PER_SECTOR - 1) // BYTES_PER_SECTOR  # 32
MEDIA = 0xF8
FILE_SIZE = 48 * 2 ** 20                                # 每路 48 MiB
LEFT_NAME = "LEFTCHNL.WAV"
RIGHT_NAME = "RGHTCHNL.WAV"


def _name_field(name83: str) -> bytes:
    base, ext = name83.split(".")
    return base.ljust(8).encode("ascii") + ext.ljust(3).encode("ascii")


def _dir_entry(name83: str, start_cluster: int, size: int) -> bytes:
    return (
        _name_field(name83)
        + bytes([0x20])                       # 属性：普通归档文件
        + b"\x00" * 10                        # 保留/大小写/时间等（本服务不解析）
        + b"\x00\x00" + b"\x00\x00"           # 日期/时间
        + struct.pack("<H", start_cluster)    # 起始簇
        + struct.pack("<I", size)
    )


def _fat_sectors_needed(total_sectors: int) -> int:
    # 数据区可用扇区 -> 簇数 -> FAT 项数 -> 每表扇区（含 2 个保留项）
    data_sectors = (
        total_sectors - RESERVED_SECTORS - ROOT_DIR_SECTORS
    )
    clusters = data_sectors // SECTORS_PER_CLUSTER
    fat_bytes = (clusters + 2) * 2
    return math.ceil(fat_bytes / BYTES_PER_SECTOR)


def _build_boot_sector(total_sectors: int, fat_sectors: int) -> bytearray:
    bs = bytearray(BYTES_PER_SECTOR)
    bs[0:3] = b"\xEB\x3C\x90"                       # x86 跳转 + NOP
    bs[3:11] = b"MSDOS5.0"                          # OEM 名
    struct.pack_into("<H", bs, 11, BYTES_PER_SECTOR)
    bs[13] = SECTORS_PER_CLUSTER
    struct.pack_into("<H", bs, 14, RESERVED_SECTORS)
    bs[16] = NUM_FATS
    struct.pack_into("<H", bs, 17, ROOT_ENTRIES)
    # 卷超 32 MiB：16 位总扇区置 0，改用偏移 32 的 32 位字段
    struct.pack_into("<H", bs, 19, 0 if total_sectors > 0xFFFF else total_sectors)
    bs[21] = MEDIA
    struct.pack_into("<H", bs, 22, fat_sectors)     # 每 FAT 扇区
    struct.pack_into("<H", bs, 24, 63)              # 每磁道扇区
    struct.pack_into("<H", bs, 26, 255)             # 磁头数
    struct.pack_into("<I", bs, 28, 0)               # 隐藏扇区
    struct.pack_into(
        "<I", bs, 32, total_sectors if total_sectors > 0xFFFF else 0
    )
    bs[36] = 0x80                                   # 物理驱动器号
    bs[38] = 0                                      # 保留
    bs[39] = 0x29                                   # 扩展引导签名
    struct.pack_into("<I", bs, 40, 0x12345678)      # 卷序列号
    bs[44:52] = b"RECORDER"                        # 卷标（8 字节）
    bs[54:62] = b"FAT16   "                        # 类型串
    bs[510], bs[511] = 0x55, 0xAA
    return bs


def _gen_pcm(seed: int, sample_rate: int, h: hashlib._Hash) -> bytes:
    """生成 48 MiB 正弦波 16 位小端 PCM，分块产出并实时哈希。"""
    from array import array

    total_samples = FILE_SIZE // 2
    freq = 1000 if seed == 0 else 2000
    period = sample_rate
    table = array("h")
    for n in range(period):
        # 幅度 0.6，避免削顶；两路频率不同
        val = int(0.6 * 32767 * math.sin(2 * math.pi * freq * n / sample_rate))
        table.append(val)
    table_bytes = table.tobytes()

    produced = 0
    block = bytearray()
    while produced < total_samples:
        n = min(period, total_samples - produced)
        chunk = table_bytes[: 2 * n]
        block.extend(chunk)
        produced += n
        if len(block) >= 1 << 20:
            h.update(bytes(block[: 1 << 20]))
            yield bytes(block[: 1 << 20])
            del block[: 1 << 20]
    if block:
        h.update(bytes(block))
        yield bytes(block)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path, help="镜像输出路径")
    ap.add_argument("--sample-rate", type=int, default=48000)
    args = ap.parse_args()
    args.out.parent.mkdir(parents=True, exist_ok=True)

    # ---- 几何：先按“无 FAT 占用”估算，再迭代到稳定 ------------------------
    total = 200 * 1024 * 2  # 初值，后面修正
    for _ in range(8):
        fat_sectors = _fat_sectors_needed(total)
        non_data = RESERVED_SECTORS + NUM_FATS * fat_sectors + ROOT_DIR_SECTORS
        needed_clusters = math.ceil(2 * FILE_SIZE / CLUSTER_SIZE)
        total = non_data + needed_clusters * SECTORS_PER_CLUSTER
    fat_sectors = _fat_sectors_needed(total)
    fat_bytes = fat_sectors * BYTES_PER_SECTOR
    root_offset = (RESERVED_SECTORS + NUM_FATS * fat_sectors) * BYTES_PER_SECTOR
    data_offset = root_offset + ROOT_DIR_SECTORS * BYTES_PER_SECTOR

    clusters_per_file = FILE_SIZE // CLUSTER_SIZE
    assert FILE_SIZE % CLUSTER_SIZE == 0
    left_start, right_start = 2, 2 + clusters_per_file
    left_chain = list(range(left_start, left_start + clusters_per_file))
    right_chain = list(range(right_start, right_start + clusters_per_file))

    fat1 = bytearray(fat_bytes)
    fat2 = bytearray(fat_bytes)
    # 保留项：FAT[0] = 0xFF00 | 介质描述符，FAT[1] = 0xFFFF（两表一致）
    struct.pack_into("<H", fat1, 0, 0xFF00 | MEDIA)
    struct.pack_into("<H", fat1, 2, 0xFFFF)
    struct.pack_into("<H", fat2, 0, 0xFF00 | MEDIA)
    struct.pack_into("<H", fat2, 2, 0xFFFF)

    def _fill_chain(buf: bytearray, chain: list[int]) -> None:
        for i, cluster in enumerate(chain):
            nxt = 0xFFFF if i == len(chain) - 1 else chain[i + 1]
            struct.pack_into("<H", buf, cluster * 2, nxt)

    _fill_chain(fat1, left_chain)    # 左路只在 FAT1 成链
    _fill_chain(fat2, right_chain)   # 右路只在 FAT2 成链
    # 另一张表对应项保持 0（空闲），即“坏一路”

    root = bytearray(ROOT_ENTRIES * 32)
    root[0:32] = _dir_entry(LEFT_NAME, left_start, FILE_SIZE)
    root[32:64] = _dir_entry(RIGHT_NAME, right_start, FILE_SIZE)
    root[64] = 0x00  # 目录结束

    h_l = hashlib.sha256()
    h_r = hashlib.sha256()

    with open(args.out, "wb", buffering=0) as fh:
        fh.write(_build_boot_sector(total, fat_sectors))
        fh.write(bytes(fat1))
        fh.write(bytes(fat2))
        fh.write(bytes(root))
        assert fh.tell() == data_offset

        for chunk in _gen_pcm(0, args.sample_rate, h_l):
            fh.write(chunk)
        for chunk in _gen_pcm(1, args.sample_rate, h_r):
            fh.write(chunk)
        # 补齐到声明的总扇区
        fh.truncate(total * BYTES_PER_SECTOR)

    sidecar = {
        "image": str(args.out),
        "image_bytes": total * BYTES_PER_SECTOR,
        "sample_rate": args.sample_rate,
        "pcm_bytes_per_channel": FILE_SIZE,
        "left": {"name83": LEFT_NAME, "sha256": h_l.hexdigest(), "chain_in": "FAT1"},
        "right": {"name83": RIGHT_NAME, "sha256": h_r.hexdigest(), "chain_in": "FAT2"},
        "geometry": {
            "bytes_per_sector": BYTES_PER_SECTOR,
            "sectors_per_cluster": SECTORS_PER_CLUSTER,
            "cluster_size": CLUSTER_SIZE,
            "fat_size_sectors": fat_sectors,
            "total_sectors": total,
            "clusters_per_file": clusters_per_file,
        },
    }
    meta_path = args.out.with_suffix(".json")
    meta_path.write_text(json.dumps(sidecar, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(sidecar, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
