"""CLI 的离线冒烟：参数接线 + 只读子命令（不联网、不起窗）。

cli.py 原来只有 8% 覆盖率，`backup-off` 漏进命令表这种错只能靠人眼看。
"""

import contextlib
import io
import json
import os
import unittest
from unittest.mock import patch

from favsentinel import cli, config, store
from support import temp_dir


class CliSmokeTests(unittest.TestCase):
    def setUp(self):
        self.directory = temp_dir("favsentinel-cli-offline-")
        self.env = patch.dict(os.environ, {"XDG_CONFIG_HOME": str(self.directory)})
        self.env.start()
        config.ensure_dirs()

    def tearDown(self):
        self.env.stop()

    def _run(self, *argv: str) -> tuple[int, str]:
        out = io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
                code = cli.main(list(argv))
        except SystemExit as exc:  # --help/--version 走 argparse 的退出
            code = int(exc.code or 0)
        return code, out.getvalue()

    def _run_split(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        try:
            with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                code = cli.main(list(argv))
        except SystemExit as exc:
            code = int(exc.code or 0)
        return code, out.getvalue(), err.getvalue()

    def _seed(self):
        conn = store.connect(config.db_path())
        try:
            store.init_db(conn)
            store.upsert_favlist(conn, "123", "示例收藏夹", media_count=2)
        finally:
            conn.close()

    def test_版本(self):
        code, out = self._run("--version")
        self.assertEqual(code, 0)
        self.assertIn("favsentinel", out)

    def test_paths_列出状态库位置(self):
        code, out = self._run("paths")
        self.assertEqual(code, 0)
        self.assertIn("state.db", out)

    def test_overview_打出收藏夹(self):
        self._seed()
        code, out = self._run("overview")
        self.assertEqual(code, 0)
        self.assertIn("示例收藏夹", out)

    def test_changes_空库也能跑(self):
        self._seed()
        code, _out = self._run("changes")
        self.assertEqual(code, 0)

    def test_plan_空库给出合计(self):
        self._seed()
        code, out = self._run("plan")
        self.assertEqual(code, 0)
        self.assertIn("合计", out)

    def test_backup_on_off_真的改了库(self):
        self._seed()
        self.assertEqual(self._run("backup-on", "123")[0], 0)
        conn = store.connect(config.db_path())
        try:
            row = store.list_favlists(conn)[0]
            self.assertEqual(row["backup_enabled"], 1)
        finally:
            conn.close()
        self.assertEqual(self._run("backup-off", "123")[0], 0)
        conn = store.connect(config.db_path())
        try:
            row = store.list_favlists(conn)[0]
            self.assertEqual(row["backup_enabled"], 0)
        finally:
            conn.close()

    def test_help_覆盖所有子命令(self):
        code, out = self._run("--help")
        self.assertEqual(code, 0)
        for name in ("scan", "overview", "plan", "backup", "backup-off", "source", "paths"):
            self.assertIn(name, out)

    def test_意外异常打一行提示不打栈(self):
        with patch.object(cli.backup, "plan_all", side_effect=PermissionError("拒绝访问")):
            code, out, err = self._run_split("plan")
        self.assertEqual(code, 1)
        self.assertIn("✗", err)
        self.assertIn("拒绝访问", err)
        self.assertNotIn("Traceback", out + err)

    def test_坏状态库也不吐栈(self):
        config.ensure_dirs()
        config.db_path().write_bytes("这不是 sqlite".encode())
        code, out, err = self._run_split("overview")
        self.assertEqual(code, 1)
        self.assertIn("✗", err)
        self.assertNotIn("Traceback", out + err)

    def test_备份失败不吐栈(self):
        with patch.object(
            cli.downloader, "run_backup", side_effect=cli.downloader.DownloadError("还没设置备份目录")
        ):
            code, out, err = self._run_split("backup")
        self.assertEqual(code, 1)
        self.assertIn("还没设置备份目录", err)
        self.assertNotIn("Traceback", out + err)

    def test_debug_才打完整栈(self):
        with patch.object(cli.backup, "plan_all", side_effect=PermissionError("拒绝访问")):
            code, out, err = self._run_split("--debug", "plan")
        self.assertEqual(code, 1)
        self.assertIn("Traceback", err)
        self.assertNotIn("加 --debug", err, "已经开了 --debug 就别再让人加")

        with patch.object(cli.backup, "plan_all", side_effect=PermissionError("拒绝访问")):
            code, out, err = self._run_split("plan", "--debug")
        self.assertIn("Traceback", err, "--debug 写在子命令后面也要认")

    def test_plan_json_stdout可整体解析(self):
        self._seed()
        code, out, err = self._run_split("plan", "--json")
        self.assertEqual(code, 0)
        data = json.loads(out)  # stdout 里不能夹人类可读的行
        self.assertIn("favlists", data)
        self.assertIn("合计", err)  # 人类可读的行改走 stderr

    def test_run_scheduled_json_stdout可整体解析(self):
        summary = {"scanned": 1, "scan_failed": 0, "message": "完成"}
        with patch.object(cli.jobs, "run_scheduled", return_value=summary):
            code, out, err = self._run_split("run-scheduled", "--json", "--no-lock")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), summary)

    def test_run_scheduled_json跳过也给JSON(self):
        with patch.object(
            cli.jobs, "run_scheduled", side_effect=cli.jobs.AlreadyRunning("已有任务在跑")
        ):
            code, out, err = self._run_split("run-scheduled", "--json", "--no-lock")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), {"skipped": "已有任务在跑"})

    def test_无图形会话提示中文并退2(self):
        with patch.object(cli.sys, "platform", "linux"), \
             patch.dict(os.environ, {"DISPLAY": "", "WAYLAND_DISPLAY": ""}):
            code, out, err = self._run_split()  # 无参数 = 默认桌面窗口
        self.assertEqual(code, 2)
        self.assertIn("图形会话", err)
        self.assertNotIn("Traceback", err)

    def test_source_add必须是真的目录(self):
        self._seed()
        movie = self.directory / "x.mp4"
        movie.write_text("x", encoding="utf-8")
        for path in (str(movie), str(self.directory / "不存在")):
            code, out, err = self._run_split("source", "add", "123", path)
            self.assertEqual(code, 2, path)
            self.assertIn("✗", err)
        with patch.object(cli.backup, "refresh_inventory", return_value={}):
            code, out, err = self._run_split("source", "add", "123", str(self.directory))
        self.assertEqual(code, 0, err)

    def test_source_add和remove都会带着配置里的backup_root重盘点(self):
        self._seed()
        backup_root = self.directory / "备份"
        own_dir = backup_root / "示例收藏夹"
        own_dir.mkdir(parents=True)
        (own_dir / "自有 [BV1A7GrzKELW].mp4").write_bytes(b"own")
        ext_dir = self.directory / "老备份"
        ext_dir.mkdir()
        (ext_dir / "外置 [BV1JhHv6sE1D].mp4").write_bytes(b"ext")
        cfg = config.load_config()
        cfg["backup_root"] = str(backup_root)
        config.save_config(cfg)

        code, _out, err = self._run_split("source", "add", "123", str(ext_dir))
        self.assertEqual(code, 0, err)
        conn = store.connect(config.db_path())
        try:
            bvids = {r["bvid"] for r in conn.execute("SELECT bvid FROM backup_file WHERE media_id='123'")}
            self.assertEqual(bvids, {"BV1A7GrzKELW", "BV1JhHv6sE1D"})
        finally:
            conn.close()

        code, _out, err = self._run_split("source", "remove", "123", str(ext_dir))
        self.assertEqual(code, 0, err)
        conn = store.connect(config.db_path())
        try:
            bvids = {r["bvid"] for r in conn.execute("SELECT bvid FROM backup_file WHERE media_id='123'")}
            self.assertEqual(bvids, {"BV1A7GrzKELW"}, "解除认领应立刻清掉外部账本并保留自有账本")
        finally:
            conn.close()

    def test_重复认领时盘点失败保留原登记和备注(self):
        self._seed()
        source = self.directory / "旧备份"
        source.mkdir()
        conn = store.connect(config.db_path())
        self.addCleanup(conn.close)
        store.add_external_source(conn, "123", str(source), note="旧备注")
        with patch.object(cli.backup, "refresh_inventory", side_effect=OSError("盘点失败")):
            code, _, err = self._run_split("source", "add", "123", str(source), "--note", "新备注")
        self.assertEqual(code, 1)
        self.assertIn("盘点失败", err)
        rows = store.list_external_sources(conn, "123")
        self.assertEqual([(r["path"], r["note"]) for r in rows], [(str(source), "旧备注")])

    def test_plan_来源读不到也不崩(self):
        """外置盘没挂时 plan 以前取 w['count'] 直接 KeyError，正是最该给出提示的场景。"""
        self._seed()
        conn = store.connect(config.db_path())
        store.set_backup_enabled(conn, "123", True)
        store.add_external_source(conn, "123", str(self.directory / "拔掉的盘"))
        conn.close()
        cfg = config.load_config()
        cfg["backup_root"] = str(self.directory / "备份")
        config.save_config(cfg)
        code, out, err = self._run_split("plan")
        self.assertEqual(code, 0, out + err)
        self.assertIn("不存在或不可读", out + err)
        self.assertNotIn("Traceback", out + err)

    def test_run_scheduled_未登录退非零(self):
        with patch.object(cli.jobs, "run_scheduled", return_value={"login_required": True, "scanned": 0}):
            code, out, err = self._run_split("run-scheduled", "--json", "--no-lock")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out), {"login_required": True, "scanned": 0})

    def test_schedule_on装不上会回滚配置(self):
        cfg = config.load_config()
        cfg["schedule_enabled"] = False
        config.save_config(cfg)
        with patch.object(cli.scheduler, "sync", return_value={"installed": False, "enabled": False, "message": "没装成"}):
            code, out, err = self._run_split("schedule", "on", "23:30")
        self.assertEqual(code, 1)
        self.assertFalse(config.load_config()["schedule_enabled"], "没开成不能留一个亮着的开关")

    def test_schedule_已启用但未计时不能报开启成功(self):
        info = {"installed": True, "enabled": True, "active": False, "message": "启动失败"}
        with patch.object(cli.scheduler, "sync", return_value=info):
            code, out, err = self._run_split("schedule", "on")
        self.assertEqual(code, 1)
        self.assertIn("启动失败", err)
        self.assertFalse(config.load_config()["schedule_enabled"])
        with patch.object(cli.scheduler, "status", return_value=info):
            code, out, err = self._run_split("schedule", "show")
        self.assertEqual(code, 0)
        self.assertIn("未在计时", out)
        self.assertNotIn("已开启", out)

    def test_schedule_show_未安装不打印None(self):
        with patch.dict(os.environ, {"FAVSENTINEL_SYSTEMD_DIR": str(self.directory / "units")}), \
                patch.object(cli.scheduler, "systemd_available", return_value=False):
            code, out, err = self._run_split("schedule", "show")
        self.assertEqual(code, 0)
        self.assertNotIn("None", out)
        self.assertIn("未安装", out)

    def test_schedule_show_坏时间不按原文报(self):
        cfg = config.load_config()
        cfg["schedule_time"] = "25:99"
        config.save_config(cfg)
        with patch.dict(os.environ, {"FAVSENTINEL_SYSTEMD_DIR": str(self.directory / "units")}), \
                patch.object(cli.scheduler, "systemd_available", return_value=False):
            code, out, err = self._run_split("schedule", "show")
        self.assertEqual(code, 0)
        self.assertNotIn("每天 25:99", out)
        self.assertIn("无效", out)

    def test_schedule_on坏时间退2且不写开启(self):
        cfg = config.load_config()
        cfg["schedule_time"] = "25:99"
        config.save_config(cfg)
        code, out, err = self._run_split("schedule", "on")
        self.assertEqual(code, 2)
        self.assertIn("✗", err)
        self.assertFalse(config.load_config()["schedule_enabled"])


if __name__ == "__main__":
    unittest.main()
