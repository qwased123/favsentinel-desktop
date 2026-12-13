"""桌面通知的离线测试 —— 用假 notify-send 脚本验证退出码判断，不真弹通知。"""

from __future__ import annotations

import stat
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import notify
from support import temp_dir


def fake_notify_send(body: str) -> Path:
    """造一个可执行的假 notify-send，body 是脚本里要执行的 shell。"""
    path = temp_dir("favsentinel-notify-test-") / "notify-send"
    path.write_text("#!/bin/sh\n" + body + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return path


@unittest.skipIf(sys.platform == "win32", "notify-send 仅适用于 Linux（Windows Toast 见 test_windows_compat.py）")
class TestSend(unittest.TestCase):
    def _send(self, body: str) -> bool:
        exe = fake_notify_send(body)
        with mock.patch.object(notify, "available", return_value=str(exe)), mock.patch.object(
            notify, "has_session", return_value=True
        ):
            return notify.send("标题", "内容")

    def test_退出码非零不算发成功(self):
        with self.assertLogs("favsentinel.notify", level="WARNING"):
            self.assertFalse(self._send("exit 1"))

    def test_退出码零才算发成功(self):
        self.assertTrue(self._send("exit 0"))

    def test_标题以短横线开头不会被当成选项(self):
        seen = {}

        class Done:
            returncode = 0

        def fake_run(argv, **kw):
            seen["argv"] = argv
            return Done()

        with mock.patch.object(notify, "available", return_value="/usr/bin/notify-send"), \
             mock.patch.object(notify, "has_session", return_value=True), \
             mock.patch.object(notify.subprocess, "run", side_effect=fake_run):
            self.assertTrue(notify.send("-RF 干扰", "内容"))
        argv = seen["argv"]
        self.assertEqual(argv[argv.index("--") + 1], "-RF 干扰")

    def test_没有_notify_send_时静默跳过(self):
        with mock.patch.object(notify, "available", return_value=None):
            self.assertFalse(notify.send("标题"))


if __name__ == "__main__":
    unittest.main()
