"""备份任务的跨页范围、异步回包和单条操作。"""
from __future__ import annotations

import importlib.util
import os
import unittest
from pathlib import Path
from unittest.mock import patch

from favsentinel import config, desktop_flows as flows, store
from test_desktop import _open_window

FIRST = "BV1JhHv6sE1D"
SECOND = "BV11Z421N7qE"


def _seed(conn):
    config.save_config({"backup_root": os.environ["XDG_CONFIG_HOME"], "covers": False})
    for mid in ("1", "2"):
        store.upsert_favlist(conn, mid, f"收藏夹 {mid}")
        store.set_selected(conn, mid, True)
        for bv in (FIRST, SECOND):
            store.upsert_video(conn, bv, {"title": "第一条" if bv == FIRST else "第二条"})
            store.set_state(conn, mid, bv, "present")
        store.add_download_log(conn, mid, FIRST, False, f"第 {mid} 夹的错误")
        store.add_download_log(conn, mid, SECOND, True, "完成")


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extras not installed")
class TaskPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    def test_取消选择绝不启动_明确传入所选夹内视频(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        with _open_window(_seed) as (w, _):
            w.show()
            w._show_backup_for("1")
            self.assertTrue(w._worker.wait(5000))
            for _ in range(3):
                self.qt.processEvents()
            table = w.plan_table
            self.assertEqual(table.rowCount(), 2)
            with patch.object(w, "_start_backup") as launch:
                self.assertFalse(w.backup_start_btn.isEnabled())
                w.select_plan.click()
                self.assertEqual(w._checked, {("1", FIRST), ("1", SECOND)})
                w.select_plan.click()
                w.backup_start_btn.click()
                launch.assert_not_called()
                self.assertFalse(w._checked)
                QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton,
                                 pos=table.visualItemRect(table.item(0, 0)).center())
                self.assertEqual(len(w._checked), 1)
                w.backup_start_btn.click()
                launch.assert_called_once_with(["1"], selected=w._checked)

    def test_切夹先清空计划_失败后旧回包不能启动(self):
        with _open_window(_seed) as (w, _):
            old = flows.plan("1")
            w.backup_target.setCurrentIndex(w.backup_target.findData("1"))
            w._on_plan_ok(old)
            w._click_plan_row(0, 1)
            self.assertTrue(w.backup_start_btn.isEnabled())
            w.backup_target.setCurrentIndex(w.backup_target.findData("2"))
            self.assertEqual(w.plan_table.rowCount(), 0)
            self.assertFalse(w._checked)
            self.assertFalse(w.backup_start_btn.isEnabled())
            w._plan_failed("无法读取新目录")
            w._on_plan_ok(old)
            self.assertIsNone(w._plan_data)
            self.assertIn("无法读取新目录", w.plan_hint.text())
            with patch.object(w, "_start_backup") as launch:
                w._start_backup_from_ui()
                launch.assert_not_called()

    def test_失败记录沿用夹范围_关键字和单条重试(self):
        from PySide6.QtWidgets import QPushButton
        with _open_window(_seed) as (w, _):
            w.backup_target.setCurrentIndex(w.backup_target.findData("2"))
            w._reload_download_log()
            self.assertEqual(w.log_table.rowCount(), 2)
            w.log_failed.click()
            self.assertEqual(w.log_table.rowCount(), 1)
            self.assertIn("第 2 夹", w.log_table.item(0, 0).toolTip())
            w.log_search.setText("第二条")
            self.assertEqual(w.log_table.rowCount(), 0)
            w.log_search.setText("第一条")
            with patch.object(w, "_start_backup") as launch:
                w.log_table.cellWidget(0, 3).findChild(QPushButton).click()
                launch.assert_called_once_with(["2"], selected={("2", FIRST)})

    def test_关联预览取消不写入_确认只写指定收藏夹(self):
        from favsentinel.desktop_backup import _SourcePreview
        with _open_window(_seed) as (w, root):
            path = Path(root) / "旧文件"
            path.mkdir()
            file = path / f"[{FIRST}].mp4"
            file.write_bytes(b"original")
            for accepted in (False, True):
                w._claim_source("2", str(path))
                self.assertTrue(w._worker.wait(5000))
                self.qt.processEvents()
                preview = next(p for p in w.findChildren(_SourcePreview) if p.isVisible())
                self.assertFalse(w._with_db(store.list_external_sources))
                if accepted:
                    preview.accept()
                    self.assertTrue(w._worker.wait(5000))
                    self.qt.processEvents()
                else:
                    preview.reject()
                    self.assertFalse(w._with_db(store.list_external_sources))
            self.assertEqual([r["media_id"] for r in w._with_db(store.list_external_sources)], ["2"])
            self.assertEqual(file.read_bytes(), b"original")

    def test_进度按夹和视频定位_停止后恢复选择器(self):
        with _open_window(_seed) as (w, root):
            queue = [dict(media_id=mid, bvid=FIRST, folder=f"夹{mid}") for mid in ("1", "2")]
            w._on_backup_event(dict(queue=queue, root=root, phase="prepare", done=0, total=2))
            self.assertFalse(w.backup_target.isEnabled())
            w._on_backup_event(dict(queue[0], phase="item", path=root, done=1, total=2, ok=True))
            w._on_backup_event(dict(queue[1], phase="download", path=root, done=1, total=2, percent=50))
            self.assertEqual(w.backup_progress.value(), 75)
            self.assertIn("已完成", w.queue_table.item(0, 1).text())
            self.assertIn("正在下载", w.queue_table.item(1, 1).text())
            w._end_backup_progress(dict(stopped=True, done=1, total=2))
            self.assertEqual(w.backup_progress.value(), 50)
            self.assertTrue(w.backup_target.isEnabled())
