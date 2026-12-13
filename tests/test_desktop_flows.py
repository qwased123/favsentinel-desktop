"""desktop_flows 里不依赖 Qt 的部分：纯格式化、开库、登录预检。

这些以前埋在 MainWindow 的方法里，只能起 offscreen 窗口才测得到。
"""

import os
import unittest
from unittest.mock import patch

from favsentinel import config, desktop_flows, store
from support import temp_dir


class FormattingTests(unittest.TestCase):
    def test_scan_summary_只提发生过的变化(self):
        self.assertEqual(
            desktop_flows.scan_summary({"favlists": 3, "added": 2, "removed": 0, "exported": 0}),
            "已扫描 3 个收藏夹，新增 2 条",
        )

    def test_scan_summary_要报导出失败(self):
        text = desktop_flows.scan_summary({"favlists": 1, "export_error": "磁盘满了"})
        self.assertIn("导出快照失败：磁盘满了", text)

    def test_scheduled_message_带齐计数(self):
        text = desktop_flows.scheduled_message(
            {"message": "完成", "scanned": 2, "changed": [1, 2], "backed_up": 3, "failed": 1}
        )
        self.assertIn("完成", text)
        self.assertIn("扫描 2 个夹，变化 2 条，备份 3 条，失败 1 条", text)

    def test_变化明细截断时仍显示总数(self):
        text = desktop_flows.scheduled_message({"events": 301, "changed": [0] * 200})
        self.assertIn("变化 301 条", text)

    def test_tools_report_没找到_ytdlp(self):
        self.assertEqual(
            desktop_flows.tools_report({"ok": False, "message": "没装"}),
            "没找到 yt-dlp：没装",
        )

    def test_tools_report_给出命令与备份目录状态(self):
        text = desktop_flows.tools_report(
            {"ok": True, "command": ["/usr/bin/yt-dlp"], "version": "2026.1", "root": "", "ffmpeg": ""}
        )
        self.assertIn("/usr/bin/yt-dlp", text)
        self.assertIn("没找到（音视频两条轨要合并", text)
        self.assertIn("备份目录：还没设置", text)


class LoginGateTests(unittest.TestCase):
    def test_没登录_报清楚的错误且不发请求(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            with self.assertRaises(RuntimeError) as ctx:
                desktop_flows.authed_client({})
        self.assertIn("还没登录", str(ctx.exception))


class FavlistRowsTests(unittest.TestCase):
    def test_只归档一个夹_另一个夹仍正常排队(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_db(conn)
        bv = "BV1JhHv6sE1D"
        for mid in ("1", "2"):
            store.upsert_favlist(conn, mid, mid)
            store.set_backup_enabled(conn, mid, True)
            store.set_state(conn, mid, bv, "present")
        store.set_archived(conn, "1", bv, True)
        with patch.object(config, "load_config", return_value={}):
            folders = desktop_flows.favlist_rows(conn)
            videos = desktop_flows.collect_videos(conn, None)
        self.assertEqual({f["media_id"]: f["counts"]["total"] for f in folders}, {"1": 0, "2": 1})
        self.assertEqual({v["media_id"]: v["backup_status"] for v in videos}, {"1": "none", "2": "none"})

    def test_夹内统计和视频标签与计划一致(self):
        root = temp_dir("favsentinel-counts-")
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_db(conn)
        store.upsert_favlist(conn, "1", "示例")
        store.set_state(conn, "1", "BV1JhHv6sE1D", "present")
        own = root / "示例"
        own.mkdir()
        (own / ".yt-dlp-archive.txt").write_text("bilibili BV1JhHv6sE1D\n", encoding="utf-8")
        (own / "夹外 [BV1A7GrzKELW].mp4").write_bytes(b"video")
        plan = desktop_flows.backup.plan_for(conn, store.list_favlists(conn)[0], root)
        with patch.object(config, "load_config", return_value={"backup_root": str(root)}):
            item, = desktop_flows.favlist_rows(conn)
            video, = desktop_flows.collect_videos(conn, "1")
        self.assertFalse(video["backed_up"])
        self.assertEqual(video["backup_status"], "verify")
        for field in ("backed_up", "with_file", "bytes"):
            self.assertEqual(item["backup"][field], plan["counts"][field])
            self.assertEqual(item["backup"][field], 0)

    def test_批量加载按夹区分最新失败且查询数不随夹数增长(self):
        root = temp_dir("favsentinel-batch-")
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_db(conn)
        bv = "BV1JhHv6sE1D"
        for i in range(100):
            store.upsert_favlist(conn, str(i), f"夹{i}")
            store.set_state(conn, str(i), bv, "present")
        conn.execute("UPDATE favlist SET own_dir=title")
        store.set_backup_enabled(conn, "1", True)
        store.set_backup_enabled(conn, "2", True)
        store.add_download_log(conn, "1", bv, False, "过期的错误")
        store.add_download_log(conn, "1", bv, True)
        store.add_download_log(conn, "2", bv, False, "新的错误")
        statements = []
        conn.set_trace_callback(statements.append)
        with patch.object(config, "load_config", return_value={"backup_root": str(root)}):
            folders = desktop_flows.favlist_rows(conn)
            counts = [len(statements)]
            statements.clear()
            videos = desktop_flows.collect_videos(conn, None)
            counts.append(len(statements))
        self.assertEqual([len(folders), len(videos)], [100, 100])
        self.assertTrue(all(f["counts"]["present"] == 1 for f in folders))
        errors = {v["media_id"]: v["download_error"] for v in videos if v["download_error"]}
        self.assertEqual(errors, {"2": "新的错误"})
        statuses = {v["media_id"]: v["backup_status"] for v in videos}
        self.assertEqual(statuses["1"], "none")
        self.assertEqual(statuses["2"], "none")
        self.assertEqual(statuses["3"], "none")
        self.assertLessEqual(max(counts), 8, counts)

    def test_下载失败不改变本地状态(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_db(conn)
        bv = "BV1JhHv6sE1D"
        for mid, state in [("a", "unavailable"), ("b", "missing"), ("c", "removed"), ("d", "present")]:
            store.upsert_favlist(conn, mid, mid)
            store.set_backup_enabled(conn, mid, mid != "d")
            store.set_state(conn, mid, bv, state)
            store.add_download_log(conn, mid, bv, False, "上次失败")
        with patch.object(config, "load_config", return_value={}):
            videos = desktop_flows.collect_videos(conn, None)
        self.assertEqual([v["backup_status"] for v in videos], ["none"] * 4)

    def test_同一视频按各夹缓存区分完整残缺和仅认领账本(self):
        conn = store.connect(":memory:")
        self.addCleanup(conn.close)
        store.init_db(conn)
        root = temp_dir("favsentinel-coverage-")
        bv = "BV1JhHv6sE1D"
        for mid, kind in [("a", "merged"), ("b", "archive"), ("c", "incomplete"), ("d", "incomplete")]:
            store.upsert_favlist(conn, mid, mid)
            store.set_backup_enabled(conn, mid, True)
            store.set_state(conn, mid, bv, "unavailable" if mid == "c" else "present")
            store.add_download_log(conn, mid, bv, False)
            scope = str(root / mid)
            store.add_external_source(conn, mid, scope)
            store.replace_backup_files(conn, scope, [{
                "media_id": mid, "source": "external", "bvid": bv, "path": str(root / mid / bv),
                "kind": kind, "expected_parts": 2 if kind == "incomplete" else 1,
            }])
        conn.execute("PRAGMA query_only=ON")
        with patch.object(config, "load_config", return_value={}):
            videos = {v["media_id"]: v for v in desktop_flows.collect_videos(conn, None)}
            single, = desktop_flows.collect_videos(conn, "d")
        self.assertEqual(single, videos["d"])
        self.assertEqual(
            {mid: v["backup_status"] for mid, v in videos.items()},
            {"a": "backed_up", "b": "verify", "c": "incomplete", "d": "incomplete"},
        )
        self.assertFalse(videos["b"]["backed_up"], "下载去重记录不能当作备份")
        self.assertTrue(videos["d"]["backup_partial"], "下载失败仍保留文件残缺提示")

    def test_收藏夹行把布尔与统计整形好(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            conn = desktop_flows.open_db()
            try:
                store.upsert_favlist(conn, "123", "示例收藏夹", media_count=2)
                store.set_selected(conn, "123", True)
                rows = desktop_flows.favlist_rows(conn)
            finally:
                conn.close()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row["media_id"], "123")
        self.assertIs(row["selected"], True)
        self.assertIs(row["backup_enabled"], False)
        self.assertIn("present", row["counts"])


class PlanFilterTests(unittest.TestCase):
    def test_下载计划只算勾了备份的夹(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            config.save_config({"backup_root": str(directory / "备份")})
            conn = desktop_flows.open_db()
            try:
                store.upsert_favlist(conn, "123", "只守望", media_count=1)
                store.set_selected(conn, "123", True)
                store.upsert_favlist(conn, "456", "要备份", media_count=1)
                store.set_selected(conn, "456", True)
                store.set_backup_enabled(conn, "456", True)
            finally:
                conn.close()
            with patch.object(desktop_flows.backup, "plan_all", return_value={"favlists": [], "totals": {}}) as plan_all:
                desktop_flows.plan(None)
        self.assertEqual(plan_all.call_args.kwargs, {"only_backup_enabled": True})


class SaveSettingsTests(unittest.TestCase):
    def test_定时装不上要回滚两项配置(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            config.save_config({"schedule_enabled": False, "schedule_time": "03:00"})
            with patch.object(
                desktop_flows.scheduler, "sync",
                return_value={"installed": False, "enabled": False, "message": "没找到 systemd"},
            ):
                result = desktop_flows.save_settings(
                    {"schedule_enabled": True, "schedule_time": "04:00"}
                )
            self.assertTrue(result.get("schedule_failed"))
            cfg = config.load_config()
            self.assertFalse(cfg["schedule_enabled"], "复选框不能留在已启用")
            self.assertEqual(cfg["schedule_time"], "03:00", "时间也要退回保存前")

    def test_开启失败回滚时清掉残留的未启用单元(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            config.save_config({"schedule_enabled": False, "schedule_time": "03:00"})
            unit_dir = directory / "systemd" / "user"
            unit_dir.mkdir(parents=True)
            for name in (desktop_flows.scheduler.TIMER_NAME, desktop_flows.scheduler.SERVICE_NAME):
                (unit_dir / name).write_text("[Unit]\n", encoding="utf-8")
            with patch.object(
                desktop_flows.scheduler, "sync",
                return_value={"installed": True, "enabled": False, "message": "启动失败"},
            ):
                result = desktop_flows.save_settings(
                    {"schedule_enabled": True, "schedule_time": "04:00"}
                )
            self.assertTrue(result.get("schedule_failed"))
            self.assertEqual(list(unit_dir.iterdir()), [], "回滚后不能留下「单元在但没启用」的残骸")

    def test_定时装成功时保留新配置(self):
        directory = temp_dir("favsentinel-flows-")
        with patch.dict(os.environ, {"XDG_CONFIG_HOME": str(directory)}):
            config.save_config({"schedule_enabled": False, "schedule_time": "03:00"})
            with patch.object(
                desktop_flows.scheduler, "sync",
                return_value={"installed": True, "enabled": True, "active": True, "message": "已启用"},
            ):
                result = desktop_flows.save_settings(
                    {"schedule_enabled": True, "schedule_time": "04:00"}
                )
            self.assertFalse(result.get("schedule_failed"))
            cfg = config.load_config()
            self.assertTrue(cfg["schedule_enabled"])
            self.assertEqual(cfg["schedule_time"], "04:00")


if __name__ == "__main__":
    unittest.main()
