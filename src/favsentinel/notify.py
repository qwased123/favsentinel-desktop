"""桌面通知（notify-send）。

只在「状态发生变化」时调用，见 jobs.run_scheduled。
没有图形会话 / 没装 notify-send 时静默跳过，不抛异常——定时任务不能因此失败。
"""

from __future__ import annotations

import logging
import os
import shutil
import subprocess

from . import hostenv

log = logging.getLogger(__name__)

APP_NAME = "收藏夹守望"


def available() -> str | None:
    return shutil.which("notify-send")


def has_session() -> bool:
    return bool(
        os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        or os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
    )


def send(title: str, body: str = "", *, urgency: str = "normal") -> bool:
    """弹一条桌面通知。返回是否真的发出去了。"""
    exe = available()
    if not exe:
        log.info("没有 notify-send，跳过通知：%s", title)
        return False
    if not has_session():
        log.info("当前没有图形会话，跳过通知：%s", title)
        return False
    try:
        proc = subprocess.run(
            # `--` 收尾选项：标题以 `-` 开头时（视频名可能如此）不会被当成 notify-send 的参数
            [exe, "-a", APP_NAME, "-u", urgency, "--", title, body or title],
            check=False,
            timeout=10,
            env=hostenv.host_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        if proc.returncode != 0:
            log.warning("桌面通知没发出去（退出码 %s）：%s", proc.returncode, title)
            return False
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("桌面通知失败：%s", exc)
        return False
