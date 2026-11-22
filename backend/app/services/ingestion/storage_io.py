"""按文件读写对象存储。只支持 bytes 的存储实现（测试替身）退回到整块读写。"""
from __future__ import annotations

from pathlib import Path


def put_file(storage, bucket: str, key: str, path) -> str:
    if hasattr(storage, "put_file"):
        return storage.put_file(bucket, key, str(path))
    return storage.put_bytes(bucket, key, Path(path).read_bytes())


def download_file(storage, uri: str, path) -> None:
    if hasattr(storage, "download_file"):
        storage.download_file(uri, str(path))
        return
    Path(path).write_bytes(storage.get_object(uri))
