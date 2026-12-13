"""给宿主子进程用的环境变量（docs/SPEC.md §10）。

AppImage 的 AppRun 会把随包的 `usr/lib`、PyInstaller 会把 `_internal/` 前置到
`LD_LIBRARY_PATH`。自带的 notify-send / systemctl / 用户自己的 yt-dlp 不该继承这些
捆绑库路径——在较新的发行版上它们可能与系统 `libstdc++` 等冲突。
"""

from __future__ import annotations

import os
import sys


def _bundle_prefixes() -> list[str]:
    prefixes = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        prefixes.append(os.path.realpath(str(meipass)))
    appdir = os.environ.get("APPDIR")
    if appdir:
        prefixes.append(os.path.realpath(os.path.join(appdir, "usr", "lib")))
    # 直接运行 AppDir/AppRun 时没有 APPDIR：按 exe 位置兜底推导 usr/lib
    # 不能用 realpath(sys.executable)：venv 的 python 是 /usr/bin/python 的软链，会被解析到 /usr/lib
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    fallback = os.path.realpath(os.path.join(exe_dir, os.pardir, "lib"))
    if os.path.isdir(fallback) and fallback not in prefixes:
        prefixes.append(fallback)
    return prefixes


def host_env() -> dict[str, str]:
    """冻结态下剥掉随包库路径，返回可传给宿主子进程的环境；非冻结态原样复制。"""
    env = dict(os.environ)
    if not getattr(sys, "frozen", False):
        return env
    base = os.environ.get("LD_LIBRARY_PATH_ORIG")
    if base is None:
        base = env.get("LD_LIBRARY_PATH", "")
    prefixes = _bundle_prefixes()
    kept = []
    for part in base.split(os.pathsep):
        if not part:
            continue
        real = os.path.realpath(part)
        if any(real == prefix or real.startswith(prefix + os.sep) for prefix in prefixes):
            continue
        kept.append(part)
    if kept:
        env["LD_LIBRARY_PATH"] = os.pathsep.join(kept)
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env
