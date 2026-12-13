"""`favsentinel scan --all` 与命令行的离线测试（不联网、不碰真实状态库）。

跑法： cd /path/to/favsentinel && PYTHONPATH=src python3 -m unittest discover -s tests -v
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import api, cli, store
from support import temp_dir

BV = "BV1JhHv6sE1D"


class FakeClient:
    """假客户端：记下被扫的 media_id，每个夹都给一个正常视频。"""

    def __init__(self):
        self.scanned: list[str] = []

    def fav_medias(self, media_id):
        self.scanned.append(str(media_id))
        return {}, [
            {"bvid": BV, "id": 1, "title": "正常视频", "attr": 0, "upper": {"mid": 9, "name": "UP"}}
        ]

    def fav_ids(self, media_id):
        return [{"bvid": BV, "aid": "1"}]

    def nav(self):
        return {"is_login": True, "mid": 9, "uname": "UP"}

    def view(self, bvid=None, aid=None):
        return 62002, None, "稿件不可见"


class ExpiredClient(FakeClient):
    def nav(self):
        return {"is_login": False}


class FlakyNavClient(FakeClient):
    def nav(self):
        raise api.ApiError("网络错误", code=-1)


class TestScanAll(unittest.TestCase):
    def setUp(self):
        self.conn = store.connect(temp_dir("favsentinel-cli-") / "state.db")
        store.init_db(self.conn)
        self.addCleanup(self.conn.close)
        store.upsert_favlist(self.conn, "111", "勾选的")
        store.set_selected(self.conn, "111", True)
        store.upsert_favlist(self.conn, "222", "没勾选的")

    def _scan(self, all_flag: bool) -> list[str]:
        client = FakeClient()
        args = mock.Mock(all=all_flag, json=False)
        with mock.patch.object(cli, "_open_db", return_value=self.conn), \
                mock.patch.object(cli, "_client", return_value=client), \
                mock.patch.object(cli.config, "load_config", return_value={"backup_root": ""}), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_scan(args), 0)
        return sorted(client.scanned)

    def test_all_真的扫全部收藏夹(self):
        self.assertEqual(self._scan(True), ["111", "222"])
        self.assertEqual(store.get_state(self.conn, "222", BV), "present")

    def test_不加all只扫勾选的(self):
        self.assertEqual(self._scan(False), ["111"])

    def test_全部夹扫描失败要退非零(self):
        args = mock.Mock(all=True, json=False)
        errors = {"111": {"error": "网络错误"}, "222": {"error": "风控"}}
        with mock.patch.object(cli, "_open_db", return_value=self.conn), \
                mock.patch.object(cli, "_client", return_value=FakeClient()), \
                mock.patch.object(cli.config, "load_config", return_value={"backup_root": ""}), \
                mock.patch.object(cli.scan, "scan_all", return_value=errors), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_scan(args), 1, "每个夹都 ✗ 时脚本得能看出来")

    def test_json_stdout可整体解析(self):
        args = mock.Mock(all=True, json=True)
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_open_db", return_value=self.conn), \
                mock.patch.object(cli, "_client", return_value=FakeClient()), \
                mock.patch.object(cli.config, "load_config", return_value={"backup_root": ""}), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.cmd_scan(args), 0)
        data = json.loads(out.getvalue())  # 进度行/结果行不能混进 stdout
        self.assertIn("111", data)
        self.assertIn("✓", err.getvalue())  # 人类可读的行改走 stderr

    def test_部分失败不影响退出码(self):
        args = mock.Mock(all=True, json=False)
        mixed = {"111": {"error": "网络错误"}, "222": {"counts": {"total": 1, "present": 1}}}
        with mock.patch.object(cli, "_open_db", return_value=self.conn), \
                mock.patch.object(cli, "_client", return_value=FakeClient()), \
                mock.patch.object(cli.config, "load_config", return_value={"backup_root": ""}), \
                mock.patch.object(cli.scan, "scan_all", return_value=mixed), \
                contextlib.redirect_stdout(io.StringIO()), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.cmd_scan(args), 0)

    def test_风控中止即使有成功的夹也要退非零(self):
        mixed = {"111": {"counts": {}}, "222": {"aborted": "risk"}}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.object(cli, "_open_db", return_value=self.conn), \
                mock.patch.object(cli, "_client", return_value=FakeClient()), \
                mock.patch.object(cli.config, "load_config", return_value={}), \
                mock.patch.object(cli.scan, "scan_all", return_value=mixed), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(cli.cmd_scan(mock.Mock(all=True, json=True)), 1)
        self.assertEqual(json.loads(out.getvalue())["222"]["aborted"], "risk")
        self.assertIn("风控", err.getvalue())


class TestRunScheduledExit(unittest.TestCase):
    """systemd 调起的入口：扫描全失败必须退非零，否则 journal 里看不出来。"""

    def _code(self, summary: dict) -> int:
        args = mock.Mock(json=False, no_lock=True)
        with mock.patch.object(cli.jobs, "run_scheduled", return_value=summary), \
             contextlib.redirect_stdout(io.StringIO()), \
             contextlib.redirect_stderr(io.StringIO()):
            return cli.cmd_run_scheduled(args)

    def test_全失败退1(self):
        summary = {"scanned": 2, "scan_failed": 2, "message": "扫描全失败（2 个夹）：网络错误"}
        self.assertEqual(self._code(summary), 1)

    def test_部分失败仍退0(self):
        """只要还有一个夹读成功，这一轮就不是废的；以前一个夹失败整晚都记 failed。"""
        summary = {"scanned": 2, "scan_failed": 1, "message": "完成"}
        self.assertEqual(self._code(summary), 0)

    def test_正常退0(self):
        self.assertEqual(self._code({"scanned": 1, "scan_failed": 0, "message": "完成"}), 0)

    def test_定时中止或备份未执行退非零(self):
        for failure in ({"aborted": "risk"}, {"stopped": True}, {"backup_error": "盘点失败"}):
            with self.subTest(failure=failure):
                self.assertEqual(self._code({"scanned": 2, "scan_failed": 0, **failure}), 1)


class TestScanLoginGate(unittest.TestCase):
    def _scan(self, client):
        import tempfile

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": directory}
        ):
            conn = store.connect(Path(directory) / "state.db")
            try:
                store.init_db(conn)
                store.upsert_favlist(conn, "111", "勾选的")
                store.set_selected(conn, "111", True)
                with mock.patch.object(cli, "_open_db", return_value=conn), \
                     mock.patch.object(cli, "_client", return_value=client), \
                     contextlib.redirect_stdout(io.StringIO()), \
                     contextlib.redirect_stderr(io.StringIO()):
                    import argparse

                    return cli.cmd_scan(argparse.Namespace(all=False, json=False))
            finally:
                conn.close()

    def test_登录过期在扫描前中止并退非零(self):
        client = ExpiredClient()
        self.assertEqual(self._scan(client), 1)
        self.assertEqual(client.scanned, [], "登录过期不能继续扫")

    def test_登录过期在json模式也输出可解析JSON(self):
        import tempfile

        with tempfile.TemporaryDirectory() as directory, mock.patch.dict(
            os.environ, {"XDG_CONFIG_HOME": directory}
        ):
            conn = store.connect(Path(directory) / "state.db")
            try:
                store.init_db(conn)
                store.upsert_favlist(conn, "111", "勾选的")
                store.set_selected(conn, "111", True)
                out, err = io.StringIO(), io.StringIO()
                with mock.patch.object(cli, "_open_db", return_value=conn), \
                     mock.patch.object(cli, "_client", return_value=ExpiredClient()), \
                     contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    import argparse

                    code = cli.cmd_scan(argparse.Namespace(all=False, json=True))
                self.assertEqual(code, 1)
                data = json.loads(out.getvalue())
                self.assertTrue(data["login_required"])
            finally:
                conn.close()
            self.assertIn("登录已过期", err.getvalue())

    def test_网络错误不误判成登录过期(self):
        client = FlakyNavClient()
        self.assertEqual(self._scan(client), 0)
        self.assertEqual(client.scanned, ["111"], "网络错误应继续扫描")

    def test_登录预检遇风控应立即中止(self):
        client = FakeClient()
        client.nav = mock.Mock(side_effect=api.ApiError("被风控", code=412, retryable=False))
        self.assertEqual(self._scan(client), 1)
        self.assertEqual(client.scanned, [])


if __name__ == "__main__":
    unittest.main()
