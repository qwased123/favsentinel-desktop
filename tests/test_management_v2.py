"""模式、扫描与通知的跨页面约束。仅使用临时库和模拟客户端。"""

import os
import tempfile
import unittest
from unittest.mock import patch

from favsentinel import config, desktop_flows as flows, jobs, store
from favsentinel.desktop_common import Page


class ManagementTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {"XDG_CONFIG_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        self.conn = flows.open_db()
        self.addCleanup(self.conn.close)
        for mid in ("1", "2"):
            store.upsert_favlist(self.conn, mid, mid)

    def modes(self):
        return [flows.folder_mode(row) for row in store.list_favlists(self.conn)]

    def test_upgrade_v3_preserves_legacy_paused_and_read_state(self):
        c = store.connect(":memory:")
        self.addCleanup(c.close)
        c.executescript("""
            CREATE TABLE favlist(media_id TEXT PRIMARY KEY, title TEXT, selected INTEGER,
                backup_enabled INTEGER, fail_count INTEGER, last_scan_at TEXT, last_ok_at TEXT);
            INSERT INTO favlist VALUES ('1','1',0,1,0,NULL,NULL), ('2','2',0,1,3,'new',NULL);
            CREATE TABLE event(id INTEGER PRIMARY KEY, seen INTEGER, to_state TEXT, at TEXT);
            INSERT INTO event(id,seen,to_state) VALUES (1,1,'removed'), (2,0,'unavailable');
            PRAGMA user_version=3;
        """)
        store.init_db(c)
        store.init_db(c)
        self.assertEqual([flows.folder_mode(row) for row in store.list_favlists(c)], ["legacy", "paused"])
        self.assertEqual([r[0] for r in c.execute("SELECT notified FROM event ORDER BY id")], [1, 0])
        self.assertEqual(store.count_unseen(c), 1)

    def test_batch_is_atomic_and_pause_requires_explicit_resume(self):
        c = self.conn
        store.set_backup_enabled(c, "2", True)
        self.assertEqual(self.modes(), ["manual", "legacy"])
        with self.assertRaises(ValueError):
            store.set_modes(c, ["1", "unknown"], "backup")
        self.assertEqual(self.modes(), ["manual", "legacy"])
        store.set_modes(c, ["1", "2"], "backup")
        for _ in range(store.FAIL_LIMIT):
            store.mark_scan_result(c, "1", False, permanent=True)
        store.mark_scan_result(c, "1", True)
        self.assertEqual(self.modes(), ["paused", "backup"])
        with patch.object(jobs.scan, "scan_all", return_value={"2": {}}), \
                patch.object(jobs, "_auto_backup") as run:
            jobs.run_scheduled({}, conn=c, client=object(), lock=False)
        self.assertEqual(run.call_args.args[2], ["2"])
        store.set_modes(c, ["1"], "watch")
        self.assertEqual(self.modes(), ["watch", "backup"])

    def test_delivery_and_reading_are_separate(self):
        c = self.conn
        store.set_modes(c, ["1"], "watch")
        store.set_state(c, "1", "BV1", "present")
        store.set_state(c, "1", "BV1", "unavailable")
        with patch.object(jobs.scan, "scan_all", return_value={"1": {}}):
            def send():
                return jobs.run_scheduled({}, conn=c, client=object(), notify_fn=lambda *_: True, lock=False)
            self.assertTrue(send()["notified"])
            self.assertEqual(store.count_unseen(c), 1)
            self.assertEqual(send()["events"], 0)
        self.assertEqual(store.count_unseen(c), 1)
        self.assertEqual(store.ack_events(c), 1)

    def test_check_local_readable_offline_reconnected(self):
        bv = "BV1xx411c7mD"
        path = config.config_dir() / "media"
        path.mkdir()
        for mid in ("1", "2"):
            store.set_state(self.conn, mid, bv, "present")
        store.add_external_source(self.conn, "1", str(path))
        (path / f"{bv}.mp4").write_bytes(b"demo")

        def status():
            flows.check_local("1")
            return [v["backup_status"] for v in flows.collect_videos(self.conn, None)]

        self.assertEqual(status(), ["backed_up", "none"])
        stamp = store.list_favlists(self.conn)[0]["inventory_at"]
        path.rename(path.with_name("offline"))
        self.assertEqual(status(), ["offline", "none"])
        self.assertEqual(store.list_favlists(self.conn)[0]["inventory_at"], stamp)
        path.with_name("offline").rename(path)
        self.assertEqual(status(), ["backed_up", "none"])
        self.assertIsNone(store.list_favlists(self.conn)[1]["inventory_at"])

    def test_only_failed_and_skipped_are_reported_and_export_is_scoped(self):
        with patch.object(flows, "authed_client", return_value=(object(), {})), \
                patch.object(flows.scan, "scan_all", return_value={
                    "1": {"invalidated": 1, "archived": 2, "departed": 2},
                    "2": {"error": "读取失败"},
                }), patch.object(flows.scan, "export_snapshot", return_value=None) as export:
            report = flows.scan_favlists({"backup_root": str(config.config_dir())}, ["1", "2", "3"])
        self.assertEqual(report["failed_ids"], ["2"])
        self.assertEqual(report["skipped"], ["3"])
        self.assertEqual((report["invalidated"], report["departed"], report["archived"]), (1, 2, 2))
        self.assertEqual([call.args[1] for call in export.call_args_list], ["1"])

    def test_stop_request_never_affects_a_later_round(self):
        store.set_modes(self.conn, ["1"], "backup")
        identifiers = []

        def fake_scan(*args, should_stop, **kwargs):
            self.assertFalse(should_stop())
            run_id = jobs.active_round()["id"]
            if identifiers:
                self.assertFalse(jobs.request_round_stop(identifiers[0]))
            identifiers.append(run_id)
            self.assertTrue(jobs.request_round_stop(run_id))
            self.assertTrue(should_stop())
            return {}

        with patch.object(jobs.scan, "scan_all", side_effect=fake_scan), \
                patch.object(jobs, "_auto_backup") as download:
            for _ in range(2):
                result = jobs.run_scheduled({"notify": False}, conn=self.conn, client=object())
                self.assertTrue(result["stopped"])
                self.assertEqual(jobs.active_round(), {})
        self.assertNotEqual(*identifiers)
        download.assert_not_called()


class ManagementWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    @staticmethod
    def seed(c):
        for mid, name in (("1", "甲"), ("2", "乙")):
            store.upsert_favlist(c, mid, name)
            store.set_state(c, mid, "BV1", "present")
            store.set_state(c, mid, "BV1", "unavailable", in_favlist=True)

    def test_unread_ack_and_detail_scope(self):
        from test_desktop import _open_window
        with _open_window(self.seed) as (w, _):
            w._on_nav(Page.CHANGES)
            w.changes_folder.setCurrentIndex(w.changes_folder.findData("1"))
            self.assertEqual(w.changes_table.rowCount(), 1)
            w._read_change(0, 1)
            self.assertEqual(w._detail.video["media_id"], "1")
            self.assertEqual(w._with_db(store.count_unseen), 1)
            w._close_detail()
            w.changes_unseen.setChecked(True)
            self.assertEqual(w.changes_table.rowCount(), 0)
            w.changes_folder.setCurrentIndex(0)
            self.assertEqual(w.changes_table.rowCount(), 1)
            w.ack_btn.click()
            self.assertEqual(w._with_db(store.count_unseen), 0)

    def test_first_scan_does_not_change_modes(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QPushButton
        from favsentinel.desktop_widgets import BiliCheckBox
        from test_desktop import _open_window
        with _open_window(self.seed) as (w, _):
            def choose():
                dialog = self.app.activeModalWidget()
                next(b for b in dialog.findChildren(BiliCheckBox) if b.accessibleName() == "扫描 乙").click()
                next(b for b in dialog.findChildren(QPushButton) if b.text().startswith("扫描选中")).click()

            with patch.object(w, "_start_scan") as scan:
                QTimer.singleShot(0, choose)
                w._select_scan()
            scan.assert_called_once_with(["2"])
            self.assertEqual([flows.folder_mode(row) for row in w._folders.values()], ["manual", "manual"])

    def test_batch_only_changes_visible_and_checked(self):
        from test_desktop import _open_window
        with _open_window(self.seed) as (w, _):
            w._manage_folders()
            w.all_folders.click()
            w.folder_search.setText("甲")
            self.assertEqual(w._selected_folders(), ["1"])
            w._change_mode(w._selected_folders(), "watch")
            self.assertEqual({k: flows.folder_mode(r) for k, r in w._folders.items()}, {"1": "watch", "2": "manual"})
            w._on_nav(Page.VIDEOS)
            self.assertIn("扫描 1 个收藏夹", w.scan_btn.text())

    def test_preview_is_not_consent_to_start_or_change_mode(self):
        from test_desktop import _open_window
        from favsentinel.desktop_shell import SheetDialog
        with _open_window(self.seed) as (w, directory):
            config.save_config(dict(config.load_config(), backup_root=directory))
            w._show_favlist_videos("1")
            plan = flows.plan("1")["favlists"]
            with patch.object(w, "_start_backup") as download, patch.object(
                SheetDialog, "exec", side_effect=[0, 1]
            ):
                w._confirm_mode(["1"], plan, {}, directory)
                self.assertEqual(flows.folder_mode(w._folders["1"]), "manual")
                w._confirm_mode(["1"], plan, {}, directory)
                self.assertEqual(flows.folder_mode(w._folders["1"]), "backup")
                self.assertEqual(flows.folder_mode(w._folders["2"]), "manual")
                self.assertFalse(config.load_config()["schedule_enabled"])
                download.assert_not_called()

    def test_retry_only_failed_folders(self):
        from test_desktop import _open_window
        from favsentinel.desktop_shell import SheetDialog
        with _open_window(self.seed) as (w, _):
            with patch.object(w, "_start_scan") as retry, patch.object(SheetDialog, "exec", return_value=1):
                w._scan_report({"favlists": 2, "errors": ["1：网络超时"], "failed_ids": ["1"], "skipped": ["3"]})
            retry.assert_called_once_with(["1"])

    def test_external_task_visible_and_stoppable_after_startup(self):
        from test_desktop import _open_window
        with _open_window(self.seed) as (w, _):
            with jobs.exclusive_run() as fh:
                progress = jobs._ScheduledProgress(fh)
                progress.report({"total": 5, "done": 2})
                w._poll_round()
                self.assertEqual(w.busy_bar.value(), 40)
                w.stop_task.click()
                self.assertTrue(progress.stopped())
                self.assertFalse(w.stop_task.isEnabled())
            w._poll_round()
            self.assertTrue(w.stop_task.isHidden())
