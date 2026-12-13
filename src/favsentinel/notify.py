"""桌面通知：Linux 走 notify-send，Windows 走原生系统 Toast 通知。

只在「状态发生变化」时调用，见 jobs.run_scheduled。
没有图形会话 / 系统通知工具不可用时静默跳过，不抛异常——定时任务不能因此失败。
"""

from __future__ import annotations

import base64
import logging
import os
import shutil
import subprocess
from xml.sax.saxutils import escape as _xml_escape

from . import hostenv, platform_ops

log = logging.getLogger(__name__)

APP_NAME = "收藏夹守望"
_WIN_AUMID = "{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\\WindowsPowerShell\\v1.0\\powershell.exe"


def available() -> str | None:
    if platform_ops.IS_WINDOWS:
        return shutil.which("powershell.exe") or shutil.which("powershell")
    return shutil.which("notify-send")


def has_session() -> bool:
    if platform_ops.IS_WINDOWS:
        # Windows 交互用户会话下可直接弹 Toast；仅在明确无用户名的服务态跳过
        return bool(os.environ.get("USERNAME") or os.environ.get("USERPROFILE"))
    return bool(
        os.environ.get("DBUS_SESSION_BUS_ADDRESS")
        or os.environ.get("DISPLAY")
        or os.environ.get("WAYLAND_DISPLAY")
    )


def _send_windows(exe: str, title: str, body: str) -> bool:
    safe_title = _xml_escape(title)
    safe_body = _xml_escape(body or title)
    ps_script = (
        "[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, "
        "ContentType = WindowsRuntime] > $null; "
        "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, "
        "ContentType = WindowsRuntime] > $null; "
        f"$xml = '<toast><visual><binding template=\"ToastText02\">"
        f"<text id=\"1\">{safe_title}</text>"
        f"<text id=\"2\">{safe_body}</text>"
        "</binding></visual></toast>'; "
        "$doc = New-Object Windows.Data.Xml.Dom.XmlDocument; "
        "$doc.LoadXml($xml); "
        "$toast = New-Object Windows.UI.Notifications.ToastNotification $doc; "
        f"[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier('{_WIN_AUMID}').Show($toast)"
    )
    encoded = base64.b64encode(ps_script.encode("utf-16le")).decode("ascii")
    try:
        proc = subprocess.run(
            [exe, "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded],
            check=False,
            timeout=15,
            env=hostenv.host_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **platform_ops.subprocess_kwargs(),
        )
        if proc.returncode != 0:
            log.warning("Windows 桌面通知没发出去（退出码 %s）：%s", proc.returncode, title)
            return False
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Windows 桌面通知失败：%s", exc)
        return False


def send(title: str, body: str = "", *, urgency: str = "normal") -> bool:
    """弹一条桌面通知。返回是否真的发出去了。"""
    exe = available()
    if not exe:
        log.info("没有可用的桌面通知工具，跳过通知：%s", title)
        return False
    if not has_session():
        log.info("当前没有图形会话，跳过通知：%s", title)
        return False
    if platform_ops.IS_WINDOWS:
        return _send_windows(exe, title, body)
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
