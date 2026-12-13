"""配置读取的离线测试：手改坏的 config.json 不能反向生效或让整轮任务崩掉。"""

from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from favsentinel import config


class TestLoadConfig(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name}).start()
        self.addCleanup(mock.patch.stopall)

    def _write(self, data) -> dict:
        config.ensure_dirs()
        config.config_path().write_text(json.dumps(data), encoding="utf-8")
        return config.load_config()

    @unittest.skipIf(sys.platform == "win32", "POSIX 目录权限位仅适用于非 Windows")
    def test_配置目录是0700(self):
        config.ensure_dirs()
        self.assertEqual(stat.S_IMODE(config.config_dir().stat().st_mode), 0o700)

    def test_字符串false不能把通知关掉(self):
        """手写成 `"notify": "false"` 时以前 `bool("false")` 为真，开关反向。"""
        self.assertTrue(self._write({"notify": "false"})["notify"])

    def test_非对象json退回默认配置(self):
        """整份文件写成数组时以前抛 TypeError，连桌面窗口都起不来。"""
        self.assertEqual(self._write([1, 2])["notify"], config.DEFAULT_CONFIG["notify"])

    def test_坏数字退回默认(self):
        self.assertEqual(self._write({"verify_budget": "很多"})["verify_budget"], 60)
        self.assertEqual(self._write({"verify_budget": "120"})["verify_budget"], 120)

    def test_不认识的键原样保留(self):
        self.assertEqual(self._write({"将来加的": "值"})["将来加的"], "值")

    def test_请求间隔显式0就是0(self):
        self.assertEqual(config.request_interval({"request_min_interval": 0}), 0.0)
        self.assertEqual(config.request_interval({}), 0.6)
        self.assertEqual(config.request_interval({"request_min_interval": "坏值"}), 0.6)

    def test_不是utf8也改名备份并回默认(self):
        config.ensure_dirs()
        config.config_path().write_bytes("通知开关：关".encode("gbk"))
        with self.assertLogs("favsentinel.config", level="WARNING"):
            cfg = config.load_config()
        self.assertEqual(cfg["notify"], config.DEFAULT_CONFIG["notify"])
        bads = list(config.config_path().parent.glob("config.json.bad-*"))
        self.assertEqual(len(bads), 1, "非 UTF-8 也要留证据，不能一抛了之")
        self.assertEqual(config.load_config()["notify"], config.DEFAULT_CONFIG["notify"])

    def test_坏json改名备份并回默认(self):
        """坏 JSON 以前静默回默认值，下次保存就把用户配置整个覆盖掉。"""
        config.ensure_dirs()
        p = config.config_path()
        p.write_text('{"notify": tru', encoding="utf-8")
        with self.assertLogs("favsentinel.config", level="WARNING"):
            cfg = config.load_config()
        self.assertEqual(cfg["notify"], config.DEFAULT_CONFIG["notify"])
        self.assertFalse(p.exists())
        bads = list(p.parent.glob("config.json.bad-*"))
        self.assertEqual(len(bads), 1)
        self.assertEqual(bads[0].read_text(encoding="utf-8"), '{"notify": tru')

    def test_坏json只备份一次(self):
        config.ensure_dirs()
        p = config.config_path()
        p.write_text("{", encoding="utf-8")
        with self.assertLogs("favsentinel.config", level="WARNING"):
            config.load_config()
            config.load_config()  # 原文件已经挪走，不该再产生第二个备份
        self.assertEqual(len(list(p.parent.glob("config.json.bad-*"))), 1)

    def test_原子写失败不留临时文件(self):
        config.ensure_dirs()
        with mock.patch.object(config.os, "replace", side_effect=OSError("磁盘满")):
            with self.assertRaises(OSError):
                config.save_config({"a": 1})
        self.assertEqual(list(config.config_dir().glob(".tmp-*")), [])

    def test_原子写先fsync再替换(self):
        config.ensure_dirs()
        seen = []
        real_replace = config.os.replace

        def fake_replace(src, dst):
            seen.append("replace")
            real_replace(src, dst)

        with mock.patch.object(config.os, "fsync", side_effect=lambda fd: seen.append("fsync")), \
                mock.patch.object(config.os, "replace", side_effect=fake_replace):
            config.save_config({"a": 1})
        self.assertEqual(seen, ["fsync", "replace"])
        self.assertEqual(json.loads(config.config_path().read_text(encoding="utf-8")), {"a": 1})


if __name__ == "__main__":
    unittest.main()
