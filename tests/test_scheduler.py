"""常驻定时扫描的离线测试：单元文件生成、时间解析、调度汇总与通知。

不碰真实 systemd：install / remove 里的 systemctl 调用被替身记下来。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from favsentinel import api, config, jobs, notify, platform_ops, scheduler, store


class TestParseTime(unittest.TestCase):
    def test_ok(self):
        self.assertEqual(scheduler.parse_time("00:00"), (0, 0))
        self.assertEqual(scheduler.parse_time("9:5"), (9, 5))
        self.assertEqual(scheduler.parse_time("23:59"), (23, 59))
        self.assertEqual(scheduler.parse_time("0:30"), (0, 30))

    def test_bad(self):
        for bad in ("", None, "24:00", "12:60", "abc", "12", "12:3:4"):
            with self.assertRaises(scheduler.ScheduleError):
                scheduler.parse_time(bad)

    def test_format(self):
        self.assertEqual(scheduler.format_time(0, 0), "00:00")
        self.assertEqual(scheduler.format_time(9, 5), "09:05")


@unittest.skipIf(sys.platform == "win32", "systemd 单元文本仅适用于 Linux")
class TestUnitText(unittest.TestCase):
    def test_service_text(self):
        text = scheduler.service_text(backup_root="/tmp/收藏夹备份")
        self.assertIn("[Service]", text)
        self.assertIn("Type=oneshot", text)
        self.assertIn("-m favsentinel run-scheduled", text)
        self.assertIn("RequiresMountsFor=/tmp/收藏夹备份", text)
        self.assertIn("TimeoutStartSec=12h", text)
        self.assertIn("WantedBy=default.target", text)

    def test_备份根含空格和百分号也要转义(self):
        """RequiresMountsFor 原来裸拼：含空格的路径被 systemd 截断、`~` 被整条忽略。"""
        text = scheduler.service_text(backup_root="/mnt/data/我的 备份/100%")
        self.assertIn('RequiresMountsFor="/mnt/data/我的 备份/100%%"', text)

    def test_备份根里的波浪号要展开(self):
        text = scheduler.service_text(backup_root="~/备份")
        self.assertIn(f"RequiresMountsFor={Path('~/备份').expanduser()}", text)

    def test_service_text_without_backup_root(self):
        self.assertNotIn("RequiresMountsFor", scheduler.service_text())

    def test_相对备份根不写RequiresMountsFor(self):
        """systemd 只认绝对路径：相对路径那一行会被整条忽略，写了等于没写。"""
        self.assertNotIn("RequiresMountsFor", scheduler.service_text(backup_root="备份"))
        self.assertNotIn("RequiresMountsFor", scheduler.service_text(backup_root="mnt/backup"))

    def test_timer_text(self):
        text = scheduler.timer_text(0, 0)
        self.assertIn("OnCalendar=*-*-* 00:00:00", text)
        self.assertIn("Persistent=true", text)
        self.assertIn(f"Unit={scheduler.SERVICE_NAME}", text)
        self.assertIn("WantedBy=timers.target", text)
        self.assertIn("OnCalendar=*-*-* 23:30:00", scheduler.timer_text(23, 30))


class SchedulerWithTempDir(unittest.TestCase):
    """在临时目录里演一遍安装 / 卸载 / 同步。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"FAVSENTINEL_SYSTEMD_DIR": self.tmp.name}).start()
        self.calls: list[tuple] = []
        self.enabled = False
        self.active = False
        self.enable_failures = 0

        def fake_systemctl(*args):
            self.calls.append(args)
            if args[0] == "enable":
                if self.enable_failures:
                    self.enable_failures -= 1
                    return False, "启动失败"
                self.enabled = True
                self.active = True
                return True, ""
            if args[0] == "disable":
                self.enabled = False
                self.active = False
                return True, ""
            if args[0] == "start":
                self.active = True
                return True, ""
            if args[0] == "is-enabled":
                return True, "enabled" if self.enabled else "disabled"
            if args[0] == "is-active":
                return True, "active" if self.active else "inactive"
            return True, ""

        mock.patch.object(scheduler, "_systemctl", fake_systemctl).start()
        mock.patch.object(scheduler, "systemd_available", lambda: True).start()
        self.cfg = dict(config.DEFAULT_CONFIG)
        self.cfg["schedule_time"] = "00:00"
        self.cfg["backup_root"] = "/tmp/backup"

    def test_开启后改时间失败恢复原定时单元(self):
        self.cfg["schedule_enabled"] = True
        scheduler.install(self.cfg)
        self.enable_failures = 1
        with mock.patch.object(config, "save_config"), self.assertLogs("favsentinel.scheduler", level="WARNING"):
            cfg, info, failed = scheduler.apply_config(self.cfg, {"schedule_time": "09:05"})
        self.assertTrue(failed)
        self.assertIn("启动失败", info["message"])
        self.assertEqual(cfg["schedule_time"], "00:00")
        self.assertIn("00:00:00", (scheduler.unit_dir() / scheduler.TIMER_NAME).read_text(encoding="utf-8"))
        self.assertTrue(self.active)

    def test_关闭失败保留定时单元和配置(self):
        self.cfg["schedule_enabled"] = True
        scheduler.install(self.cfg)
        original = scheduler._systemctl

        def fail_disable(*args):
            return (False, "模拟关闭失败") if args[0] == "disable" else original(*args)

        with mock.patch.object(scheduler, "_systemctl", side_effect=fail_disable), \
             mock.patch.object(config, "save_config"), self.assertLogs("favsentinel.scheduler", level="WARNING"):
            cfg, info, failed = scheduler.apply_config(self.cfg, {"schedule_enabled": False})
        self.assertTrue(failed)
        self.assertIn("模拟关闭失败", info["message"])
        self.assertTrue(cfg["schedule_enabled"])
        self.assertTrue((scheduler.unit_dir() / scheduler.TIMER_NAME).exists())

    def test_写入单元失败仍恢复旧配置(self):
        with mock.patch.object(config, "save_config") as save, \
             mock.patch.object(scheduler, "sync", side_effect=PermissionError("禁止写入")):
            cfg, info, failed = scheduler.apply_config(self.cfg, {"schedule_enabled": True})
        self.assertTrue(failed)
        self.assertIn("禁止写入", info["message"])
        self.assertFalse(cfg["schedule_enabled"])
        self.assertFalse(save.call_args.args[0]["schedule_enabled"])

    def test_定时文件时间不符不展示下次生效时间(self):
        scheduler.install(self.cfg)
        base = scheduler._systemctl

        def fake_next_time(*args):
            if args[0] == "show":
                return True, "NextElapseUSecRealtime=Thu 2026-01-01 00:00:00 CST"
            return base(*args)

        with mock.patch.object(scheduler, "_systemctl", side_effect=fake_next_time):
            status = scheduler.status(dict(self.cfg, schedule_time="07:20"))
        self.assertTrue(status["time_mismatch"])
        self.assertEqual(status["next"], "")

    def test_系统无法连接不能清掉已有时间单元(self):
        scheduler.install(self.cfg)
        with mock.patch.object(scheduler, "systemd_available", return_value=False), \
             mock.patch.object(config, "save_config"), self.assertLogs("favsentinel.scheduler", level="WARNING"):
            _, _, failed = scheduler.apply_config(self.cfg, {"schedule_enabled": True, "schedule_time": "08:00"})
        self.assertTrue(failed)
        self.assertTrue((scheduler.unit_dir() / scheduler.TIMER_NAME).exists())

    def test_status_before_install(self):
        info = scheduler.status(self.cfg)
        self.assertFalse(info["installed"])
        self.assertTrue(info["available"])

    def test_status合并一次show查询(self):
        scheduler.install(self.cfg)
        self.calls.clear()
        scheduler.status(self.cfg)
        shows = [c for c in self.calls if c[0] == "show"]
        self.assertEqual(len(shows), 1, "NextElapse 与 LastTrigger 要一次 show 查完")
        self.assertIn("NextElapseUSecRealtime", shows[0])
        self.assertIn("LastTriggerUSec", shows[0])
        self.assertNotIn("--value", shows[0], "按 Key=Value 解析，不能只拿裸值")

    def test_status_第一项为空第二项有值时按key解析(self):
        scheduler.install(self.cfg)
        base = scheduler._systemctl

        def show_first_empty(*args):
            if args[0] == "show":
                return True, (
                    "NextElapseUSecRealtime=\n"
                    "LastTriggerUSec=Thu 2026-01-01 00:00:00 CST"
                )
            return base(*args)

        with mock.patch.object(scheduler, "_systemctl", side_effect=show_first_empty):
            info = scheduler.status(self.cfg)
        self.assertEqual(info["next"], "", "空的下次时间不能被上一次触发时间顶替")
        self.assertEqual(info["last"], "Thu 2026-01-01 00:00:00 CST")

    def test_install_then_status_then_remove(self):
        info = scheduler.install(self.cfg)
        self.assertIn(("daemon-reload",), self.calls)
        self.assertIn(("enable", "--now", scheduler.TIMER_NAME), self.calls)
        d = Path(self.tmp.name)
        self.assertTrue((d / scheduler.SERVICE_NAME).exists())
        timer_text = (d / scheduler.TIMER_NAME).read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 00:00:00", timer_text)
        self.assertTrue(info["installed"])

        scheduler.remove()
        self.assertFalse((d / scheduler.TIMER_NAME).exists())
        self.assertFalse((d / scheduler.SERVICE_NAME).exists())
        self.assertIn(("disable", "--now", scheduler.TIMER_NAME), self.calls)

    def test_sync_installs_when_enabled(self):
        self.cfg["schedule_enabled"] = True
        info = scheduler.sync(self.cfg)
        self.assertTrue(info["installed"])

    def test_sync_removes_when_disabled(self):
        self.cfg["schedule_enabled"] = True
        scheduler.sync(self.cfg)
        self.cfg["schedule_enabled"] = False
        info = scheduler.sync(self.cfg)
        self.assertFalse(info["installed"])

    def test_sync_reinstalls_when_time_changes(self):
        self.cfg["schedule_enabled"] = True
        scheduler.sync(self.cfg)
        self.cfg["schedule_time"] = "07:30"
        scheduler.sync(self.cfg)
        text = (Path(self.tmp.name) / scheduler.TIMER_NAME).read_text(encoding="utf-8")
        self.assertIn("OnCalendar=*-*-* 07:30:00", text)
        self.assertNotIn("00:00:00", text)

    def test_sync_reinstalls_when_executable_moves(self):
        # AppImage 挪了位置：重存设置必须把 ExecStart 改到新路径（A7 / C9）
        with mock.patch.dict(os.environ, {"APPIMAGE": "/old/收藏守望.AppImage"}), mock.patch(
            "sys.frozen", True, create=True
        ):
            self.cfg["schedule_enabled"] = True
            scheduler.sync(self.cfg)
        with mock.patch.dict(os.environ, {"APPIMAGE": "/new/收藏守望.AppImage"}), mock.patch(
            "sys.frozen", True, create=True
        ):
            scheduler.sync(self.cfg)
        text = (Path(self.tmp.name) / scheduler.SERVICE_NAME).read_text(encoding="utf-8")
        self.assertIn("/new/收藏守望.AppImage", text)
        self.assertNotIn("/old/收藏守望.AppImage", text)

    def test_sync_noop_when_settings_unchanged(self):
        self.cfg["schedule_enabled"] = True
        scheduler.sync(self.cfg)
        self.calls.clear()
        scheduler.sync(self.cfg)
        # 配置没变就不该再写单元、不重启定时器（status 的查询调用不算）
        self.assertEqual([c for c in self.calls if c[0] in ("daemon-reload", "enable")], [])

    def test_sync_noop_when_disabled_and_absent(self):
        before = list(self.calls)
        scheduler.sync(self.cfg)
        self.assertEqual(before, self.calls)

    def test_启用失败后再sync会补启用(self):
        """enable 曾失败：单元文本已经对了，以前直接返回 status，永远不再试 enable。"""
        self.cfg["schedule_enabled"] = True
        self.enable_failures = 1
        with self.assertLogs("favsentinel.scheduler", level="WARNING"):
            info = scheduler.sync(self.cfg)
        self.assertFalse(info["enabled"])
        self.assertIn("启动失败", info["message"])
        self.calls.clear()
        info = scheduler.sync(self.cfg)
        self.assertIn(("enable", "--now", scheduler.TIMER_NAME), self.calls)
        self.assertTrue(info["enabled"])

    def test_补启用成功之后不再重复启用(self):
        self.cfg["schedule_enabled"] = True
        self.enable_failures = 1
        with self.assertLogs("favsentinel.scheduler", level="WARNING"):
            scheduler.sync(self.cfg)
        scheduler.sync(self.cfg)  # 补启用成功
        self.calls.clear()
        scheduler.sync(self.cfg)
        self.assertNotIn(("enable", "--now", scheduler.TIMER_NAME), self.calls)

    def test_已启用但没在计时_状态要说清而不是已开启(self):
        self.cfg["schedule_enabled"] = True
        scheduler.sync(self.cfg)
        self.active = False  # 用户手动 systemctl stop 过
        info = scheduler.status(self.cfg)
        self.assertTrue(info["enabled"])
        self.assertFalse(info["active"])
        self.assertIn("没在计时", info["message"])

    def test_已启用但没在计时_sync会补start(self):
        self.cfg["schedule_enabled"] = True
        scheduler.sync(self.cfg)
        self.active = False
        self.calls.clear()
        info = scheduler.sync(self.cfg)
        self.assertIn(("start", scheduler.TIMER_NAME), self.calls)
        self.assertTrue(info["active"])

    def test_补start失败不能算保存成功(self):
        scheduler.install(self.cfg)
        self.active = False
        base = scheduler._systemctl

        def fail_start(*args):
            return (False, "模拟启动失败") if args[0] == "start" else base(*args)

        with mock.patch.object(scheduler, "_systemctl", side_effect=fail_start), \
             mock.patch.object(config, "save_config"), \
             self.assertLogs("favsentinel.scheduler", level="WARNING"):
            cfg, info, failed = scheduler.apply_config(self.cfg, {"schedule_enabled": True})
        self.assertTrue(failed)
        self.assertTrue(info["enabled"])
        self.assertFalse(info["active"])
        self.assertIn("模拟启动失败", info["message"])
        self.assertFalse(cfg["schedule_enabled"])

    def test_时间非法时不动现有单元(self):
        self.cfg["schedule_enabled"] = True
        self.cfg["schedule_time"] = "07:30"
        scheduler.sync(self.cfg)
        before = (Path(self.tmp.name) / scheduler.TIMER_NAME).read_text(encoding="utf-8")
        self.cfg["schedule_time"] = "25:99"
        with self.assertLogs("favsentinel.scheduler", level="WARNING"):
            info = scheduler.sync(self.cfg)
        after = (Path(self.tmp.name) / scheduler.TIMER_NAME).read_text(encoding="utf-8")
        self.assertEqual(before, after, "时间非法不能静默改写成 00:00")
        self.assertIn("时间", info["message"])
        self.assertTrue(info["time_invalid"])

    def test_时间非法且没装过也不装00点(self):
        self.cfg["schedule_enabled"] = True
        self.cfg["schedule_time"] = "abc"
        with self.assertLogs("favsentinel.scheduler", level="WARNING"):
            info = scheduler.sync(self.cfg)
        self.assertFalse((Path(self.tmp.name) / scheduler.TIMER_NAME).exists())
        self.assertIn("时间", info["message"])

    def test_status_时间非法不按原文报(self):
        self.cfg["schedule_time"] = "25:99"
        info = scheduler.status(self.cfg)
        self.assertEqual(info["time"], "")
        self.assertTrue(info["time_invalid"])
        self.assertIn("无效", info["message"])


class TestBuildNotification(unittest.TestCase):
    def test_nothing_happened(self):
        self.assertIsNone(jobs.build_notification({"changed": [], "backed_up": 0, "failed": 0}))

    def test_changes_only(self):
        summary = {
            "changed": [
                {"bvid": "BV1", "to_state": "unavailable", "title": "老歌", "favlist_title": "音乐收藏夹"},
                {"bvid": "BV2", "to_state": "removed", "title": "另一首", "favlist_title": "音乐收藏夹"},
            ],
            "backed_up": 0,
            "failed": 0,
        }
        title, body = jobs.build_notification(summary)
        self.assertIn("已失效 1 个", title)
        self.assertIn("已取消收藏 1 个", title)
        self.assertIn("老歌", body)

    def test_backup_only(self):
        title, body = jobs.build_notification({"changed": [], "backed_up": 3, "failed": 0})
        self.assertIn("新备份 3 个视频", title)
        self.assertIn("新备份 3 个视频", body)

    def test_failures(self):
        title, _ = jobs.build_notification({"changed": [], "backed_up": 0, "failed": 2})
        self.assertIn("备份失败 2 个", title)

    def test_多个收藏夹的变化按夹分组(self):
        summary = {
            "changed": [
                {"bvid": "BV1", "to_state": "unavailable", "title": "a", "favlist_title": "音乐夹"},
                {"bvid": "BV2", "to_state": "unavailable", "title": "b", "favlist_title": "学习夹"},
            ],
            "backed_up": 0,
            "failed": 0,
        }
        _, body = jobs.build_notification(summary)
        self.assertIn("音乐夹 1 个", body)
        self.assertIn("学习夹 1 个", body)

    def test_自动停用的夹会在通知里说明(self):
        title, body = jobs.build_notification(
            {"changed": [], "backed_up": 0, "failed": 0, "disabled": ["被删的夹"]}
        )
        self.assertIn("被删的夹", title + body)
        self.assertIn("暂停监控", title + body)

    def test_long_change_list_truncated(self):
        summary = {
            "changed": [
                {"bvid": f"BV{i}", "to_state": "unavailable", "title": f"t{i}", "favlist_title": "夹"}
                for i in range(9)
            ],
            "backed_up": 0,
            "failed": 0,
        }
        _, body = jobs.build_notification(summary)
        self.assertIn("还有 4 条", body)


class TestRunScheduled(unittest.TestCase):
    """跑一轮定时任务：注入替身，不联网、不下载。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.addCleanup(mock.patch.stopall)
        mock.patch.dict(os.environ, {"XDG_CONFIG_HOME": self.tmp.name}).start()
        config.ensure_dirs()
        self.conn = store.connect(config.db_path())
        self.addCleanup(self.conn.close)
        store.init_db(self.conn)
        self.cfg = dict(config.DEFAULT_CONFIG)
        self.cfg.update({"backup_root": str(Path(self.tmp.name) / "backup"), "notify": True})
        # 备份根是「已经选好、现在就在那儿」的目录：不存在是另一条告警路径，单独测
        Path(self.cfg["backup_root"]).mkdir(parents=True)
        self.notifications: list[tuple[str, str]] = []

    def _notify(self, title, body=""):
        self.notifications.append((title, body))
        return True

    def _add_favlist(self, media_id="1234567890", title="音乐收藏夹", backup=True):
        store.upsert_favlist(self.conn, media_id, title)
        store.set_selected(self.conn, media_id, True)
        store.set_backup_enabled(self.conn, media_id, backup)

    def test_兼容旧配置只备份的收藏夹(self):
        """旧配置可能存在未监控但需自动备份的收藏夹。"""
        self._add_favlist(backup=True)
        store.set_selected(self.conn, "1234567890", False)
        plan = {"totals": {"to_download": 1}, "favlists": [{"media_id": "1234567890"}]}
        with mock.patch.object(jobs.scan, "scan_all") as scan_all, \
             mock.patch.object(jobs.backup, "plan_all", return_value=plan), \
             mock.patch.object(jobs.downloader, "run_backup",
                               return_value={"done": 1, "failed": 0}) as run_backup, \
             mock.patch.object(jobs.store, "recent_events", return_value=[]):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(scan_all.call_count, 0, "仅备份不扫描")
        self.assertEqual(run_backup.call_count, 1)
        self.assertEqual(summary["backed_up"], 1)

    def test_风控中止后不按旧状态下载(self):
        self._add_favlist("1", "a")
        self._add_favlist("2", "b")
        for stats in ({"aborted": "risk"}, {"aborted": "risk", "error": "被风控"}):
            with self.subTest(stats=stats), \
                 mock.patch.object(jobs.scan, "scan_all", return_value={"1": stats}), \
                 mock.patch.object(jobs.backup, "plan_all") as plan, \
                 mock.patch.object(jobs.downloader, "run_backup") as download:
                summary = jobs.run_scheduled(
                    self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
                )
                plan.assert_not_called()
                download.assert_not_called()
                self.assertEqual(summary["aborted"], "risk")
                self.assertEqual(summary["scan_failed"], 1)
                self.assertEqual(summary["scan_skipped"], 1)
                self.assertIn("风控", self.notifications[-1][1])
                self.assertIn("中止", jobs.read_last_run()["message"])

    def test_登录预检遭风控不再扫描或下载(self):
        self._add_favlist()
        client = mock.Mock()
        client.nav.side_effect = api.ApiError("被风控", code=412, retryable=False)
        with mock.patch.object(config, "load_credentials", return_value={"cookies": {"test": "x"}}), \
             mock.patch.object(jobs.api, "Client", return_value=client), \
             mock.patch.object(jobs.scan, "scan_all") as scan_all, \
             mock.patch.object(jobs.backup, "plan_all") as plan:
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, notify_fn=self._notify, lock=False
            )
        scan_all.assert_not_called()
        plan.assert_not_called()
        self.assertEqual(summary["aborted"], "risk")
        self.assertEqual(summary["scanned"], 0)
        self.assertEqual(summary["scan_skipped"], 1)
        self.assertFalse(summary.get("login_required"))

    def test_跳过扫描失败的夹但保留只备份的夹(self):
        for mid in ("1", "2", "3"):
            self._add_favlist(mid, mid)
            store.set_state(self.conn, mid, "BV1JhHv6sE1D", "present")
        store.set_selected(self.conn, "3", False)
        scans = {"1": {"error": "网络错误"}, "2": {"counts": {}}}
        with mock.patch.object(jobs.scan, "scan_all", return_value=scans), \
             mock.patch.object(jobs.downloader, "run_backup", return_value={"done": 2}) as run:
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(set(run.call_args.kwargs["plan"]), {"2", "3"})
        self.assertEqual(set(run.call_args.kwargs["media_ids"]), {"2", "3"})
        self.assertEqual(summary["scan_failed"], 1)
        self.assertEqual(summary["backed_up"], 2)
        self.assertFalse(summary.get("aborted"))

    def test_磁盘不足中途停止要进通知和结果(self):
        self._add_favlist()
        plan = {"totals": {"to_download": 10}, "favlists": [{"media_id": "1234567890"}]}
        res = {"done": 1, "failed": 0, "ok": False, "stopped": True, "stop_reason": "磁盘空间不足"}
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {}}), \
             mock.patch.object(jobs.backup, "plan_all", return_value=plan), \
             mock.patch.object(jobs.downloader, "run_backup", return_value=res):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertTrue(summary["stopped"])
        self.assertEqual(summary["stop_reason"], "磁盘空间不足")
        self.assertIn("计划 10 个，成功 1 个", jobs.read_last_run()["message"])
        self.assertIn("磁盘空间不足", self.notifications[0][1])

    def test_盘点异常仍写结果并通知变化和故障(self):
        self._add_favlist()
        for state in ("present", "removed"):
            store.set_state(self.conn, "1234567890", "BV1JhHv6sE1D", state)
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {}}), \
             mock.patch.object(jobs.backup, "plan_all", side_effect=OSError("读取目录失败")), \
             mock.patch.object(jobs.downloader, "run_backup") as run, \
             self.assertLogs("favsentinel.jobs", level="ERROR"):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        run.assert_not_called()
        self.assertIn("读取目录失败", jobs.read_last_run()["message"])
        self.assertIn("盘点失败", summary["backup_error"])
        self.assertEqual(summary["events"], 1)
        title, body = self.notifications[0]
        self.assertIn("已取消收藏", title)
        self.assertIn("盘点失败", body)
        self.assertIn("BV1JhHv6sE1D", body)
        self.assertEqual(store.count_unseen(self.conn), 1)
        self.assertEqual(store.count_unnotified(self.conn, ("removed",)), 0)

    def test_导出快照失败不影响整轮(self):
        """`.favsentinel/` 只是只读产物：写不进去不该让变化不通知、last_run 不写。"""
        self._add_favlist()
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}), \
             mock.patch.object(jobs.scan, "export_all", side_effect=OSError("只读文件系统")), \
             mock.patch.object(jobs.store, "recent_events", return_value=[]), \
             mock.patch.object(jobs.backup, "plan_all", return_value={"totals": {"to_download": 0}}):
            with self.assertLogs("favsentinel.jobs", level="WARNING"):
                summary = jobs.run_scheduled(
                    self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
                )
        self.assertEqual(summary["scanned"], 1)
        self.assertTrue(summary["message"].startswith("完成"))
        self.assertEqual(jobs.read_last_run()["finished"], summary["finished"])

    def test_恢复事件不再每轮误报变化条数(self):
        self._add_favlist()
        store.upsert_video(self.conn, "BV1JhHv6sE1D", {"title": "恢复的视频"})
        store.set_state(self.conn, "1234567890", "BV1JhHv6sE1D", "present")
        store.set_state(self.conn, "1234567890", "BV1JhHv6sE1D", "unavailable")
        store.ack_events(self.conn)
        store.set_state(self.conn, "1234567890", "BV1JhHv6sE1D", "present")  # 恢复事件，不该通知
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}), \
             mock.patch.object(jobs.backup, "plan_all", return_value={"totals": {"to_download": 0}}):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(summary["events"], 0, "present 恢复事件不能永久占着未读数")
        self.assertEqual(summary["changed"], [], "恢复不是要通知的失效变化")
        self.assertEqual(self.notifications, [])

    def test_只标记实际通知过的那批(self):
        """单轮变化超过 200 条时不能全量 ack：没进通知的下一轮还要提醒。"""
        self._add_favlist()
        events = [
            {"id": 1000 + i, "bvid": f"BV{i}", "to_state": "unavailable",
             "title": f"老歌{i}", "favlist_title": "音乐收藏夹", "seen": 0}
            for i in range(200)
        ]
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}), \
             mock.patch.object(jobs.store, "recent_events", return_value=events), \
             mock.patch.object(jobs.store, "count_unnotified", return_value=300), \
             mock.patch.object(jobs.store, "mark_notified", return_value=200) as ack, \
             mock.patch.object(jobs.backup, "plan_all", return_value={"totals": {"to_download": 0}}):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(summary["events"], 300)
        self.assertEqual(len(summary["changed"]), 200)
        self.assertEqual(ack.call_args.args[1], [e["id"] for e in events])
        self.assertIn("变化 300 条", summary["message"])
        self.assertIn("下一轮再提醒", self.notifications[0][1])

    def test_no_selected_favlist(self):
        summary = jobs.run_scheduled(
            self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
        )
        self.assertIn("没有需要定时处理", summary["message"])
        self.assertEqual(self.notifications, [])

    def test_scan_backup_and_notify(self):
        self._add_favlist()
        events = [
            {"id": 1, "bvid": "BV1", "to_state": "unavailable", "title": "老歌", "favlist_title": "音乐收藏夹", "seen": 0}
        ]
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}) as scan_all, \
             mock.patch.object(jobs.store, "recent_events", return_value=events), \
             mock.patch.object(jobs.store, "mark_notified", return_value=1) as ack, \
             mock.patch.object(jobs.backup, "plan_all",
                               return_value={"totals": {"to_download": 2},
                                             "favlists": [{"media_id": "1234567890"}]}), \
             mock.patch.object(jobs.downloader, "run_backup", return_value={"done": 2, "failed": 0}) as run_backup:
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(scan_all.call_count, 1)
        self.assertEqual(summary["backed_up"], 2)
        self.assertEqual(len(summary["changed"]), 1)
        self.assertTrue(summary["notified"])
        self.assertEqual(ack.call_count, 1)
        # 这一轮已经盘过目录，下载器要复用这份计划，不能再扫一遍
        self.assertEqual(run_backup.call_args.kwargs["plan"], {"1234567890": {"media_id": "1234567890"}})
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("已失效", self.notifications[0][0])

    def test_连续读不到的夹会被停用并通知(self):
        self._add_favlist()
        self._add_favlist("1234567891", "好的夹", backup=False)

        class Bad:
            def fav_medias(self, media_id):
                if str(media_id) == "1234567890":
                    raise api.ApiError("收藏夹不存在", code=-400, retryable=False)
                return {"id": media_id, "title": "好的夹"}, []

            def fav_ids(self, media_id):
                return []

        for _ in range(3):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=Bad(), notify_fn=self._notify, lock=False
            )
        row = self.conn.execute(
            "SELECT selected, fail_count FROM favlist WHERE media_id='1234567890'"
        ).fetchone()
        self.assertEqual((row["selected"], row["fail_count"]), (0, 3))
        self.assertIn("暂停监控", summary["message"])
        self.assertEqual(len(self.notifications), 1)
        self.assertIn("暂停监控", self.notifications[0][0] + self.notifications[0][1])
        # 停用之后不再扫这个夹，也就不该每轮重复报
        jobs.run_scheduled(self.cfg, conn=self.conn, client=Bad(), notify_fn=self._notify, lock=False)
        self.assertEqual(len(self.notifications), 1)

    def test_整轮扫描全失败要报出来(self):
        """没网/登录失效时每个夹都失败：不能只打「完成」，得让人看见（cli 也据此退非零）。"""
        self._add_favlist()
        self._add_favlist("1234567891", "另一个夹", backup=False)

        class Dead:
            def fav_medias(self, media_id):
                raise api.ApiError("网络错误", code=-1)

        summary = jobs.run_scheduled(
            self.cfg, conn=self.conn, client=Dead(), notify_fn=self._notify, lock=False
        )
        self.assertEqual(summary["scan_failed"], 2)
        self.assertIn("扫描全失败", summary["message"])
        self.assertTrue(self.notifications, "全失败必须通知，不能静默")

    def test_没登录要标记出来_让_cli_退非零(self):
        self._add_favlist(backup=False)
        self.cfg["backup_root"] = ""
        summary = jobs.run_scheduled(
            self.cfg, conn=self.conn, client=None, notify_fn=self._notify, lock=False
        )
        self.assertTrue(summary.get("login_required"))

    def test_登录过期整轮中止并通知(self):
        """cookie 还在但已失效：nav 明确说没登录，这轮不能拿过期 cookie 继续扫。"""
        self._add_favlist(backup=False)

        class Expired:
            def nav(self):
                return {"is_login": False}

            def fav_medias(self, *_args):
                raise AssertionError("登录过期不该继续扫")

        with mock.patch.object(config, "load_credentials", return_value={"cookies": {"SESSDATA": "x"}}), \
             mock.patch.object(jobs.api, "Client", return_value=Expired()):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, notify_fn=self._notify, lock=False
            )
        self.assertTrue(summary.get("login_required"))
        self.assertIn("登录已过期", summary["message"])
        self.assertEqual(summary["scanned"], 0)
        self.assertTrue(self.notifications, "登录过期必须让人看见")

    def test_登录检查遇到网络错误不误判(self):
        self._add_favlist(backup=False)

        class Flaky:
            def nav(self):
                raise api.ApiError("网络错误", code=-1)

        with mock.patch.object(config, "load_credentials", return_value={"cookies": {"SESSDATA": "x"}}), \
             mock.patch.object(jobs.api, "Client", return_value=Flaky()), \
             mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}):
            with self.assertLogs("favsentinel.jobs", level="WARNING"):
                summary = jobs.run_scheduled(
                    self.cfg, conn=self.conn, notify_fn=self._notify, lock=False
                )
        self.assertFalse(summary.get("login_required"))
        self.assertIn("网络错误", summary.get("login_check_error") or "")
        self.assertEqual(summary["scanned"], 1)

    def test_备份来源读不到要进报告和通知(self):
        self._add_favlist(backup=True)
        self.cfg["backup_root"] = str(Path(self.tmp.name) / "拔掉的盘")
        with mock.patch.object(jobs.scan, "scan_all", return_value={"1234567890": {"counts": {}}}), \
             mock.patch.object(jobs.store, "recent_events", return_value=[]):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(summary.get("source_unreadable"), 1)
        self.assertIn("读不到", summary["message"])
        self.assertTrue(self.notifications, "盘没挂必须通知，不能静默当正常")

    def test_missing_events_not_notified(self):
        self._add_favlist()
        events = [
            {"id": 2, "bvid": "BV9", "to_state": "missing", "title": "待核实", "favlist_title": "夹", "seen": 0}
        ]
        with mock.patch.object(jobs.scan, "scan_all", return_value={}), \
             mock.patch.object(jobs.store, "recent_events", return_value=events), \
             mock.patch.object(jobs.backup, "plan_all", return_value={"totals": {"to_download": 0}}):
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(summary["changed"], [])
        self.assertEqual(self.notifications, [])
        self.assertFalse(summary["notified"])

    def test_notify_disabled(self):
        self._add_favlist()
        self.cfg["notify"] = False
        events = [
            {"id": 3, "bvid": "BV1", "to_state": "removed", "title": "x", "favlist_title": "夹", "seen": 0}
        ]
        with mock.patch.object(jobs.scan, "scan_all", return_value={}), \
             mock.patch.object(jobs.store, "recent_events", return_value=events), \
             mock.patch.object(jobs.backup, "plan_all", return_value={"totals": {"to_download": 0}}), \
             mock.patch.object(jobs.store, "mark_notified", return_value=0) as ack:
            summary = jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False
            )
        self.assertEqual(self.notifications, [])
        self.assertFalse(summary["notified"])
        self.assertEqual(ack.call_count, 0)

    def test_auto_backup_off(self):
        self._add_favlist()
        with mock.patch.object(jobs.scan, "scan_all", return_value={}), \
             mock.patch.object(jobs.store, "recent_events", return_value=[]), \
             mock.patch.object(jobs.downloader, "run_backup") as run_backup:
            jobs.run_scheduled(
                self.cfg, conn=self.conn, client=object(), notify_fn=self._notify,
                auto_backup=False, lock=False,
            )
        self.assertEqual(run_backup.call_count, 0)

    def test_lock_blocks_second_run(self):
        self._add_favlist()
        with jobs.exclusive_run():
            with self.assertRaises(jobs.AlreadyRunning):
                jobs.run_scheduled(self.cfg, conn=self.conn, client=object(), notify_fn=self._notify)

    def test_last_run_written(self):
        jobs.run_scheduled(self.cfg, conn=self.conn, client=object(), notify_fn=self._notify, lock=False)
        data = json.loads(jobs.last_run_path().read_text(encoding="utf-8"))
        self.assertIn("finished", data)
        self.assertIn("message", data)
        self.assertEqual(jobs.read_last_run()["message"], data["message"])


class TestNotify(unittest.TestCase):
    def test_no_notify_send(self):
        with mock.patch.object(notify, "available", return_value=None):
            self.assertFalse(notify.send("标题", "正文"))

    def test_no_graphical_session(self):
        with mock.patch.object(notify, "available", return_value="/usr/bin/notify-send"), \
             mock.patch.object(notify, "has_session", return_value=False):
            self.assertFalse(notify.send("标题", "正文"))

    def test_send_calls_notify_send(self):
        with mock.patch.object(platform_ops, "IS_WINDOWS", False), \
             mock.patch.object(notify, "available", return_value="/usr/bin/notify-send"), \
             mock.patch.object(notify, "has_session", return_value=True), \
             mock.patch.object(notify.subprocess, "run") as run:
            run.return_value.returncode = 0  # 真的发成功了
            self.assertTrue(notify.send("标题", "正文"))
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], "/usr/bin/notify-send")
        self.assertIn("标题", argv)


if __name__ == "__main__":
    unittest.main()
