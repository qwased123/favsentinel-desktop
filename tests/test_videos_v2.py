"""桌面视频管理。只在独立配置目录中读写，网络、下载和外部打开均由替身处理。"""

import importlib.util
import os
from pathlib import Path
import unittest
from unittest.mock import patch

from favsentinel import config, store
from favsentinel.desktop_common import Page
from test_desktop import _open_window


def _seed(conn):
    for mid in ("A", "B"):
        store.upsert_favlist(conn, mid, f"收藏夹 {mid}")
        store.set_state(conn, mid, "BV1", "present")
    store.set_state(conn, "A", "BV2", "unavailable", in_favlist=True)
    store.set_state(conn, "A", "BV3", "removed")


def _buttons(widget):
    from PySide6.QtWidgets import QPushButton
    return {btn.text(): btn for btn in widget.findChildren(QPushButton)}


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "desktop extras not installed")
class VideoTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def test_welcome_only_on_empty_account(self):
        with _open_window() as (window, _):
            window.show()
            self.assertTrue(window.welcome_mark.isVisible())
            for widget in (window.video_search, window.scan_btn, window.scan_scope, window.video_count,
                           window.video_tools, window.manage_btn):
                self.assertFalse(widget.isVisible())
            self.assertEqual(window.empty_action.text(), "扫码登录 B 站")
            with patch.object(window, "_open_login") as login:
                window._filter_videos()
                window.empty_action.click()
                login.assert_called_once_with()
            window._with_db(_seed)
            window._reload_all()
            self.assertTrue(window.video_tools.isVisible())
            self.assertTrue(window.video_table.isVisible())
            self.assertFalse(window.welcome_mark.isVisible())

    def test_live_filter_count_and_removable_conditions(self):
        from PySide6.QtWidgets import QComboBox

        with _open_window(_seed) as (window, _):
            window.show()
            window._show_favlist_videos("A")
            self.assertEqual(window.quick_tabs["none"].text(), "未备份 2")
            window.quick_tabs["unavailable"].click()
            window.filter_btn.click()
            popup = self.app.activePopupWidget()
            controls = {combo.accessibleName(): combo for combo in popup.findChildren(QComboBox)}
            self.assertEqual(controls["线上状态"].currentText(), "已失效")
            controls["本地备份"].setCurrentText("已备份")
            self.assertIn("查看 0 条结果", _buttons(popup))
            controls["本地备份"].setCurrentText("未备份")
            _buttons(popup)["查看 1 条结果"].click()
            self.assertEqual([v["bvid"] for v in window._video_rows], ["BV2"])
            _buttons(window.filter_chips)["已失效  ×"].click()
            self.assertEqual(window.video_table.rowCount(), 2)
            _buttons(window.filter_chips)["清除"].click()
            self.assertEqual(window._videos_media, "A")
            self.assertFalse(window.filter_chips.isVisible())

    def test_scope_archive_undo_and_table_restore(self):
        with _open_window(_seed) as (window, _):
            window.show()
            model = window.video_table.model()
            self.assertIn("收藏夹 A", model.index(1, 0).data())
            self.assertIn("收藏夹 B", model.index(2, 0).data())
            window.video_search.setText("BV1")
            window._filter_videos()
            window._open_video_detail(window._video_rows[0])
            from PySide6.QtWidgets import QMenu
            menu = window._detail.findChild(QMenu)
            next(action for action in menu.actions() if action.text() == "归档").trigger()
            self.assertIsNone(window._detail)
            self.assertEqual([v["media_id"] for v in window._video_rows], ["B"])
            window.undo_archive.click()
            self.assertEqual(window.video_table.rowCount(), 2)
            window.archive_btn.click()
            window.archive_scope.setCurrentIndex(window.archive_scope.findData("B"))
            window.archive_scope.activated.emit(window.archive_scope.currentIndex())
            self.assertTrue(window._archive_view)
            self.assertEqual(window.video_table.rowCount(), 0)
            window.archive_scope.setCurrentIndex(0)
            window.archive_scope.activated.emit(0)
            self.assertEqual(window.video_search.text(), "")
            self.assertEqual(model.index(0, 2).data(), "已移出收藏夹")
            window.video_table.clicked.emit(model.index(0, 3))
            self.assertEqual(window.video_table.rowCount(), 0)
            window.return_current_btn.click()
            self.assertEqual(window.video_search.text(), "BV1")
            window._clear_filters()
            restored = next(v for v in window._video_rows if v["bvid"] == "BV3")
            self.assertFalse(restored["in_favlist"])

    def test_detail_actions_follow_online_and_local_status(self):
        with _open_window(_seed) as (window, directory):
            window.show()
            dest = Path(directory) / "target"
            config.save_config(dict(config.load_config(), backup_root=str(dest)))
            with patch.object(window, "_backup_one") as download, patch.object(window, "_locate_backup") as locate:
                window._open_video_by_id("A", "BV2")
                lost = _buttons(window._detail)
                self.assertNotIn("立即备份此视频", lost)
                self.assertNotIn("在 B 站打开", lost)
                lost["查找本地备份"].click()
                self.assertEqual(locate.call_args.args[0]["bvid"], "BV2")
                window._open_video_by_id("B", "BV1")
                ready = window._detail
                self.assertEqual(ready.video["destination"], str(dest / "收藏夹 B"))
                self.assertFalse(dest.exists())
                _buttons(ready)["立即备份此视频"].click()
                self.assertEqual(download.call_args.args[0]["media_id"], "B")
                self.assertFalse(download.call_args.kwargs["force"])
                window._open_video_by_id("A", "BV3")
                self.assertIn("恢复显示", _buttons(window._detail))
                self.assertNotIn("立即备份此视频", _buttons(window._detail))

    def test_verify_recheck_and_missing_media(self):
        with _open_window(_seed) as (window, directory):
            folder = Path(directory) / "old"
            folder.mkdir()
            window._with_db(lambda c: store.add_external_source(c, "A", str(folder)))

            def inventory(kind, path):
                records = [dict(bvid="BV1", path=str(path), kind=kind, source="external", media_id="A")]
                window._with_db(lambda c: store.replace_backup_files(c, str(folder), records))

            inventory("archive", folder / "record.txt")
            window._open_video_by_id("A", "BV1")
            actions = _buttons(window._detail)
            with patch.object(window, "_backup_one") as download, patch.object(window, "_check_local") as check:
                actions["重新下载"].click()
                self.assertTrue(download.call_args.kwargs["force"])
                actions["重新检查"].click()
                check.assert_called_once_with("A")
            file = folder / "BV1.mp4"
            file.write_bytes(b"video")
            inventory("merged", file)
            window._reload_videos()
            with patch("favsentinel.desktop_widgets.open_local_path", return_value=(True, "")) as opened:
                _buttons(window._detail)["打开所在目录"].click()
                opened.assert_called_once_with(str(folder))
            inventory("merged", folder / "not-present.mp4")
            window._refresh_video_detail()
            actions = _buttons(window._detail)
            self.assertIn("重新检查", actions)
            self.assertNotIn("立即备份此视频", actions)
            self.assertNotIn("打开所在目录", actions)

    def test_grid_preserves_scope_and_position(self):
        from PySide6.QtTest import QTest

        def seed(conn):
            store.upsert_favlist(conn, "A", "摄影")
            for index in range(92):
                store.set_state(conn, "A", f"BV{index}", "present")

        with _open_window(seed) as (window, _):
            window.show()
            window._on_nav(Page.VIDEOS, "A")
            table = window.video_table
            table.scrollTo(table.model().index(60, 0), table.ScrollHint.PositionAtTop)
            self.assertEqual(table.rowAt(0), 60)
            window.view_cards_btn.click()
            QTest.qWait(210)
            self.assertEqual(window._video_page, 1)
            self.assertGreater(window.video_grid_scroll.verticalScrollBar().value(), 0)
            window.view_list_btn.click()
            self.assertLessEqual(abs(table.rowAt(0) - 60), 3)
            self.assertEqual(window._videos_media, "A")
