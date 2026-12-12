"""测试共享的临时目录：进程退出时统一删掉。

原来各处直接 `tempfile.mkdtemp()` 从不清理，每跑一轮测试就在 /tmp 留下二十来个目录
（2026-10-26 审计时累计 1215 个）。这里只在退出时统一 rmtree，测试中途需要看现场时
仍可正常读取。
"""

from __future__ import annotations

import atexit
import shutil
import tempfile
from pathlib import Path

_created: list[Path] = []


def temp_dir(prefix: str) -> Path:
    path = Path(tempfile.mkdtemp(prefix=prefix))
    _created.append(path)
    return path


@atexit.register
def _cleanup() -> None:
    for path in _created:
        shutil.rmtree(path, ignore_errors=True)
