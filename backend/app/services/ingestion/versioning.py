"""来源版本的内容摘要：对完整字节流计算 SHA256（设计 §4.1）"""
from __future__ import annotations

import hashlib
from typing import BinaryIO

_CHUNK = 1024 * 1024


def hash_content(stream: BinaryIO) -> tuple[str, int]:
    """返回 (64 位 hex 摘要, 实际读取的字节数)"""
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(_CHUNK):
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size
