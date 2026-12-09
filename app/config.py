"""运行配置，全部来自环境变量，带安全默认值。"""
from __future__ import annotations

import os
from pathlib import Path

# 只允许从该只读目录下选择分区镜像
IMAGE_ROOT = Path(os.environ.get("IMAGE_ROOT", "/data")).resolve()

# 低读量档的唯一落盘临时区（compose 中挂 tmpfs）
SPILL_DIR = Path(os.environ.get("SPILL_DIR", "/spill")).resolve()

# 交织/哈希分块大小：1 MiB，保证常驻内存远低于 96 MiB
CHUNK_BYTES = int(os.environ.get("CHUNK_BYTES", 1 << 20))

# FAT 项按页读取，避免为少量簇链读整张 FAT
FAT_PAGE_BYTES = int(os.environ.get("FAT_PAGE_BYTES", 1 << 15))
