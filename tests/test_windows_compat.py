"""Windows 兼容性、跨平台原语、应用内全局日志与 Windows 打包辅助的离线测试。"""

from __future__ import annotations

import logging
import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from favsentinel import api, applog, backup, cli, config, downloader, notify, platform_ops, scheduler  # noqa: E402


class TestAppLogging(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        # Windows 清理临时目录前必须先释放 app.log / crash.log 文件句柄（LIFO 顺序先于 tmp.cleanup 执行）
        self.addCleanup(applog.close_app_logging)
        mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name}).start()
        self.addCleanup(mock.patch.stopall)

    def test_全局日志落盘并排除下载刷屏(self):
        path = applog.setup_app_logging()
        self.assertIsNotNone(path)
        assert path is not None
        self.assertEqual(path, applog.app_log_path())
        logging.getLogger("favsentinel.test_probe").warning("全局测试警告")
        logging.getLogger("favsentinel.download").info("下载进度刷屏不应进入app.log")
        for h in logging.getLogger("favsentinel").handlers:
            h.flush()
        content = path.read_text(encoding="utf-8")
        self.assertIn("全局测试警告", content)
        self.assertNotIn("下载进度刷屏不应进入app.log", content)

    def test_重复初始化不叠处理器(self):
        applog.setup_app_logging()
        applog.setup_app_logging()
        handlers = [
            h for h in logging.getLogger("favsentinel").handlers
            if getattr(h, "_favsentinel_app_log", False)
        ]
        self.assertEqual(len(handlers), 1)


class TestPlatformOpsAndWindowsPaths(unittest.TestCase):
    def test_windows_config_dir_uses_localappdata(self):
        env = {"LOCALAPPDATA": r"C:\Users\Demo\AppData\Local"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch.object(config.sys, "platform", "win32"):
            self.assertEqual(str(config.config_dir()).replace("\\", "/"), "C:/Users/Demo/AppData/Local/FavSentinel")
            self.assertEqual(str(config.cache_dir()).replace("\\", "/"), "C:/Users/Demo/AppData/Local/FavSentinel/cache")

    def test_windows_reserved_dirname_escaped(self):
        for bad in ("CON", "prn", "Aux", "nul", "COM1", "lpt9", "CON.txt"):
            safe = backup.safe_dirname(bad)
            self.assertTrue(safe.startswith("_"), f"{bad!r} -> {safe!r}")

    def test_windows_subprocess_kwargs_and_tools(self):
        with mock.patch.object(platform_ops, "IS_WINDOWS", True):
            kw = platform_ops.subprocess_kwargs(new_group=True)
            self.assertIn("creationflags", kw)
            self.assertNotIn("start_new_session", kw)
            self.assertEqual(platform_ops.bundled_tool_name("yt-dlp"), "yt-dlp.exe")
            self.assertEqual(platform_ops.bundled_tool_name("ffmpeg"), "ffmpeg.exe")
            parts = platform_ops.split_args(r'--cookies "C:\My Dir\c.txt" --proxy http://127.0.0.1:7890')
            self.assertEqual(parts, ["--cookies", r"C:\My Dir\c.txt", "--proxy", "http://127.0.0.1:7890"])

    def test_windows_kill_tree_calls_taskkill(self):
        fake_proc = mock.Mock()
        fake_proc.pid = 4321
        fake_proc.wait.return_value = 0
        with mock.patch.object(platform_ops, "IS_WINDOWS", True), \
             mock.patch.object(platform_ops.subprocess, "run") as run_mock:
            downloader._kill_tree(fake_proc)
        run_mock.assert_called_once()
        argv = run_mock.call_args.args[0]
        self.assertEqual(argv, ["taskkill", "/F", "/T", "/PID", "4321"])

    def test_windows_replace_retry_recovers_from_permission_error(self):
        calls = {"n": 0}
        real_replace = os.replace

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("Defender scanning")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as d:
            src = Path(d) / "a.tmp"
            dst = Path(d) / "a.json"
            src.write_text("ok", encoding="utf-8")
            with mock.patch.object(platform_ops, "IS_WINDOWS", True), \
                 mock.patch.object(platform_ops.os, "replace", side_effect=flaky), \
                 mock.patch.object(platform_ops.time, "sleep"):
                platform_ops.replace_with_retry(src, dst)
            self.assertEqual(calls["n"], 3)
            self.assertEqual(dst.read_text(encoding="utf-8"), "ok")

    def test_cmd_desktop_does_not_require_display_on_windows(self):
        fake_desktop = mock.Mock()
        fake_desktop.run.return_value = 0
        with mock.patch.dict(os.environ, {}, clear=True), \
             mock.patch.object(cli.sys, "platform", "win32"), \
             mock.patch.dict(sys.modules, {"favsentinel.desktop": fake_desktop}):
            rc = cli.cmd_desktop(mock.Mock())
        self.assertEqual(rc, 0)
        fake_desktop.run.assert_called_once()


class TestWindowsSchedulerAndNotify(unittest.TestCase):
    def test_parse_win_task_xml(self):
        sample = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>2026-12-13T08:30:00</StartBoundary>
      <Enabled>true</Enabled>
    </CalendarTrigger>
  </Triggers>
  <Settings><Enabled>true</Enabled></Settings>
  <Actions Context="Author">
    <Exec>
      <Command>C:\\FavSentinel\\FavSentinel.exe</Command>
      <Arguments>run-scheduled</Arguments>
    </Exec>
  </Actions>
</Task>"""
        parsed = scheduler._parse_win_task_xml(sample)
        self.assertTrue(parsed["enabled"])
        self.assertEqual(parsed["time"], "08:30")
        self.assertEqual(parsed["command"], r"C:\FavSentinel\FavSentinel.exe")
        self.assertEqual(parsed["arguments"], "run-scheduled")

    def test_windows_notify_uses_encoded_powershell(self):
        done = mock.Mock(returncode=0)
        with mock.patch.object(platform_ops, "IS_WINDOWS", True), \
             mock.patch.object(notify, "available", return_value="powershell.exe"), \
             mock.patch.object(notify, "has_session", return_value=True), \
             mock.patch.object(notify.subprocess, "run", return_value=done) as run_mock:
            ok = notify.send("标题 <测试>", "内容 & 详情")
        self.assertTrue(ok)
        argv = run_mock.call_args.args[0]
        self.assertEqual(argv[0], "powershell.exe")
        self.assertIn("-EncodedCommand", argv)


class TestWindowsIcoGenerator(unittest.TestCase):
    def test_build_ico_creates_valid_multiframe_ico(self):
        import importlib.util

        spec = importlib.util.spec_from_file_location("build_windows", ROOT / "packaging/build_windows.py")
        assert spec and spec.loader
        build_windows = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(build_windows)

        with tempfile.TemporaryDirectory() as d:
            ico = Path(d) / "favsentinel.ico"
            build_windows.build_ico(ROOT / "packaging/favsentinel.svg", ico, sizes=(16, 32, 256))
            raw = ico.read_bytes()
            reserved, kind, count = struct.unpack("<HHH", raw[:6])
            self.assertEqual((reserved, kind, count), (0, 1, 3))
            self.assertGreater(len(raw), 500)

    def test_ssl_context_loads_certifi_when_available(self):
        fake_certifi = mock.Mock()
        fake_certifi.where.return_value = "/fake/cacert.pem"
        fake_ctx = mock.Mock()
        api.ssl_context.cache_clear()
        try:
            with mock.patch.dict(sys.modules, {"certifi": fake_certifi}), \
                 mock.patch.object(api.ssl, "create_default_context", return_value=fake_ctx):
                ctx = api.ssl_context()
            self.assertIs(ctx, fake_ctx)
            fake_ctx.load_verify_locations.assert_called_once_with(cafile="/fake/cacert.pem")
        finally:
            api.ssl_context.cache_clear()

    def test_inno_setup_script_is_utf8_bom_and_current_user_mode(self):
        iss = ROOT / "packaging/favsentinel.iss"
        raw = iss.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"), "Inno Setup Unicode .iss 必须带 UTF-8 BOM")
        text = raw.decode("utf-8-sig")
        self.assertIn("PrivilegesRequired=lowest", text)
        self.assertIn("DisableDirPage=no", text)
        self.assertIn("OutputBaseFilename=FavSentinel-Windows-x86_64-Setup", text)
        self.assertIn("FavSentinelScan", text)


if __name__ == "__main__":
    unittest.main()
