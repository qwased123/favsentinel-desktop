"""Desktop lifecycle and frozen paths; no real network or user configuration."""
import contextlib
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from favsentinel import backup, config, downloader, jobs, platform_ops, scan, scheduler, store
from favsentinel.desktop_common import Page


class FrozenTests(unittest.TestCase):
    def test_appimage_timer_uses_persistent_outer_file(self):
        with patch('sys.frozen', True, create=True), patch.dict(os.environ, {'APPIMAGE': '/data/My App/收藏守望.AppImage'}):
            self.assertEqual(scheduler._exec_start(), ['/data/My App/收藏守望.AppImage', 'run-scheduled'])
            text = scheduler.service_text()
            self.assertIn('ExecStart="/data/My App/收藏守望.AppImage" run-scheduled', text)
            self.assertNotIn('Environment=PYTHONPATH=', text)

    @unittest.skipIf(sys.platform == "win32", "xdg-open + LD_LIBRARY_PATH 仅适用于 Linux")
    def test_frozen_open_url_uses_host_env(self):
        from favsentinel import desktop_widgets

        calls = []
        with patch('sys.frozen', True, create=True), \
             patch.dict(os.environ, {'LD_LIBRARY_PATH': '/tmp/bundle', 'LD_LIBRARY_PATH_ORIG': '/usr/lib'}), \
             patch.object(desktop_widgets.shutil, 'which', return_value='/usr/bin/xdg-open'), \
             patch.object(desktop_widgets.subprocess, 'Popen', side_effect=lambda *a, **k: calls.append(k)):
            self.assertTrue(desktop_widgets.open_url('https://www.bilibili.com/video/BV1'))
        self.assertEqual(calls[0]['env']['LD_LIBRARY_PATH'], '/usr/lib')

    def test_frozen_tools_do_not_execute_application_as_python(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / 'tools').mkdir()
            ytdlp_name = platform_ops.bundled_tool_name('yt-dlp')
            ffmpeg_name = platform_ops.bundled_tool_name('ffmpeg')
            for tool in (ytdlp_name, ffmpeg_name):
                (root / 'tools' / tool).touch()
            with patch('sys.frozen', True, create=True), patch('sys.executable', str(root / 'favsentinel')), patch.object(downloader.shutil, 'which', return_value=None):
                self.assertEqual(downloader.find_ytdlp(), [str(root / 'tools' / ytdlp_name)])
                cmd = downloader.build_base_cmd({}, root / 'cookie')
                self.assertEqual(cmd[cmd.index('--ffmpeg-location') + 1], str(root / 'tools' / ffmpeg_name))
                (root / 'tools' / ytdlp_name).unlink()
                with self.assertRaises(downloader.DownloadError):
                    downloader.find_ytdlp()


@contextlib.contextmanager
def _open_window(seed=None):
    """临时配置目录里开一个 MainWindow；seed(conn) 用来塞数据。"""
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    from favsentinel.desktop import MainWindow

    with tempfile.TemporaryDirectory() as raw_dir:
        directory = str(Path(raw_dir).resolve())
        with patch.dict(
            os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_CACHE_HOME': os.path.join(directory, 'cache')}
        ):
            config.ensure_dirs()
            conn = store.connect(config.db_path())
            store.init_db(conn)
            try:
                if seed is not None:
                    seed(conn)
            finally:
                conn.close()
            window = MainWindow()
            try:
                yield window, directory
            finally:
                window.close()
                window.deleteLater()
                QApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
                QApplication.processEvents()

@unittest.skipUnless(__import__('importlib.util', fromlist=['find_spec']).find_spec('PySide6'), 'desktop extras not installed')

class VerifyBudgetTests(unittest.TestCase):
    """核实上限只有一条取值口径：0 就是 0，缺失才是默认值。"""

    def test_missing_or_none_falls_back_to_default(self):
        self.assertEqual(config.verify_budget({}), 60)
        self.assertEqual(config.verify_budget({'verify_budget': None}), 60)
        self.assertEqual(config.verify_budget(None), 60)
        self.assertEqual(config.verify_budget({'verify_budget': '脏值'}), 60)

    def test_zero_survives_to_the_pipeline(self):
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'XDG_CONFIG_HOME': directory}):
            config.ensure_dirs()
            conn = store.connect(config.db_path())
            store.init_db(conn)
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)
            conn.close()
            seen = {}

            def fake_scan_all(conn, client, **kwargs):
                seen.update(kwargs)
                return {}

            cfg = dict(config.DEFAULT_CONFIG)
            cfg.update({'verify_budget': 0, 'backup_root': '', 'auto_backup': False, 'notify': False})
            with patch.object(scan, 'scan_all', side_effect=fake_scan_all):
                jobs.run_scheduled(cfg, client=object(), lock=False)
            self.assertEqual(seen.get('verify_budget'), 0, '设成 0 不许在管线里被换成 60')

    def test_upper_bound_is_clamped(self):
        self.assertEqual(config.verify_budget({'verify_budget': 99999}), 1000)
        self.assertEqual(config.verify_budget({'verify_budget': -5}), 0)


class DesktopTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    def test_启动直接显示图文列表_只读本地封面(self):
        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)
            store.upsert_video(conn, 'BV1xx411c7mD', {'title': '示例视频', 'cover_url': 'https://example.invalid/a.jpg'})
            store.set_state(conn, '123', 'BV1xx411c7mD', 'present')

        from PySide6.QtTest import QTest
        with patch('favsentinel.desktop.CoverStore.request') as request, _open_window(seed) as (window, _directory):
            window.show()
            QTest.qWait(200)
            self.assertEqual(window.stack.currentIndex(), Page.VIDEOS)
            self.assertTrue(window.video_table.isVisible())
            self.assertEqual(window.video_table.rowCount(), 1)
            self.assertIn("BV1xx411c7mD", window.video_table.thumbs)
            self.assertEqual(window._video_cards, {})
            request.assert_not_called()
            request.return_value = None
            window.nav_buttons[Page.VIDEOS].click()
            QTest.qWait(100)
            request.assert_called_once_with('BV1xx411c7mD', 'https://example.invalid/a.jpg')
            self.assertEqual([v['bvid'] for v in window._videos], ['BV1xx411c7mD'])

    def test_刷新和扫描后直接更新收藏夹列表(self):
        from favsentinel import desktop_flows

        with _open_window() as (window, _directory):
            window._manage_folders()
            self.assertEqual(window.folder_stack.currentIndex(), 1)
            with patch.object(desktop_flows, 'collect_videos') as collect:
                window._with_db(lambda c: store.upsert_favlist(c, '123', '新夹'))
                window._reload_all()
                self.assertEqual(window.folder_stack.currentIndex(), 0)
                self.assertEqual(list(window._folder_checks), ['123'])
                window._with_db(lambda c: store.set_state(c, '123', 'BV1', 'present'))
                window._scan_done({'favlists': 1})
                self.assertIn("1 个视频", window.folder_table.item(0, 1).toolTip())
                collect.assert_not_called()
            window._show_favlist_videos('123')
            self.assertEqual(window._videos_media, '123')
            self.assertEqual([v['bvid'] for v in window._videos], ['BV1'])

    def test_跨夹同一视频点击和右键使用实际卡片所属收藏夹(self):
        from PySide6.QtCore import QPoint

        def seed(conn):
            store.upsert_video(conn, 'BV1', {'title': '同一视频'})
            for mid in ('A', 'B'):
                store.upsert_favlist(conn, mid, mid)
                store.set_state(conn, mid, 'BV1', 'present')

        with _open_window(seed) as (window, _directory), \
             patch.object(window, '_open_video_detail') as detail, \
             patch.object(window, '_video_context_menu') as menu:
            window.view_cards_btn.click()
            card = window._video_cards['BV1'][1]
            card.cover.clicked.emit()
            card.context_requested.emit('BV1', QPoint())
            self.assertEqual(detail.call_args.args[0]['media_id'], 'B')
            self.assertEqual(menu.call_args.args[0]['media_id'], 'B')
            # 列表仍是同一 BV 和标题，切夹也必须换掉卡片绑定的数据。
            for mid in ('B', 'A'):
                window._show_favlist_videos(mid)
                window._video_cards['BV1'][0].cover.clicked.emit()
                self.assertEqual(detail.call_args.args[0]['media_id'], mid)

    def test_网格重建有缓存_并清理旧行拉伸(self):
        from PySide6.QtCore import Signal
        from PySide6.QtWidgets import QWidget

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=2)
            for bv in ('BV1xx411c7mD', 'BV11Z421N7qE'):
                store.upsert_video(conn, bv, {'title': bv})
                store.set_state(conn, '123', bv, 'present')

        class FakeCard(QWidget):
            opened = Signal(str)
            context_requested = Signal(str, object)

            def __init__(self, video=None, store_=None, width=0, parent=None):
                super().__init__(parent)
                created.append(video)

        created = []
        with _open_window(seed) as (window, _directory):
            with patch('favsentinel.desktop_videos.VideoCard', FakeCard):
                window.view_cards_btn.click()
                self.qt.processEvents()
                first = len(created)
                self.assertGreaterEqual(first, 2)
                window._rebuild_video_grid()
                self.assertEqual(len(created), first, '数据与列宽没变时不该重造卡片')
                window.video_grid.setRowStretch(39, 1)
                window._grid_used_rows = 40
                window._grid_sig = None
                window._rebuild_video_grid()
            self.assertEqual(window.video_grid.rowStretch(39), 0, '窗口拉宽后旧的底部拉伸要清掉')
            self.assertEqual(window.video_grid.rowStretch(window._grid_used_rows), 1)

    def test_后台任务期间点开始备份不改进度文案(self):
        with _open_window() as (window, _directory):
            window._worker = object()  # 模拟盘点这类后台任务还在跑
            try:
                window.backup_phase.setText('正在盘点…')
                window._start_backup(None)
                self.assertEqual(window.backup_phase.text(), '正在盘点…')
                self.assertIn('正在执行其他任务', window.status_label.text())
            finally:
                window._worker = None

    def test_阻塞任务启动后进度条进入不确定滚动(self):
        with _open_window() as (window, _directory):
            window._set_busy(True, '正在扫描…')
            try:
                self.assertFalse(window.busy_bar.isHidden())
                self.assertEqual((window.busy_bar.minimum(), window.busy_bar.maximum()), (0, 0))
            finally:
                window._set_busy(False)
            self.assertEqual((window.busy_bar.minimum(), window.busy_bar.maximum()), (0, 100))

    def test_单条下载进度不再停在0(self):
        with _open_window() as (window, _directory):
            window._on_backup_event(
                {'phase': 'download', 'done': 1, 'total': 4, 'percent': 50.0, 'bvid': 'BV1xx411c7mD'}
            )
            self.assertEqual(window.backup_progress.value(), 37)
            self.assertIn('50%', window.backup_current.text())

    def test_收藏夹统计按目录去重_共享来源不翻倍(self):
        def seed(conn):
            base = Path(config.config_dir()).parent
            shared = base / '老目录'
            shared.mkdir(parents=True)
            (shared / '某视频 [BV1xx411c7mD].mp4').write_bytes(b'x' * 10)
            root = base / '备份'
            root.mkdir()
            config.save_config(dict(config.load_config(), backup_root=str(root)))
            for media_id in ('111', '222'):
                store.upsert_favlist(conn, media_id, f'夹{media_id}', media_count=1)
                store.set_selected(conn, media_id, True)
                store.add_external_source(conn, media_id, str(shared))
            row = conn.execute("SELECT * FROM favlist WHERE media_id='111'").fetchone()
            backup.refresh_inventory(conn, row, str(root))

        with _open_window(seed) as (window, _directory):
            window._manage_folders()
            self.assertIn("已备份 1 条", window.folder_summary.text())

    def test_pages_are_usable_without_network(self):
        from favsentinel import api
        from favsentinel.desktop import MainWindow
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_CACHE_HOME': os.path.join(directory, 'cache')}):
            config.ensure_dirs()
            conn = store.connect(config.db_path())
            store.init_db(conn)
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)
            store.upsert_video(conn, 'BV1xx411c7mD', {'title': '示例视频', 'owner': {'name': '示例作者'}})
            store.set_state(conn, '123', 'BV1xx411c7mD', 'present')
            store.set_state(conn, '123', 'BV1xx411c7mD', 'unavailable', checked=True)
            conn.close()
            with patch.object(api.Client, '_call', side_effect=AssertionError('startup must remain offline')):
                window = MainWindow()
                try:
                    window.show()
                    for page in Page:
                        window._on_nav(page)
                        self.qt.processEvents()
                    self.assertTrue(window.isVisible())
                finally:
                    window.close()
                    self.qt.processEvents()

    def test_非视频页重建不剪收藏夹封面(self):
        """收藏夹卡（fav-*）和视频卡共用封面队列；在别的页重建网格会把它们全剪掉。"""
        from favsentinel.desktop import MainWindow
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_CACHE_HOME': os.path.join(directory, 'cache')}
        ):
            config.ensure_dirs()
            conn = store.connect(config.db_path())
            store.init_db(conn)
            conn.close()
            window = MainWindow()
            try:
                pruned: list[list[str]] = []
                window._cover_store.prune = lambda items: pruned.append(list(items))
                window.view_cards_btn.click()
                pruned.clear()
                window.stack.setCurrentIndex(Page.FOLDERS)
                window._rebuild_video_grid()
                self.assertEqual(pruned, [], "不在视频页时不能剪枝")
                window.stack.setCurrentIndex(Page.VIDEOS)
                window._rebuild_video_grid()
                self.assertEqual(len(pruned), 1, "回到视频页时才按当前页剪枝")
            finally:
                window.close()
                self.qt.processEvents()

    def test_plan_hint_没有条数的警告不打印None(self):
        from favsentinel.desktop import MainWindow
        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_CACHE_HOME': os.path.join(directory, 'cache')}
        ):
            config.ensure_dirs()
            window = MainWindow()
            try:
                window._render_plan({
                    "totals": {"to_download": 0, "backed_up": 0, "lost_unbacked": 0},
                    "favlists": [{
                        "title": "音乐收藏夹",
                        "warnings": [{
                            "kind": "source_unreadable",
                            "message": "备份根目录不存在或不可读",
                            "path": "/mnt/盘",
                            "source": "own",
                        }],
                    }],
                })
                self.assertNotIn("None", window.plan_hint.text())
                self.assertIn("不存在或不可读", window.plan_hint.text())
            finally:
                window.close()
                self.qt.processEvents()

    def test_video_card_long_title_is_not_clipped_to_three_lines(self):
        from favsentinel.desktop_widgets import VideoCard

        title = "【动态歌词排版】宝莲 | 野火杀我春在野 哪管日月不照我的天 | 燃向硬核古风唢呐反抗命运适合个人向"
        card = VideoCard(
            {
                "bvid": "BV11Z421N7qE",
                "title": title,
                "up_name": "铃宵天仙配",
                "backed_up": True,
                "state": "present",
                "duration": 172,
            },
            width=223,
        )
        try:
            card.show()
            self.qt.processEvents()
            label = card.title_label
            self.assertEqual(label.text().count("\n"), 1)
            self.assertLessEqual(label.heightForWidth(label.width()), label.height())
        finally:
            card.close()
            self.qt.processEvents()

    def test_qr_pixels_match_matrix(self):
        import qrcode
        import png
        from favsentinel.desktop import _make_qr_png
        url = 'https://example.org/login?token=offline-test'
        qr = qrcode.QRCode(box_size=8, border=4)
        qr.add_data(url)
        qr.make(fit=True)
        matrix = qr.get_matrix()
        width, height, rows, info = png.Reader(bytes=_make_qr_png(url)).asRGBA8()
        rows = list(rows)
        self.assertEqual(width, len(matrix) * 8)
        for y, row in enumerate(matrix):
            for x, dark in enumerate(row):
                pixel = rows[y * 8 + 4][(x * 8 + 4) * 4]
                self.assertEqual(pixel, 0 if dark else 255)

    def test_oversized_cover_is_not_cached(self):
        """超过 2 MiB 的封面不落盘：写半张缓存只会留下永远解不开的坏文件。"""
        from favsentinel import desktop_widgets

        class FakeResponse:
            headers = {'Content-Length': str(3 * 1024 * 1024)}

            def read(self, _n=-1):
                return b'x' * (3 * 1024 * 1024)

            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

        with tempfile.TemporaryDirectory() as directory:
            target = Path(directory) / 'BV1.jpg'
            store_obj = desktop_widgets.CoverStore(Path(directory))
            with patch.object(desktop_widgets.urllib.request, 'urlopen', return_value=FakeResponse()):
                desktop_widgets._CoverJob('BV1', 'https://i/1.jpg', target, store_obj).run()
            self.assertFalse(target.exists(), '超大封面不该写进缓存')

    def test_duplicate_instance_is_rejected(self):
        """第二个实例抢不到文件锁就安静退出，也不许动主实例的 socket。"""
        from favsentinel.desktop import SingleInstance
        key = f'favsentinel-test-{os.getpid()}'
        first = SingleInstance(key)
        try:
            self.assertTrue(first.is_primary)
            self.assertIsNotNone(first._lock_fd)
            self.assertTrue((first.directory / f'{first.name}.lock').exists())
            socket_path = first.socket_path
            second = SingleInstance(key)   # 不抛异常
            try:
                self.assertFalse(second.is_primary)
                self.assertIsNone(second._lock_fd)
                if isinstance(socket_path, Path):
                    self.assertTrue(socket_path.exists(), '第二个实例不许删掉主实例的 socket 文件')
                else:
                    self.assertIsNotNone(first.server)
                    self.assertTrue(first.server.isListening(), '第二个实例不许关闭主实例的命名管道')
            finally:
                second.close()
            self.assertIsNotNone(first._lock_fd, '第二个实例不许抢走锁')
        finally:
            first.close()

    def test_lock_is_released_when_primary_closes(self):
        """主实例关闭后锁随 fd 一起释放，下次启动能正常成为主实例。"""
        from favsentinel.desktop import SingleInstance
        key = f'favsentinel-test-reopen-{os.getpid()}'
        first = SingleInstance(key)
        self.assertTrue(first.is_primary)
        directory, socket_path = first.directory, first.socket_path
        first.close()
        third = SingleInstance(key)
        try:
            self.assertTrue(third.is_primary)
            self.assertEqual((third.directory, third.socket_path), (directory, socket_path))
        finally:
            third.close()

    def test_stale_qr_response_cannot_hijack_login(self):
        """换码之后旧码的回包一律作废：不能停掉新码的轮询，也不能把旧账号的凭据存下来。"""
        from favsentinel.desktop import LoginDialog

        dialog = LoginDialog()
        try:
            dialog._key = 'new-key'
            dialog._timer.start()
            dialog._on_polled({'code': 86038}, 'old-key')   # 旧码过期回包
            self.assertEqual(dialog._key, 'new-key')
            self.assertTrue(dialog._timer.isActive())
            with patch.object(dialog, '_save_login') as save:
                dialog._on_polled({'code': 0, 'cookies': {'SESSDATA': 'old'}}, 'old-key')
            save.assert_not_called()
            with patch.object(dialog, '_save_login') as save:
                dialog._on_polled({'code': 0, 'cookies': {'SESSDATA': 'new'}}, 'new-key')
            save.assert_called_once()
        finally:
            dialog.close()

    def test_mode_change_rolls_back_when_db_write_fails(self):
        from favsentinel import desktop

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹')
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, _directory):
            window._show_favlist_videos("123")
            with patch.object(store, "set_modes", side_effect=RuntimeError("database is locked")), \
                 patch.object(desktop.QMessageBox, "warning") as warn:
                window._change_mode(["123"], "manual")
            self.assertIn("仅监控", window.mode_btn.text())
            self.assertTrue(window._folders["123"]["selected"])
            warn.assert_called_once()

    def test_shutdown_waits_for_live_workers(self):
        """退出时等在跑的线程收尾；等不到（卡在 HTTP 里）也不能丢引用，否则析构即 qFatal。"""
        from favsentinel import desktop
        from favsentinel.desktop import MainWindow

        class FakeWorker:
            def __init__(self, finishes):
                self.finishes = finishes
                self.stop_requested = False

            def request_stop(self):
                self.stop_requested = True

            def wait(self, _ms=0):
                return self.finishes

        with tempfile.TemporaryDirectory() as directory, patch.dict(
            os.environ, {'XDG_CONFIG_HOME': directory, 'XDG_CACHE_HOME': os.path.join(directory, 'cache')}
        ):
            config.ensure_dirs()
            window = MainWindow()
            finished, stuck = FakeWorker(True), FakeWorker(False)
            desktop._LIVE_WORKERS.update({finished, stuck})
            try:
                window.shutdown()
                self.assertTrue(finished.stop_requested)
                self.assertTrue(stuck.stop_requested)
                self.assertNotIn(finished, desktop._LIVE_WORKERS, '收尾的线程要移出集合')
                self.assertIn(stuck, desktop._LIVE_WORKERS, '等不到的线程必须留在集合里')
            finally:
                desktop._LIVE_WORKERS.difference_update({finished, stuck})
                window.close()
                self.qt.processEvents()
    def test_plan_result_for_another_favlist_is_discarded(self):
        """切夹之前发起的盘点回包不能覆盖当前夹的计划缓存。"""
        from favsentinel.desktop import MainWindow

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, _directory):
            self.assertIsInstance(window, MainWindow)
            window.backup_target.setCurrentIndex(window.backup_target.findData('123'))
            window._plan_data = {'media_id': '123', 'totals': {'to_download': 1}}
            window._plan_loaded = False
            window._on_plan_ok({'media_id': '', 'totals': {'to_download': 99}})
            self.assertEqual(window._plan_data['totals']['to_download'], 1, '旧夹的计划不该落地')
            self.assertFalse(window._plan_loaded, '丢弃的回包不许置 _plan_loaded')
            self.assertTrue(window._pending_plan, '丢弃之后要安排重算')
            window._on_plan_ok({'media_id': '123', 'totals': {'to_download': 5}})
            self.assertTrue(window._plan_loaded)
            self.assertEqual(window._plan_data['totals']['to_download'], 5)

    def test_plan_request_while_busy_is_queued_not_dropped(self):
        """worker 忙着时切备份目标不能把重算请求吃掉。"""
        with _open_window() as (window, _directory):
            window._worker = object()  # 模拟有任务在跑
            try:
                self.assertFalse(window._pending_plan)
                window._ensure_plan()
                self.assertTrue(window._pending_plan, '任务结束后要强制重算一次计划')
            finally:
                window._worker = None
                window._pending_plan = False

    def test_cover_switch_is_disabled_while_a_task_runs(self):
        """保存/扫描期间拨不了封面开关，落库后开关按文件刷新。"""
        with _open_window() as (window, _directory):
            self.assertIn(window.covers_switch, window._long_actions)
            window._set_busy(True)
            try:
                self.assertFalse(window.covers_switch.isEnabled())
            finally:
                window._set_busy(False)
            self.assertTrue(window.covers_switch.isEnabled())
            config.save_config(dict(config.load_config(), covers=False))
            window._load_settings()
            self.assertFalse(window.covers_switch.isChecked(), '开关要按落库结果刷新')

    def test_settings_page_survives_dirty_int_values(self):
        """配置里的脏值不能把整页设置加载炸掉。"""
        with _open_window() as (window, _directory):
            config.save_config({'verify_budget': 'abc', 'download_concurrency': '十'})
            window._load_settings()
            self.assertEqual(window.verify_spin.text(), '60')
            self.assertEqual(window.conc_spin.text(), '2')

    def test_elapsed_label_does_not_repeat_the_second_suffix(self):
        import time

        with _open_window() as (window, _directory):
            window._started_at = time.monotonic() - 5
            window._tick_elapsed()
            text = window.elapsed_label.text()
            self.assertTrue(text.startswith('已运行 '))
            self.assertFalse(text.endswith('秒 秒'), text)
            self.assertEqual(text.count('秒'), 1)

    def test_closed_login_dialog_does_not_accept_late_result(self):
        from favsentinel.desktop import LoginDialog

        dialog = LoginDialog()
        dialog._closed = True
        emitted = []
        dialog.logged_in.connect(emitted.append)
        try:
            with patch.object(dialog, 'accept') as accept, patch.object(config, 'save_credentials') as save:
                dialog._on_saved({'uname': '迟到的账号'}, '')
            accept.assert_not_called()
            save.assert_not_called()
            self.assertEqual(emitted, [], '关窗后迟到的回包不能再发登录信号')
        finally:
            dialog.close()

    def test_扫码按Esc后停止轮询并丢弃晚到的二维码和账号确认(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from favsentinel import desktop

        dialog = desktop.LoginDialog()
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog._key = 'test-key'
        dialog._timer.start()
        with patch.object(dialog, '_run_task') as submit, \
             patch.object(config, 'load_credentials', return_value={}), \
             patch.object(config, 'save_credentials') as save, \
             patch.object(desktop.api.Client, 'nav', return_value={'is_login': True}):
            dialog._save_login({})
            task, on_ok, _ = submit.call_args.args
            creds = task(None, Mock(is_set=lambda: False))
            save.assert_not_called()
            QTest.keyClick(dialog, Qt.Key.Key_Escape)
            self.assertFalse(dialog.isVisible())
            self.assertTrue(dialog._closed)
            self.assertFalse(dialog._timer.isActive())
            status = dialog.status_label.text()
            dialog._on_generated({})
            dialog._on_polled({'code': 0}, 'test-key')
            dialog._poll()
            on_ok(creds)
            self.assertEqual(submit.call_count, 1)
            self.assertEqual(dialog.status_label.text(), status)
            save.assert_not_called()

    def test_确认账号时换码只保存当前账号(self):
        from favsentinel.desktop import LoginDialog

        dialog = LoginDialog()
        self.addCleanup(dialog.deleteLater)
        dialog._key = 'current'
        with patch.object(config, 'save_credentials') as save:
            dialog._on_saved({'uname': '过期'}, 'old')
            save.assert_not_called()
            dialog._on_saved({'uname': '新账号'}, 'current')
            self.qt.processEvents()
            save.assert_called_once_with({'uname': '新账号'})

    def test_关闭到托盘保留任务并可恢复和退出(self):
        from PySide6.QtWidgets import QSystemTrayIcon

        with _open_window() as (window, _), patch.object(QSystemTrayIcon, 'isSystemTrayAvailable', return_value=True):
            window.install_tray()
            window.show()
            worker = window._worker = Mock()
            window._task_kind = 'backup'
            with patch.object(window, '_can_leave_settings') as confirm:
                self.assertFalse(window.close())
                confirm.assert_not_called()
            self.assertFalse(window.isVisible())
            self.assertFalse(window._shutdown_done)
            worker.request_stop.assert_not_called()
            window._tray.activated.emit(QSystemTrayIcon.ActivationReason.Trigger)
            self.assertTrue(window.isVisible())
            window._on_task_finished()
            window.close()
            window._tray.contextMenu().actions()[-1].trigger()
            self.assertTrue(window._shutdown_done)
            self.assertFalse(window._tray.isVisible())

    def test_取消托盘退出后仍能隐藏_确认后等待任务退出(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtWidgets import QSystemTrayIcon

        with _open_window() as (window, _), patch.object(QSystemTrayIcon, 'isSystemTrayAvailable', return_value=True):
            window.install_tray()
            window.show()
            window._worker = Mock()
            window._task_kind = 'scan'

            def choose(text):
                box = self.qt.activeModalWidget()
                next(b for b in box.buttons() if b.text() == text).click()

            QTimer.singleShot(0, lambda: choose('继续等待'))
            window._request_exit()
            self.assertTrue(window.isVisible())
            self.assertFalse(window.close())
            self.assertFalse(window.isVisible())
            QTimer.singleShot(0, lambda: choose('结束后自动退出'))
            window._request_exit()
            self.assertTrue(window._close_when_done)
            window._on_task_finished()
            self.qt.processEvents()
            self.assertTrue(window._shutdown_done)

    def test_托盘失效时关窗仍能退出(self):
        from PySide6.QtWidgets import QSystemTrayIcon

        with _open_window() as (window, _), patch.object(QSystemTrayIcon, 'isSystemTrayAvailable') as available:
            available.return_value = True
            window.install_tray()
            window.show()
            available.return_value = False
            self.assertTrue(window.close())
            self.assertTrue(window._shutdown_done)

    def test_退出确认期间任务结束仍正常关窗(self):
        from PySide6.QtCore import QTimer
        from PySide6.QtGui import QCloseEvent

        for kind in ('backup', 'scan'):
            with self.subTest(kind=kind), _open_window() as (window, _directory):
                worker = Mock()
                window._worker = worker
                window._task_kind = kind

                def finish_before_choice():
                    box = self.qt.activeModalWidget()
                    window._on_task_finished()
                    next(b for b in box.buttons() if '退出' in b.text()).click()

                QTimer.singleShot(0, finish_before_choice)
                event = QCloseEvent()
                window.closeEvent(event)
                self.assertTrue(event.isAccepted())
                self.assertTrue(window._shutdown_done)
                self.assertFalse(window._close_when_done)
                worker.request_stop.assert_not_called()

    def test_empty_verify_budget_falls_back_to_default_but_explicit_zero_stays(self):
        with _open_window() as (window, _directory):
            window.verify_spin.setText('')
            self.assertEqual(window._collect_settings()['verify_budget'], config.DEFAULT_CONFIG['verify_budget'])
            window.verify_spin.setText('0')
            self.assertEqual(window._collect_settings()['verify_budget'], 0)

    def test_save_settings_does_not_create_unchanged_backup_root(self):
        with _open_window() as (window, _directory):
            missing = Path(_directory) / '没挂载的盘'
            config.save_config({'backup_root': str(missing)})
            window.root_edit.setText(str(missing))
            with patch.object(window, '_start_task') as start:
                window._save_settings()
            self.assertFalse(missing.exists(), '没改路径就不该在挂载点造目录')
            start.assert_called_once()

    def test_save_settings_creates_root_only_after_it_changes(self):
        with _open_window() as (window, _directory):
            changed = Path(_directory) / '新备份目录'
            window.root_edit.setText(str(changed))
            with patch.object(window, '_start_task') as start:
                window._save_settings()
            self.assertTrue(changed.is_dir(), '用户改了路径才建目录')
            start.assert_called_once()

    def test_不能在只读认领目录里新建备份根(self):
        with _open_window() as (window, directory):
            old = Path(directory) / '只读目录'
            old.mkdir()
            window._with_db(lambda c: store.add_external_source(c, '1', str(old)))
            window.root_edit.setText(str(old / '新根'))
            with patch.object(window, '_start_task') as start, patch('favsentinel.desktop.QMessageBox.warning'):
                window._save_settings()
            start.assert_not_called()
            self.assertEqual(list(old.iterdir()), [])

    def test_save_settings_rejects_unclosed_extra_args(self):
        with _open_window() as (window, _directory):
            window.extra_edit.setText("'没闭合的引号")
            with patch.object(window, '_start_task') as start, \
                 patch('favsentinel.desktop.QMessageBox.warning') as warn:
                window._save_settings()
            warn.assert_called_once()
            start.assert_not_called()

    def test_dropdowns_keep_their_choice_when_the_db_read_fails(self):
        """读库失败只提示，不能拿空列表把界面上的选择清空。"""
        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.upsert_favlist(conn, '456', '另一个收藏夹', media_count=1)
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, _directory):
            window.backup_target.setCurrentIndex(window.backup_target.findData('456'))
            window._show_favlist_videos('123')
            with patch.object(store, 'list_favlists', side_effect=RuntimeError('database is locked')):
                window._reload_backup_targets()
                window._reload_sidebar()
            self.assertEqual(window.backup_target.currentData(), '456')
            self.assertEqual(window._videos_media, '123')
            self.assertIn('失败', window.status_label.text())

    def test_claim_source_rolls_back_when_inventory_fails(self):
        """盘点失败不留下半成品认领。"""
        from favsentinel import backup, desktop

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, directory):
            old = Path(directory) / 'old-backups'
            old.mkdir()
            with patch.object(backup, 'refresh_inventory', side_effect=RuntimeError('盘点炸了')), \
                 patch.object(desktop.QMessageBox, 'warning') as warn:
                window._apply_source('123', str(old))
                worker = window._worker
                self.assertIsNotNone(worker)
                worker.wait(5000)
                self.qt.processEvents()
            self.assertTrue(warn.called, '失败要告诉用户')
            conn = store.connect(config.db_path())
            try:
                self.assertEqual([s['path'] for s in store.list_external_sources(conn, '123')], [])
            finally:
                conn.close()

    def test_因磁盘空间不足停止保留实际进度和原因(self):
        with _open_window() as (window, directory):
            config.save_config({'backup_root': directory})
            with patch.object(window, '_start_task') as submit:
                window._start_backup(['123'], stay=True)
            submit.call_args.kwargs['on_ok']({
                'stopped': True, 'stop_reason': '磁盘空间不足', 'done': 1, 'failed': 0, 'total': 4,
            })
            self.assertEqual(window.backup_progress.value(), 25)
            self.assertIn('磁盘空间不足', window.backup_phase.text())

    def test_backup_failure_resets_progress_and_shows_reason(self):
        """pre-flight 就失败（找不到 yt-dlp）时进度条要复位，并把原因写出来。"""
        from favsentinel import desktop, downloader

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)
            store.set_backup_enabled(conn, '123', True)

        with _open_window(seed) as (window, directory):
            config.save_config(dict(config.load_config(), backup_root=directory))
            with patch.object(downloader, 'run_backup', side_effect=downloader.DownloadError('找不到 yt-dlp')), \
                 patch.object(desktop.QMessageBox, 'warning') as warn:
                window._start_backup(None, stay=True)
                worker = window._worker
                self.assertIsNotNone(worker)
                window.backup_progress.setValue(99)  # 模拟上一轮停在旧值
                worker.wait(5000)
                self.qt.processEvents()
            self.assertEqual(window.backup_progress.value(), 0)
            self.assertIn('找不到 yt-dlp', window.backup_phase.text())
            self.assertTrue(warn.called)

    def test_export_failure_does_not_fail_the_scan(self):
        """快照导出失败只记 warning：扫描数据已经拿到了，不该报「扫描失败」。"""
        from favsentinel import desktop, desktop_flows

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, directory):
            config.save_config(dict(config.load_config(), backup_root=directory))
            client = Mock()
            client.nav.return_value = {'is_login': True}
            captured = {}
            real_done = window._scan_done

            def capture(result):
                captured.update(result)
                real_done(result)

            with patch.object(desktop.config, 'load_credentials', return_value={'cookies': {'SESSDATA': 'x'}}), \
                 patch.object(desktop.api, 'Client', return_value=client), \
                 patch.object(scan, 'scan_all', return_value={'123': {'added': 2, 'removed': 0}}), \
                 patch.object(scan, 'export_snapshot', side_effect=OSError('磁盘满了')), \
                 patch.object(window, '_scan_done', side_effect=capture), \
                 patch.object(desktop_flows.log, 'warning') as logged, \
                 patch.object(desktop.QMessageBox, 'warning') as warn:
                window._start_scan(['123'])
                worker = window._worker
                self.assertIsNotNone(worker)
                worker.wait(5000)
                self.qt.processEvents()
            self.assertEqual(captured.get('added'), 2, '扫描结果必须保住')
            self.assertIn('磁盘满了', captured.get('export_error') or '')
            self.assertTrue(logged.called, '导出失败要记一条 warning')
            self.assertFalse(warn.called, '导出失败不该弹「扫描失败」')
            self.assertIn('导出快照失败', window.status_label.text())

    # ---- 桌面 UI 切片（并行修复） ----

    def test_refresh_buttons_do_not_pass_clicked_bool_as_conn(self):
        """两个「刷新」按钮把 clicked(False) 的 bool 当 conn 传进 _with_db 会报错；点完表要有行。"""
        from PySide6.QtWidgets import QPushButton

        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.set_selected(conn, '123', True)
            store.upsert_video(conn, 'BV1xx411c7mD', {'title': '示例视频'})
            store.set_state(conn, '123', 'BV1xx411c7mD', 'present')
            store.set_state(conn, '123', 'BV1xx411c7mD', 'unavailable', checked=True)
            store.add_download_log(conn, '123', 'BV1xx411c7mD', True, '已下载')

        with _open_window(seed) as (window, _directory):
            window.log_table.setRowCount(0)
            window.changes_table.setRowCount(0)
            window.status_label.setText('')
            buttons = [b for page in (Page.CHANGES, Page.BACKUP)
                       for b in window.stack.widget(page).findChildren(QPushButton) if b.text() == '刷新']
            self.assertEqual(len(buttons), 2, '下载记录页与变化记录页各一个刷新按钮')
            for button in buttons:
                button.click()
            self.qt.processEvents()
            self.assertEqual(window.log_table.rowCount(), 1, '下载记录要重新填上')
            self.assertGreaterEqual(window.changes_table.rowCount(), 1, '变化记录要重新填上')
            self.assertNotIn('失败', window.status_label.text())

    def test_closing_login_dialog_stops_its_workers(self):
        """关扫码框要 request_stop + wait，别把还在跑的 QThread 丢给解释器析构（qFatal）。"""
        import threading

        from PySide6.QtGui import QCloseEvent
        from favsentinel import desktop
        from favsentinel.desktop import LoginDialog

        started = threading.Event()
        dialog = LoginDialog()
        try:
            def job(_worker, stop):
                started.set()
                stop.wait(5)
                return None

            dialog._run_task(job, lambda _result: None, lambda _message: None)
            worker = dialog._workers[0]
            self.assertTrue(started.wait(2))
            self.assertTrue(worker.isRunning())
            dialog.closeEvent(QCloseEvent())
            self.assertTrue(worker.stop_event.is_set(), '关窗要通知线程收尾')
            self.assertTrue(worker.wait(2000), '配合的线程应在关窗时停掉')
            self.qt.processEvents()
            self.assertFalse(worker.isRunning())
            self.assertNotIn(worker, desktop._LIVE_WORKERS, '已收尾的线程要移出保活集合')
            dialog._run_task(job, lambda _result: None, lambda _message: None)
            self.assertEqual(dialog._workers, [], '关窗后迟到的回包不许再起线程')
        finally:
            dialog.deleteLater()

    def test_closing_login_dialog_keeps_stuck_worker_alive(self):
        """等不到的线程必须留在 _LIVE_WORKERS，绝不能丢引用。"""
        from PySide6.QtGui import QCloseEvent
        from favsentinel import desktop
        from favsentinel.desktop import LoginDialog

        class Stuck:
            def __init__(self):
                self.stopped = False

            def request_stop(self):
                self.stopped = True

            def wait(self, _ms=0):
                return False

        dialog = LoginDialog()
        stuck = Stuck()
        dialog._workers.append(stuck)
        desktop._LIVE_WORKERS.add(stuck)
        try:
            dialog.closeEvent(QCloseEvent())
            self.assertTrue(stuck.stopped)
            self.assertIn(stuck, desktop._LIVE_WORKERS, '等不到的线程不能丢')
        finally:
            desktop._LIVE_WORKERS.discard(stuck)
            dialog.deleteLater()

    def test_detail_drawer_opens_once_closes_and_follows_window(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        video = {"bvid": "BV1xx411c7mD", "media_id": "123", "title": "示例"}
        with _open_window() as (window, _directory):
            window.show()
            window._open_video_detail(video)
            first = window._detail
            self.assertTrue(first.isVisible())
            self.assertFalse(first.isWindow())
            window._open_video_detail(video)
            self.assertIs(window._detail, first)
            window.resize(1180, 760)
            self.qt.processEvents()
            self.assertEqual(first.x() + first.width(), window.width())
            QTest.keyClick(first, Qt.Key.Key_Escape)
            self.assertIsNone(window._detail)
            window._open_video_detail(video)
            self.assertIsNot(window._detail, first)
            window._on_nav(Page.SETTINGS)
            self.assertIsNone(window._detail)

    def test_detail_dialog_shows_files_for_second_claimer(self):
        """同一老目录被两个夹认领：后认领者的详情里也要有备份文件（账本属于目录）。"""
        import shutil

        from favsentinel import backup

        old = Path(tempfile.mkdtemp(prefix='fs-claim-'))
        self.addCleanup(shutil.rmtree, old, True)
        for name in ('BV1xx411c7mD [a].mp4', 'BV1yy411c7mE [b].mp4'):
            (old / name).write_bytes(b'x')

        def seed(conn):
            store.upsert_favlist(conn, 'A', '夹A')
            store.upsert_favlist(conn, 'B', '夹B')
            for bv in ('BV1xx411c7mD', 'BV1yy411c7mE'):
                store.upsert_video(conn, bv, {'title': bv})
                store.set_state(conn, 'A', bv, 'present', seq=1)
                store.set_state(conn, 'B', bv, 'present', seq=1)
            store.add_external_source(conn, 'A', str(old))
            store.add_external_source(conn, 'B', str(old))
            # 先让 A 盘点：账本行归属 A，B 只能靠「按目录读」看到它们
            row = conn.execute("SELECT * FROM favlist WHERE media_id='A'").fetchone()
            backup.plan_for(conn, row, '')

        with _open_window(seed) as (window, _directory):
            window._open_video_detail({'bvid': 'BV1xx411c7mD', 'media_id': 'B'})
            self.assertTrue(window._detail.video['backup_files'], '后认领者的备份明细不能是空的')

    def test_detail_file_row_elides_long_title_in_middle(self):
        """长标题只在中间省略：「类型 · 大小」和按钮都还要看得见。"""
        from PySide6.QtWidgets import QApplication, QLabel

        from favsentinel.desktop_widgets import VideoDetailDialog

        with tempfile.TemporaryDirectory() as directory:
            name = '【动态歌词排版】宝莲｜野火杀我春在野 哪管日月不照我的天｜燃向硬核古风唢呐反抗命运 BV11Z421N7qE.mp4'
            path = Path(directory) / name
            path.write_bytes(b'x')
            video = {
                'bvid': 'BV11Z421N7qE',
                'title': '示例',
                'backup_files': [{'path': str(path), 'kind': 'merged', 'size_bytes': 1234}],
            }
            dialog = VideoDetailDialog(video)
            try:
                dialog.resize(680, 420)
                dialog.show()
                QApplication.processEvents()
                dialog._elide_file_labels()
                QApplication.processEvents()
                label = next(lb for lb in dialog.findChildren(QLabel) if lb.property('full_text'))
                self.assertIn('…', label.text(), '长标题要省略而不是硬裁')
                self.assertIn('1.2 KB', label.text(), '类型和大小不能被标题挤没')
                self.assertLessEqual(
                    label.fontMetrics().horizontalAdvance(label.text()), label.width(), '省略后要放得下'
                )
                self.assertLess(dialog.minimumSizeHint().width(), 700, '长标题不该把窗口撑宽')
            finally:
                dialog.close()
                dialog.deleteLater()
                QApplication.processEvents()

    def test_search_input_is_debounced(self):
        """连续敲 5 个字符只重载一次。"""
        from PySide6.QtTest import QTest

        with _open_window() as (window, _directory):
            with patch.object(window, '_filter_videos') as filt:
                for index in range(5):
                    window.video_search.setText(f'关键词{index}')
                self.assertEqual(filt.call_count, 0, '还没停手不该重载')
                QTest.qWait(400)
            self.assertEqual(filt.call_count, 1, '筛选只过滤内存，不重查库')

    def test_pager_only_shows_in_card_view(self):
        """默认列表显示全部，切换网格才创建当页卡片。"""
        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=60)
            store.set_selected(conn, '123', True)
            for index in range(60):
                bvid = f'BV{index:010d}'
                store.upsert_video(conn, bvid, {'title': f'视频 {index}'})
                store.set_state(conn, '123', bvid, 'present')

        with _open_window(seed) as (window, _directory):
            window.show()
            window.view_cards_btn.click()
            self.qt.processEvents()
            self.assertEqual(window.video_stack.currentIndex(), 0)
            self.assertTrue(window.video_pager.isVisible(), '卡片视图分页器要显示')
            self.assertEqual(len(window._video_cards), 48, '只创建当前页卡片')
            window.view_list_btn.click()
            self.qt.processEvents()
            self.assertFalse(window.video_pager.isVisible(), '列表视图分页器要隐藏')
            self.assertEqual(window.video_table.rowCount(), 60, '切到列表要补填表')
            window.view_cards_btn.click()
            self.qt.processEvents()
            self.assertTrue(window.video_pager.isVisible(), '切回卡片分页器要回来')

    def test_view_videos_from_favlist_reloads_once(self):
        """从管理页打开指定收藏夹，只加载一次。"""
        def seed(conn):
            store.upsert_favlist(conn, '123', '示例收藏夹', media_count=1)
            store.upsert_favlist(conn, '456', '另一个收藏夹', media_count=1)
            store.set_selected(conn, '123', True)

        with _open_window(seed) as (window, _directory):
            window._manage_folders()
            with patch.object(window, '_reload_videos') as reload:
                window._show_favlist_videos('123')
            self.assertEqual(reload.call_count, 1)
            self.assertEqual(window._videos_media, '123')

    def test_folder_and_quick_filters_preserve_scope_and_share_grid_results(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        def seed(conn):
            for mid in ("1", "2"):
                store.upsert_favlist(conn, mid, "收藏夹" + mid)
                for idx, state in enumerate(("present", "unavailable", "removed")):
                    bv = f"BV{mid}{idx}"
                    store.upsert_video(conn, bv, {"title": "示例" + bv})
                    store.set_state(conn, mid, bv, state)
            store.set_backup_enabled(conn, "1", True)

        with _open_window(seed) as (window, _directory):
            window.show()
            self.qt.processEvents()
            self.assertEqual(window.video_table.rowCount(), 4)
            self.assertEqual(window.quick_tabs["none"].text(), "未备份 4")
            window.quick_tabs["unavailable"].click()
            self.assertEqual(window.video_table.rowCount(), 2)
            folders = window.folder_list
            item = next(folders.item(i) for i in range(2) if folders.item(i).data(Qt.ItemDataRole.UserRole) == "1")
            QTest.mouseClick(folders.viewport(), Qt.MouseButton.LeftButton, pos=folders.visualItemRect(item).center())
            self.assertEqual(window.page_title.text(), "收藏夹1")
            self.assertEqual(window.video_table.rowCount(), 1)
            self.assertEqual(window._video_rows[0]["bvid"], "BV11")
            window.view_cards_btn.click()
            self.assertEqual(list(window._video_cards), ["BV11"])
            window.quick_tabs["none"].click()
            self.assertEqual(list(window._video_cards), ["BV11", "BV10"])
            window.view_list_btn.click()
            self.assertEqual(window.video_table.model().index(0, 2).data(), "未备份")
            window.quick_tabs["verify"].click()
            self.assertTrue(window.empty_panel.isVisible())
            window.empty_action.click()
            self.assertEqual(window.video_table.rowCount(), 2)
            window.nav_buttons[Page.VIDEOS].click()
            self.assertEqual(window.video_table.rowCount(), 4)
            self.assertEqual(folders.currentRow(), -1)

    def test_archive_menu_is_per_folder_and_restore_from_grid(self):
        from PySide6.QtCore import QPoint, Qt
        from PySide6.QtTest import QTest
        from PySide6.QtWidgets import QMenu

        def seed(conn):
            for mid in ("A", "B"):
                store.upsert_favlist(conn, mid, mid)
                store.set_state(conn, mid, "BV1", "present")
                store.set_backup_enabled(conn, mid, True)

        actions = []

        class ChooseFirst(QMenu):
            def exec(self, pos):
                first = self.actions()[0]
                actions.append(first.text())
                return first

        with _open_window(seed) as (window, _directory), patch("favsentinel.desktop_videos.QMenu", ChooseFirst):
            window.show()
            self.qt.processEvents()
            table = window.video_table
            window.quick_tabs["none"].click()
            rect = table.visualRect(table.model().index(0, 3))
            QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
            self.assertEqual(actions, ["归档"])
            self.assertIn("暂停", window.status_label.text())
            self.assertEqual([v["media_id"] for v in window._video_rows], ["B"])
            self.assertEqual(window.quick_tabs["none"].text(), "未备份 1")
            window.archive_btn.click()
            window._reload_current_page()
            self.assertTrue(window.archive_bar.isVisible())
            self.assertFalse(window.quick_tabs["none"].isVisible())
            self.assertEqual([v["media_id"] for v in window._video_rows], ["A"])
            self.assertEqual(table.model().index(0, 2).data(), "手动归档")
            window.view_cards_btn.click()
            card = window._video_cards["BV1"][0]
            self.assertEqual(card.video["media_id"], "A")
            card.context_requested.emit("BV1", QPoint())
            self.assertEqual(actions[-1], "恢复显示")
            self.assertTrue(window.empty_panel.isVisible())
            self.assertEqual(window.empty_action.text(), "返回当前列表")
            window.empty_action.click()
            self.assertTrue(window.quick_tabs["none"].isChecked())
            self.assertEqual(window.quick_tabs["none"].text(), "未备份 2")
            self.assertEqual(len(window._video_cards["BV1"]), 2)

    def test_archived_unavailable_is_muted_and_independent_of_membership(self):
        from PySide6.QtWidgets import QLabel
        from favsentinel.video_list import _critical, _status

        def seed(conn):
            store.upsert_favlist(conn, "A", "示例")
            store.set_state(conn, "A", "BV1", "unavailable", in_favlist=True)
            store.set_state(conn, "A", "BV1", "unavailable", in_favlist=False)
            store.set_state(conn, "A", "BV2", "removed")

        with _open_window(seed) as (window, _directory):
            window.show()
            self.qt.processEvents()
            self.assertEqual(window.quick_tabs["unavailable"].text(), "已失效 0")
            self.assertEqual(window.empty_action.text(), "查看已归档")
            window.empty_action.click()
            self.assertEqual(window.video_table.rowCount(), 2)
            window.video_search.setText("BV1")
            window._filter_videos()
            video, = window._video_rows
            self.assertFalse(_critical(video))
            self.assertEqual(_status(video, 1)[:2], ("已失效", "dot"))
            window._open_video_detail(video)
            labels = {label.text() for label in window._detail.findChildren(QLabel)}
            self.assertTrue({"已归档", "已移出收藏夹", "上次移出", "上次失效", "归档时间"} <= labels)
            window._clear_filters()
            window._state_filter = "present"
            window._membership_filter = "out"
            window._filter_videos()
            self.assertEqual([v["bvid"] for v in window._video_rows], ["BV2"])
            self.assertEqual(window.video_table.model().index(0, 2).data(), "已移出收藏夹")
            window.return_current_btn.click()
            self.assertEqual(window.empty_action.text(), "查看已归档")

    def test_archive_cannot_change_during_desktop_or_scheduled_work(self):
        def seed(conn):
            store.upsert_favlist(conn, "A", "示例")
            store.set_state(conn, "A", "BV1", "present")

        with _open_window(seed) as (window, _directory):
            video, = window._video_rows
            with patch.object(window, "_worker", object()):
                window._set_video_archived(video, True)
            with jobs.exclusive_run():
                window._set_video_archived(video, True)
            window._reload_videos()
            self.assertEqual(window.video_table.rowCount(), 1)

    def test_video_list_uses_actual_row_for_details_and_menu(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest

        def seed(conn):
            for mid in ("A", "B"):
                store.upsert_favlist(conn, mid, mid)
                store.set_state(conn, mid, "BV1", "present")

        with _open_window(seed) as (window, _directory), patch.object(window, "_video_context_menu") as menu:
            window.show()
            self.qt.processEvents()
            table = window.video_table
            for column in (3, 0):
                rect = table.visualRect(table.model().index(1, column))
                QTest.mouseClick(table.viewport(), Qt.MouseButton.LeftButton, pos=rect.center())
            self.assertEqual(menu.call_args.args[0]["media_id"], "B")
            self.assertEqual(window._detail.video["media_id"], "B")

    def test_shutdown_stops_cover_pool(self):
        """关窗先把封面池停掉，别让线程池析构去等 urlopen 超时。"""
        with _open_window() as (window, _directory):
            cover_store = window._cover_store
            cover_store._queue.append(('BV1', 'https://example.invalid/1.jpg'))
            window.shutdown()
            self.assertFalse(cover_store.enabled)
            self.assertEqual(list(cover_store._queue), [])
