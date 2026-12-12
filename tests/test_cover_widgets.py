"""封面控件与 CoverStore：HiDPI 居中、点击只弹一次、懒加载、清缓存代次、失败 TTL、内存上限。

QT_QPA_PLATFORM=offscreen（与 tests/test_desktop.py 一致），不发真实网络请求。
"""
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch


def _png_bytes(color: str = "#FF0000") -> bytes:
    """造一张真 PNG，喂给 CoverStore._on_done 解码。"""
    from PySide6.QtCore import QBuffer
    from PySide6.QtGui import QColor, QPixmap

    pixmap = QPixmap(4, 4)
    pixmap.fill(QColor(color))
    buffer = QBuffer()
    buffer.open(QBuffer.OpenModeFlag.WriteOnly)
    pixmap.save(buffer, "PNG")
    return bytes(buffer.data())


@unittest.skipUnless(__import__('importlib.util', fromlist=['find_spec']).find_spec('PySide6'), 'desktop extras not installed')
class CoverWidgetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        cls.qt = QApplication.instance() or QApplication([])

    @classmethod
    def tearDownClass(cls):
        from PySide6.QtCore import QEvent
        cls.qt.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    # ---- 修复 1：HiDPI 居中 ----

    def test_hidpi_cover_is_centered_on_logical_size(self):
        from PySide6.QtGui import QColor, QImage, QPixmap
        from favsentinel.desktop_widgets import CoverThumb, FavlistCover

        class HiDpiThumb(CoverThumb):
            def devicePixelRatioF(self):
                return 2.0

        class HiDpiFavlist(FavlistCover):
            def devicePixelRatioF(self):
                return 2.0

        source = QPixmap(600, 338)
        source.fill(QColor("#FF0000"))
        red = QColor("#FF0000")

        thumb = HiDpiThumb()
        thumb.resize(300, 169)
        thumb.set_pixmap(source)
        image = QImage(300, 169, QImage.Format.Format_ARGB32)
        image.fill(QColor("#000000"))
        thumb.render(image)
        # 旧代码用设备像素宽 600 算偏移，图只画到右下 1/4，这里会是背景色
        self.assertEqual(image.pixelColor(250, 150), red)

        favlist = HiDpiFavlist(300)
        favlist.set_pixmap(source)
        image = QImage(favlist.width(), favlist.height(), QImage.Format.Format_ARGB32)
        image.fill(QColor("#000000"))
        favlist.render(image)
        # 取下半区之上、旧代码偏移区域之外的像素（底部渐变会压暗颜色）
        self.assertEqual(image.pixelColor(250, 60), red)

    # ---- 修复 2：点封面只弹一次详情 ----

    def test_cover_click_opens_detail_once(self):
        from PySide6.QtCore import Qt
        from PySide6.QtTest import QTest
        from favsentinel.desktop_widgets import VideoCard

        card = VideoCard({"bvid": "BV1xx411c7mD", "title": "示例"}, width=236)
        self.addCleanup(card.deleteLater)
        opened = []
        card.opened.connect(opened.append)
        QTest.mouseClick(card.cover, Qt.MouseButton.LeftButton)
        self.assertEqual(opened, ["BV1xx411c7mD"])

    def test_视频状态依据不沿用其他状态的历史核实码(self):
        from PySide6.QtWidgets import QLabel
        from favsentinel.desktop_widgets import VideoCard, VideoDetailDialog, video_state_reason

        for state, attr, code, text in (
            ('unavailable', 9, 0, '标为失效'),
            ('unavailable', 0, -404, '标为失效'),
            ('unavailable', None, None, '标为失效'),
            ('unavailable', None, 62002, '稿件不可见'),
            ('missing', None, -404, '没能核实'),
            ('removed', None, 0, '不在这个收藏夹'),
            ('present', 0, -404, '仍在收藏夹'),
        ):
            with self.subTest(state=state, attr=attr, code=code):
                video = {'state': state, 'attr': attr, 'avail_code': code}
                self.assertIn(text, video_state_reason(video))
        video = {'state': 'unavailable', 'attr': 9, 'avail_code': 0,
                 'backup_files': [{'kind': 'incomplete', 'path': ''}]}
        card = VideoCard(video)
        self.addCleanup(card.deleteLater)
        self.assertIn('标为失效', card._meta_tooltip())
        dialog = VideoDetailDialog(video)
        self.addCleanup(dialog.deleteLater)
        labels = dialog.findChildren(QLabel)
        self.assertTrue(any('标为失效' in label.text() for label in labels))
        self.assertTrue(any('不完整' in (label.property('full_text') or '') for label in labels))

    # ---- 修复 3：构造不联网，显示时才取图 ----

    def test_construction_is_offline_until_shown(self):
        from favsentinel.desktop_widgets import VideoCard

        class FakeStore:
            def __init__(self):
                self.requests = []

            def pixmap(self, bvid):
                return None

            def request(self, bvid, url):
                self.requests.append((bvid, url))

        store = FakeStore()
        card = VideoCard(
            {"bvid": "BV1xx411c7mD", "title": "示例", "cover_url": "https://i0.hdslb.com/x.jpg"},
            cover_store=store,
            width=236,
        )
        try:
            self.assertEqual(store.requests, [])  # 构造卡片不发请求
            card.show()
            self.qt.processEvents()
            self.assertEqual(store.requests, [("BV1xx411c7mD", "https://i0.hdslb.com/x.jpg")])
        finally:
            card.close()
            card.deleteLater()

    # ---- 修复 4：关联网 / 清缓存停住在途与排队 ----

    def test_disabled_store_does_not_start_downloads(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), enabled=False, limit=3)
            store._queue.append(("BV1", "https://example.invalid/1.jpg"))
            store._queued.add("BV1")
            store._drain()
            self.assertEqual(len(store._queue), 1)
            self.assertEqual(store._inflight, {})
            self.assertEqual(store._pending, {})

    def test_disabling_store_drops_queue_and_invalidates_inflight(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=3)
            store._queue.append(("BV1", "https://example.invalid/1.jpg"))
            store._queued.add("BV1")
            epoch = store._epoch
            store.enabled = False
            self.assertEqual(list(store._queue), [])
            self.assertEqual(store._queued, set())
            self.assertGreater(store._epoch, epoch)

    def test_clear_prevents_inflight_result_from_writing_back(self):
        from favsentinel.desktop_widgets import CoverStore, _CoverJob

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=3)
            path = store.path_for("BV1")
            job = _CoverJob("BV1", "https://example.invalid/1.jpg", path, store, store._epoch)
            self.assertTrue(job._write(b"x" * 1024))
            self.assertTrue(path.exists())

            store.clear()
            self.assertFalse(path.exists())
            # 清缓存前出发的在途任务回来了：不写盘、不进内存
            self.assertFalse(job._write(b"y" * 1024))
            self.assertFalse(path.exists())
            store._on_done("BV1", _png_bytes(), None, job.epoch)
            self.assertEqual(len(store._memory), 0)
            self.assertFalse(path.exists())

    def test_旧代次回调不扣新代次的并发额度(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=2)
            old = store._epoch
            store._inflight[old] = {"BVold"}
            store._pending[old] = {"BVold"}
            store.clear()
            new = store._epoch
            store._inflight[new] = {"BVnew"}
            store._pending[new] = {"BVnew"}
            store._on_done("BVold", None, "旧任务", old)
            self.assertEqual(store._inflight, {new: {"BVnew"}})
            self.assertEqual(store._pending, {new: {"BVnew"}})

    def test_回退留证目录只读不写(self):
        from favsentinel import desktop_widgets
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "cache"
            fallback = Path(directory) / "covers"
            fallback.mkdir()
            evidence = fallback / "BV1.jpg"
            evidence.write_bytes(b"broken")
            store = CoverStore(cache, fallback_dir=fallback)
            targets = []

            class FakeJob:
                def __init__(self, bvid, url, path, owner, epoch):
                    targets.append(path)

            with patch.object(desktop_widgets, "_CoverJob", FakeJob), \
                 patch.object(store._pool, "start"):
                store.request("BV1", "https://example.invalid/1.jpg")
            self.assertEqual(targets, [cache / "BV1.jpg"], "损坏的留证图不能被缓存任务覆盖")
            self.assertTrue(evidence.exists())

    def test_写入前建父目录且非图片不落盘(self):
        from favsentinel import desktop_widgets
        from favsentinel.desktop_widgets import CoverStore, _CoverJob

        class FakeResponse:
            status = 200
            headers = {"Content-Type": "text/html", "Content-Length": "1024"}

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return False

            def read(self, _limit):
                return b"<html>not an image</html>" * 64

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory) / "cache", limit=2)
            path = Path(directory) / "deep" / "BV1.jpg"
            job = _CoverJob("BV1", "https://example.invalid/1.jpg", path, store, store._epoch)
            self.assertTrue(job._write(_png_bytes()))
            self.assertTrue(path.exists())
            bad = Path(directory) / "bad.jpg"
            job = _CoverJob("BV2", "https://example.invalid/2.jpg", bad, store, store._epoch)
            with patch.object(desktop_widgets.urllib.request, "urlopen", return_value=FakeResponse()):
                job.run()
            self.assertFalse(bad.exists(), "Content-Type 不是图片就不该落盘")

    def test_坏缓存只删缓存目录_不删留证(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            cache = Path(directory) / "cache"
            evidence = Path(directory) / "evidence"
            evidence.mkdir()
            (evidence / "BV1.jpg").write_bytes(b"broken evidence")
            store = CoverStore(cache, fallback_dir=evidence)
            (cache / "BV2.jpg").write_bytes(b"broken cache")
            self.assertIsNone(store.pixmap("BV1"))
            self.assertTrue((evidence / "BV1.jpg").exists(), "留证目录是证据，不能顺手删")
            self.assertIsNone(store.pixmap("BV2"))
            self.assertFalse((cache / "BV2.jpg").exists(), "缓存里的坏图要删掉重取")

    # ---- 修复 5：失败 10 分钟后可重试 ----

    def test_transient_failure_is_retried_after_ttl(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=1)
            store._failed["BVold"] = time.time() - 601
            store._failed["BVfresh"] = time.time()
            with patch.object(store, "_drain"):
                store.request("BVold", "https://example.invalid/old.jpg")
                store.request("BVfresh", "https://example.invalid/fresh.jpg")
            self.assertIn("BVold", store._queued)
            self.assertNotIn("BVfresh", store._queued)

    # ---- 修复 6：内存缓存最多 200 张 ----

    def test_memory_cache_is_bounded(self):
        from PySide6.QtGui import QPixmap
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=1)
            for index in range(205):
                store._remember(f"BV{index}", QPixmap(2, 2))
            self.assertEqual(len(store._memory), 200)
            self.assertNotIn("BV0", store._memory)
            self.assertIn("BV204", store._memory)

    def test_memory_cache_is_bounded_by_bytes(self):
        from PySide6.QtGui import QPixmap
        from favsentinel.desktop_widgets import MAX_MEMORY_BYTES, CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=1)
            big = QPixmap(3000, 3000)  # ≈36MB/张
            for index in range(6):
                store._remember(f"BV{index}", big)
            self.assertLess(len(store._memory), 6, "按字节数淘汰，不能只按张数")
            self.assertLessEqual(store._memory_bytes, MAX_MEMORY_BYTES)
            self.assertIn("BV5", store._memory, "最新的留着")

    # ---- 修复 7：三个小缺陷 ----

    def test_disabled_switch_uses_grey_track(self):
        from PySide6.QtGui import QColor, QImage
        from favsentinel.desktop_widgets import Switch

        switch = Switch(True)
        switch._offset = 1.0
        switch.setEnabled(False)
        image = QImage(38, 22, QImage.Format.Format_ARGB32)
        image.fill(QColor("#000000"))
        switch.render(image)
        self.assertEqual(image.pixelColor(10, 11), QColor("#E3E5E7"))

    def test_grid_separates_status_from_cover(self):
        from favsentinel.desktop_widgets import VideoCard, VideoStatus

        for state, expected in (("removed", "正常"), ("missing", "待核实")):
            card = VideoCard({"bvid": "BV1", "title": "示例", "state": state}, width=260)
            self.addCleanup(card.deleteLater)
            self.assertEqual([label.accessibleName() for label in card.findChildren(VideoStatus)],
                             [expected, "未备份"])
            self.assertEqual(card.cover.findChildren(VideoStatus), [])

    def test_detail_dialog_hides_state_reason_for_present_video(self):
        from PySide6.QtWidgets import QLabel
        from favsentinel.desktop_widgets import VideoDetailDialog

        present = VideoDetailDialog({"bvid": "BV1", "state": "present", "avail_code": None})
        self.addCleanup(present.deleteLater)
        texts = [label.text() for label in present.findChildren(QLabel)]
        self.assertNotIn("状态依据", texts)

        missing = VideoDetailDialog({"bvid": "BV2", "state": "missing", "avail_code": -404})
        self.addCleanup(missing.deleteLater)
        self.assertIn("状态依据", [label.text() for label in missing.findChildren(QLabel)])

    # ---- 关窗卡顿：停池、超时、翻页撤单、留证回退 ----

    def test_stop_clears_queue_and_blocks_new_requests(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=3)
            store._queue.append(("BV1", "https://example.invalid/1.jpg"))
            store._queued.add("BV1")
            store.stop()
            self.assertFalse(store.enabled)
            self.assertEqual(list(store._queue), [])
            self.assertEqual(store._queued, set())
            store.request("BV2", "https://example.invalid/2.jpg")
            self.assertEqual(list(store._queue), [], "停止后不许再排队")

    def test_prune_drops_covers_from_other_pages(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as directory:
            store = CoverStore(Path(directory), limit=3)
            for bvid in ("BVold1", "BVold2", "BVkeep"):
                store._queue.append((bvid, f"https://example.invalid/{bvid}.jpg"))
                store._queued.add(bvid)
            store.prune(["BVkeep"])
            self.assertEqual(list(store._queue), [("BVkeep", "https://example.invalid/BVkeep.jpg")])
            self.assertEqual(store._queued, {"BVkeep"})

    def test_cover_falls_back_to_evidence_directory(self):
        from favsentinel.desktop_widgets import CoverStore

        with tempfile.TemporaryDirectory() as cache, tempfile.TemporaryDirectory() as evidence:
            Path(evidence, "BVevi.jpg").write_bytes(_png_bytes())
            store = CoverStore(Path(cache), enabled=False, limit=1, fallback_dir=Path(evidence))
            self.assertEqual(store.path_for("BVevi"), Path(evidence) / "BVevi.jpg")
            self.assertIsNotNone(store.pixmap("BVevi"), "留证目录已有封面就别再下一遍")
            self.assertEqual(store.path_for("BVmiss"), Path(cache) / "BVmiss.jpg")
            self.assertIsNone(store.pixmap("BVmiss"))



if __name__ == "__main__":
    unittest.main()
