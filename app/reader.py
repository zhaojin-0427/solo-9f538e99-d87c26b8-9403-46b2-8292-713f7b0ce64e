"""带字节计数的只读镜像访问层。

所有对分区镜像的读取都经过 :class:`CountingReader`，
计数器可在下载阶段随时查询实读字节数。
"""
from __future__ import annotations

import threading
from pathlib import Path
from typing import BinaryIO


class CountingReader:
    """对单个只读文件描述符做 pread，统计实读字节数，线程安全。"""

    def __init__(self, path: Path):
        # rb 打开，从不写入；镜像所在卷按只读使用
        self._fh: BinaryIO = open(path, "rb", buffering=0)
        self._lock = threading.Lock()
        self.bytes_read = 0

    def pread(self, offset: int, size: int) -> bytes:
        with self._lock:
            self._fh.seek(offset)
            data = self._fh.read(size)
            self.bytes_read += len(data)
            return data

    def size(self) -> int:
        cur = self._fh.seek(0, 2)
        return cur

    def close(self) -> None:
        with self._lock:
            if not self._fh.closed:
                self._fh.close()

    def __enter__(self) -> "CountingReader":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()
