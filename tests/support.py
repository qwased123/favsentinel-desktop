"""测试共享的临时目录：进程退出时统一删掉。

原来各处直接 `tempfile.mkdtemp()` 从不清理，每跑一轮测试就在 /tmp 留下二十来个目录
（2026-10-26 审计时累计 1215 个）。这里只在退出时统一 rmtree，测试中途需要看现场时
仍可正常读取。
"""

from __future__ import annotations

import atexit
import functools
import shutil
import stat
import sys
import tempfile
from pathlib import Path

_created: list[Path] = []


def temp_dir(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix)).resolve()
    _created.append(path)
    return path


def make_py_stub(directory: Path, name: str, python_body: str) -> Path:
    """生成跨平台可执行的 Python 测试桩（Linux 用 shebang，Windows 用 .cmd 包装）。"""
    directory.mkdir(parents=True, exist_ok=True)
    body = python_body.lstrip("\n")
    if body.startswith("#!"):
        body = body.split("\n", 1)[1] if "\n" in body else ""
    if sys.platform == "win32":
        script = directory / f"{name}.py"
        script.write_text(body, encoding="utf-8")
        wrapper = directory / f"{name}.cmd"
        wrapper.write_text(
            f'@echo off\r\nset PYTHONUTF8=1\r\nset PYTHONIOENCODING=utf-8\r\n"{sys.executable}" -X utf8 "{script}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper
    target = directory / name
    target.write_text(f"#!{sys.executable}\n{body}", encoding="utf-8")
    target.chmod(target.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return target


@functools.lru_cache(maxsize=1)
def can_create_symlinks() -> bool:
    """探测当前进程是否有创建符号链接权限（Windows 默认普通用户无此权限）。"""
    if sys.platform != "win32":
        return True
    d = Path(tempfile.mkdtemp(prefix="favsentinel-symlink-probe-"))
    try:
        target = d / "target.txt"
        target.write_text("ok", encoding="utf-8")
        (d / "link.txt").symlink_to(target)
        return True
    except OSError:
        return False
    finally:
        shutil.rmtree(d, ignore_errors=True)


@atexit.register
def _cleanup() -> None:
    for path in _created:
        shutil.rmtree(path, ignore_errors=True)
