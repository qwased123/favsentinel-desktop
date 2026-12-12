"""设置与扫码交互。只用临时配置，系统服务、下载和登录请求均由替身处理。"""

import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import Mock, patch

from favsentinel import config, desktop_flows as flows, scheduler, store
from favsentinel.desktop_common import Page
from test_desktop import _open_window


def _run_inline(kind, job, message, *, on_ok, **kwargs):
    on_ok(job(Mock(), Mock()))
    return True


def _seed(conn):
    for mid, name in (("1", "仅查看"), ("2", "保存"), ("3", "旧备份"), ("4", "已暂停")):
        store.upsert_favlist(conn, mid, name)
    store.set_modes(conn, ["1"], "watch")
    store.set_modes(conn, ["2", "4"], "backup")
    store.set_backup_enabled(conn, "3", True)
    conn.execute("UPDATE favlist SET selected=0, monitor_paused=1 WHERE media_id='4'")
    conn.commit()


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extras not installed")
class SettingsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_tab_order_and_discard_guard(self):
        from PySide6.QtWidgets import QMessageBox

        with _open_window() as (window, _):
            window._show_settings()
            tabs = window.settings_tabs
            self.assertEqual([tabs.tabText(i) for i in range(tabs.count())], ["备份与存储", "定时与通知", "通用"])
            window.extra_edit.setText("--verbose")
            with patch.object(QMessageBox, "exec"):
                tabs.setCurrentIndex(1)
                self.assertEqual(tabs.currentIndex(), 0)
                window._on_nav(Page.VIDEOS)
                self.assertEqual(window.stack.currentIndex(), Page.SETTINGS)
                self.assertFalse(window.close())
            window._load_settings()
            self.assertEqual(window.extra_edit.text(), "")

    def test_immediate_settings_skip_storage_and_rollback_on_io_failure(self):
        from PySide6.QtWidgets import QMessageBox

        with _open_window() as (window, _):
            window.extra_edit.setText("--verbose")
            window.verify_spin.setText("0")
            window._save_budget()
            self.assertEqual(config.load_config()["verify_budget"], 0)
            self.assertEqual(config.load_config()["extra_ytdlp_args"], "")
            with patch.object(config, "save_config", side_effect=PermissionError("只读")), \
                    patch.object(QMessageBox, "warning") as warn:
                window.covers_switch.toggle()
                window.notify_box.toggle()
                self.assertEqual(warn.call_count, 2)
                self.assertTrue(window.covers_switch.isChecked())
                self.assertTrue(window._cover_store.enabled)
                self.assertTrue(window.notify_box.isChecked())
                self.assertEqual(window.extra_edit.text(), "--verbose")

    def test_storage_save_does_not_apply_timer_or_save_stale_switches(self):
        with _open_window() as (window, _):
            window.rate_edit.setText("5M")
            config.save_config(dict(config.load_config(), notify=False, auto_backup=False))
            with patch.object(window, "_start_task", side_effect=_run_inline), \
                    patch.object(scheduler, "sync") as sync:
                window._save_settings()
            cfg = config.load_config()
            sync.assert_not_called()
            self.assertFalse(cfg["auto_backup"])
            self.assertFalse(cfg["notify"])
            self.assertEqual(cfg["rate_limit"], "5M")

    def test_ensure_root_continues_only_after_a_saved_choice(self):
        from PySide6.QtWidgets import QFileDialog, QMessageBox

        with _open_window() as (window, directory):
            callback = Mock()
            chosen = str(Path(directory) / "新位置")
            with patch.object(QFileDialog, "getExistingDirectory", side_effect=["", chosen, chosen]) as picker:
                window._ensure_backup_root(callback)
                with patch.object(config, "save_config", side_effect=PermissionError("只读")), \
                        patch.object(QMessageBox, "warning"):
                    window._ensure_backup_root(callback)
                callback.assert_not_called()
                window._ensure_backup_root(callback)
                callback.assert_called_once_with()
                self.assertEqual(config.load_config()["backup_root"], chosen)
                window._ensure_backup_root(callback)
                self.assertEqual(picker.call_count, 3)
                self.assertEqual(callback.call_count, 2)

    def test_old_directories_can_be_kept_as_read_only_sources(self):
        from PySide6.QtWidgets import QMessageBox

        with _open_window(_seed) as (window, directory):
            root = Path(directory) / "旧位置"
            (root / "保存").mkdir(parents=True)
            config.save_config({"backup_root": str(root)})

            def assign(conn):
                conn.execute("UPDATE favlist SET own_dir='保存' WHERE media_id='2'")
                conn.commit()

            window._with_db(assign)
            window._load_settings()
            window.root_edit.setText(str(Path(directory) / "新位置"))
            with patch.object(window, "_start_task", side_effect=_run_inline), \
                    patch.object(QMessageBox, "question", return_value=QMessageBox.StandardButton.Yes):
                window._save_settings()
            sources = window._with_db(store.list_external_sources)
            self.assertEqual([(s["media_id"], s["path"]) for s in sources], [("2", str(root / "保存"))])

    def test_timer_saved_immediately_and_rejected_changes_revert(self):
        from PySide6.QtCore import QTime
        from PySide6.QtWidgets import QMessageBox

        with _open_window() as (window, _):
            window._show_settings(1)
            with patch.object(window, "_start_task", side_effect=_run_inline), \
                    patch.object(scheduler, "sync", return_value={"message": "系统不可用"}) as sync, \
                    patch.object(QMessageBox, "warning") as warn:
                window.schedule_time.setTime(QTime(9, 5))
                self.assertEqual(config.load_config()["schedule_time"], "09:05")
                sync.assert_not_called()
                window.schedule_box.toggle()
                warn.assert_called_once()
                self.assertFalse(window.schedule_box.isChecked())
                self.assertNotIn("已生效", window.schedule_status_label.text())
                sync.return_value = {"installed": True, "enabled": True, "active": True, "next": "明天 09:05"}
                window.schedule_box.toggle()
                self.assertTrue(window.schedule_box.isChecked())
                self.assertIn("明天 09:05", window.schedule_status_label.text())

    def test_legacy_pause_requires_explicit_consent(self):
        from PySide6.QtWidgets import QMessageBox

        with _open_window(_seed) as (window, directory):
            config.save_config({"auto_backup": False, "backup_root": directory})
            window._load_settings()
            callback = Mock()
            with patch.object(QMessageBox, "question", side_effect=[
                QMessageBox.StandardButton.Cancel, QMessageBox.StandardButton.Yes,
            ]) as ask:
                window._enable_auto_backup(callback)
                callback.assert_not_called()
                self.assertFalse(config.load_config()["auto_backup"])
                self.assertIn("旧备份", ask.call_args.args[2])
                window._enable_auto_backup(callback)
                callback.assert_called_once_with()
                self.assertTrue(config.load_config()["auto_backup"])

    def test_run_uses_current_scope_and_scan_only_never_downloads(self):
        from favsentinel.desktop_settings import RunDialog

        with _open_window(_seed) as (window, _):
            window._show_settings(1)
            monitored, targets = window._execution_scope()
            self.assertCountEqual(monitored, ["仅查看", "保存"])
            self.assertCountEqual(targets, ["保存", "旧备份（仅备份）"])
            with patch.object(RunDialog, "exec", side_effect=[0, RunDialog.SCAN, RunDialog.BACKUP]), \
                    patch.object(window, "_start_scan") as scan, \
                    patch.object(window, "_ensure_backup_root") as root:
                window._run_scheduled()
                scan.assert_not_called()
                window._run_scheduled()
                scan.assert_called_once_with()
                root.assert_not_called()
                window._run_scheduled()
                root.assert_called_once_with(window._start_scheduled)

    def test_failed_scope_read_cannot_launch_old_scope(self):
        from PySide6.QtWidgets import QMessageBox
        from favsentinel.desktop_settings import RunDialog

        with _open_window(_seed) as (window, _), patch.object(window, "_with_db", side_effect=OSError("只读")), \
                patch.object(QMessageBox, "warning") as warning, patch.object(RunDialog, "exec") as confirm:
            window._run_scheduled()
            warning.assert_called_once()
            confirm.assert_not_called()

    def test_disabled_configuration_can_turn_off_a_stray_system_timer(self):
        with _open_window() as (window, _), patch.object(window, "_start_task", side_effect=_run_inline), \
                patch.object(scheduler, "sync", return_value={"installed": False}) as sync:
            window._load_schedule({"installed": True, "active": True, "enabled": True})
            self.assertFalse(window.repair_btn.isHidden())
            window.repair_btn.click()
            sync.assert_called_once()
            self.assertFalse(sync.call_args.args[0]["schedule_enabled"])
            self.assertTrue(window.repair_btn.isHidden())

    def test_stop_and_events_forwarded_through_the_scheduled_flow(self):
        with _open_window() as (window, _), patch.object(window, "_start_task") as start, \
                patch.object(flows, "authed_client", return_value=(Mock(), {})), \
                patch.object(flows.jobs, "run_scheduled") as execute:
            window._start_scheduled()
            self.assertTrue(start.call_args.kwargs["stoppable"])
            stop, worker = Mock(), Mock()
            start.call_args.args[1](worker, stop)
            self.assertIs(execute.call_args.kwargs["should_stop"], stop.is_set)
            self.assertIs(execute.call_args.kwargs["on_event"], worker.evented.emit)

    def test_login_requests_code_only_when_opened_and_expired_code_can_refresh(self):
        from PySide6.QtCore import QTimer
        from favsentinel.desktop_shell import LoginDialog

        with patch.object(LoginDialog, "_run_task") as request:
            dialog = LoginDialog()
            request.assert_not_called()
            QTimer.singleShot(0, dialog.reject)
            dialog.exec()
            request.assert_called_once()
            self.assertTrue(dialog._closed)
            dialog = LoginDialog()
            dialog._key = "offline"
            dialog._timer.start()
            dialog._on_polled({"code": 86038}, "offline")
            self.assertFalse(dialog._timer.isActive())
            self.assertIn("过期", dialog.image_label.text())
            dialog.get_btn.click()
            self.assertEqual(request.call_count, 2)
            dialog.reject()
