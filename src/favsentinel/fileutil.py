"""落盘与图片格式判断的小工具：原子写、封面文件头。

原子写统一成「同目录临时文件 → flush（可选 fsync）→ replace → 失败清理临时文件」，
配置/凭据、扫描封面、账本、last_run.json、封面缓存都走这里，别各写一套。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

from . import platform_ops

IMAGE_SUFFIXES = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a")


def looks_like_image(data: bytes) -> bool:
    """JPEG / PNG / GIF / WebP（RIFF....WEBP）文件头。"""
    if data.startswith(IMAGE_SUFFIXES):
        return True
    return data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def atomic_write(
    path,
    data: str | bytes,
    *,
    mode: int | None = None,
    durable: bool = False,
    encoding: str = "utf-8",
) -> None:
    """整文件原子替换。durable=True 时 fsync 后才 replace（配置/账本怕断电留半截）。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = data.encode(encoding) if isinstance(data, str) else data
    fd, tmp = tempfile.mkstemp(dir=str(target.parent), prefix=".tmp-")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(payload)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        if mode is not None:
            try:
                os.chmod(tmp, mode)
            except OSError:
                pass
        platform_ops.replace_with_retry(tmp, target)
    except BaseException:  # 写失败（含 Ctrl-C）都要清掉临时文件再抛
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def atomic_write_text(path, text: str, **kwargs) -> None:
    atomic_write(path, text, **kwargs)


def atomic_write_bytes(path, data: bytes, **kwargs) -> None:
    atomic_write(path, data, **kwargs)
