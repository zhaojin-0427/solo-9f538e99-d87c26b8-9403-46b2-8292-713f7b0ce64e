"""16 位小端 PCM 的哈希、立体声交织与 WAV 封装，全部流式处理。

常驻缓冲被限制在 MiB 级：每个工作块每路 512 KiB、立体声块 1 MiB，
保证服务峰值 RSS 远低于 96 MiB 预算。
"""
from __future__ import annotations

import hashlib
from array import array
from typing import Sequence

from .fat16 import Fat16Image

# 交织工作块：每次每路处理多少个采样
SAMPLES_PER_BLOCK = 1 << 18  # 262144 采样 -> 每路 512 KiB，两路共 1 MiB


def build_wav_header(sample_rate: int, pcm_bytes_per_channel: int) -> bytes:
    data_len = 2 * pcm_bytes_per_channel
    return (
        b"RIFF"
        + (36 + data_len).to_bytes(4, "little")
        + b"WAVEfmt "
        + (16).to_bytes(4, "little")      # PCM fmt 块长度
        + (1).to_bytes(2, "little")       # PCM 格式标记
        + (2).to_bytes(2, "little")       # 双声道
        + sample_rate.to_bytes(4, "little")
        + (sample_rate * 4).to_bytes(4, "little")  # 字节率 = 率*声道*位深/8
        + (4).to_bytes(2, "little")       # 块对齐
        + (16).to_bytes(2, "little")      # 位深
        + b"data"
        + data_len.to_bytes(4, "little")
    )


def _read_cluster_bytes(img: Fat16Image, cluster: int) -> bytes:
    return img.reader.pread(img.cluster_offset(cluster), img.cluster_size)


def hash_channel(
    img: Fat16Image,
    chain: Sequence[int],
    file_size: int,
) -> str:
    """按簇链顺序流式计算一路 PCM 的 SHA-256（按文件大小截尾）。"""
    h = hashlib.sha256()
    remaining = file_size
    for cluster in chain:
        block = _read_cluster_bytes(img, cluster)
        if remaining < len(block):
            block = block[:remaining]
        h.update(block)
        remaining -= len(block)
    return h.hexdigest()


def _iter_sample_arrays(
    img: Fat16Image,
    chain: Sequence[int],
    file_size: int,
):
    """按链顺序产出 array('h') 采样块，自动处理最后一簇截尾与块边界。"""
    carry = array("h")
    remaining = file_size
    for cluster in chain:
        raw = _read_cluster_bytes(img, cluster)
        if remaining < len(raw):
            raw = raw[:remaining]
        remaining -= len(raw)
        carry.frombytes(raw)
        while len(carry) >= SAMPLES_PER_BLOCK:
            block = array("h", carry[:SAMPLES_PER_BLOCK])
            del carry[:SAMPLES_PER_BLOCK]
            yield block
    if carry:
        yield carry


def iter_stereo_blocks(
    img_l: Fat16Image,
    chain_l: Sequence[int],
    img_r: Fat16Image,
    chain_r: Sequence[int],
    size: int,
):
    """生成器：按块产出立体声交织字节块（零落盘档直接 yield 给 HTTP）。"""
    if size % 2:
        raise ValueError("PCM 长度为奇数，不符合 16 位格式")
    gen_l = _iter_sample_arrays(img_l, chain_l, size)
    gen_r = _iter_sample_arrays(img_r, chain_r, size)
    produced = 0
    for block_l, block_r in zip(gen_l, gen_r):
        if len(block_l) != len(block_r):
            raise ValueError("两路采样块长度不一致")
        stereo = array("h", bytes(4 * len(block_l)))
        stereo[0::2] = block_l
        stereo[1::2] = block_r
        out = stereo.tobytes()
        produced += len(out)
        yield out
    if next(gen_l, None) is not None or next(gen_r, None) is not None:
        raise ValueError("两路采样数不一致")
    if produced != 2 * size:
        raise ValueError(f"交织输出 {produced} 字节，预期 {2 * size}")
