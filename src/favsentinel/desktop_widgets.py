"""桌面组件、视频详情、封面绘制与缓存。"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
import urllib.request
from collections import OrderedDict, deque
from datetime import datetime
from pathlib import Path

from .fileutil import atomic_write_bytes, looks_like_image

from PySide6.QtCore import (
    QEvent,
    QObject,
    QPointF,
    QRectF,
    QRunnable,
    QSize,
    Qt,
    QThreadPool,
    QTimer,
    QUrl,
    Signal,
)
from PySide6.QtGui import (
    QColor,
    QDesktopServices,
    QFont,
    QFontMetrics,
    QIcon,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPixmap,
)
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QDialog,
    QFrame,
    QGraphicsDropShadowEffect,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMenu,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QStyledItemDelegate,
    QToolTip,
    QVBoxLayout,
    QWidget,
)

from . import api, hostenv, theme
from .desktop_common import BACKUP_LABELS
from .backup import human_size as fmt_bytes  # 与 CLI、下载日志同一套字节格式化
from .theme import STATE_LABEL, STATE_TONE, apply_theme  # noqa: F401  （desktop.py 从这里导入，保持旧入口）


VERIFY_REASON = {
    -404: "接口回答：稿件不存在",
    -403: "接口回答：无权访问",
    62002: "接口回答：稿件不可见",
    0: "视频还在，只是不在这个收藏夹里",
}

TONES = theme.TONES

FILE_KIND_LABEL = {
    "merged": "合并后的视频",
    "merged_audio": "合并后的音频",
    "video_track": "视频轨",
    "audio_track": "音频轨",
    "incomplete": "不完整的备份",
    "archive": "下载账本登记",
    "other": "其他文件",
}


# ---- 小工具 ---------------------------------------------------------------





def fmt_ts(value) -> str:
    """时间戳 / ISO 字符串 → 本地时间 `YYYY-MM-DD HH:MM`。"""
    if not value:
        return "—"
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(value).strftime("%Y-%m-%d %H:%M")
        except (OverflowError, OSError, ValueError):
            return str(value)
    text = str(value)
    try:
        return datetime.fromisoformat(text).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return text.replace("T", " ")[:16]


def fmt_duration(seconds) -> str:
    """时长秒数 → `12:34` / `1:02:03`。"""
    if seconds in (None, ""):
        return "—"
    try:
        total = int(seconds)
    except (TypeError, ValueError):
        return "—"
    if total < 0:
        return "—"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def online_state(video: dict) -> str:
    """removed 是已核实仍可访问、但已离开收藏夹的视频。"""
    state = video.get("state")
    return "present" if state == "removed" else state or ""


def _membership_label(video: dict) -> str:
    if video.get("in_favlist") is None:
        return "未知"
    return "收藏中" if video["in_favlist"] else "已移出收藏夹"


def video_state_reason(video: dict) -> str:
    """未进行单条核实时，avail_code 可能仍是旧状态的核实记录。"""
    state = video.get("state")
    if state == "present":
        return "仍在收藏夹里"
    if state == "removed":
        return VERIFY_REASON[0]
    if state == "missing":
        return "这次没能核实，下次扫描时会再试"
    if state == "unavailable":
        if video.get("attr") is not None:
            return "收藏夹列表已将视频标为失效"
        if video.get("in_favlist"):
            return "此前已标为失效，仍在收藏夹中"
        code = video.get("avail_code")
        if code in VERIFY_REASON and code != 0:
            return f"上次核实：{VERIFY_REASON[code]}"
        return "此前已标为失效"
    return "状态未知"


def _xdg_open(target: str) -> bool:
    """冻结态用 xdg-open 打开，避免外部程序继承 AppImage/PyInstaller 的库路径。"""
    if not getattr(sys, "frozen", False):
        return False
    exe = shutil.which("xdg-open")
    if not exe:
        return False
    try:
        subprocess.Popen(
            [exe, target],
            env=hostenv.host_env(),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return False
    return True


def open_local_path(path) -> tuple[bool, str]:
    """用系统默认程序打开文件/目录。返回 (是否成功, 人话说明)。"""
    if not path:
        return False, "没有可打开的路径"
    target = Path(str(path)).expanduser()
    if not target.exists():
        return False, f"路径不存在：{target}"
    if sys.platform == "win32":
        try:
            os.startfile(str(target))  # type: ignore[attr-defined]
            return True, str(target)
        except OSError:
            pass
        if QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
            return True, str(target)
        return False, f"系统没有打开这个路径：{target}"
    if _xdg_open(str(target)) or QDesktopServices.openUrl(QUrl.fromLocalFile(str(target))):
        return True, str(target)
    return False, f"系统没有打开这个路径：{target}"


def open_url(url: str) -> bool:
    """打开外部链接；Linux 冻结态走 xdg-open 避免带入捆绑库，Windows 直接走系统默认浏览器。"""
    if sys.platform == "win32":
        return bool(QDesktopServices.openUrl(QUrl(str(url))))
    return _xdg_open(str(url)) or bool(QDesktopServices.openUrl(QUrl(str(url))))


def make_app_icon(size: int = 64) -> QPixmap:
    """程序图标（爱心盾牌），纯代码绘制，不依赖图片资源。"""
    return theme.app_icon(size)


def clear_layout(layout) -> None:
    """清空布局里的子部件（连带从父窗口摘掉）。"""
    if layout is None:
        return
    while layout.count():
        item = layout.takeAt(0)
        widget = item.widget()
        if widget is not None:
            widget.setParent(None)
            widget.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                clear_layout(sub)
                sub.deleteLater()


def elide(text: str, font: QFont, width: int, mode=Qt.TextElideMode.ElideRight) -> str:
    if width <= 0:
        return text
    return QFontMetrics(font).elidedText(str(text), mode, width)


# ---- 基础积木 -------------------------------------------------------------


class Card(QFrame):
    """白底圆角卡片，内容放进 `body` 布局。可选右上角动作区。"""

    def __init__(self, title: str = "", hint: str = "", parent=None, accent: str = ""):
        super().__init__(parent)
        self.setObjectName("card")
        self.body = QVBoxLayout(self)
        self.body.setContentsMargins(18, 16, 18, 16)
        self.body.setSpacing(10)
        self.accent_label = None
        if title:
            row = QHBoxLayout()
            row.setSpacing(8)
            if accent:
                dot = QFrame()
                dot.setFixedSize(3, 15)
                dot.setStyleSheet(f"background:{accent}; border-radius:2px;")
                row.addWidget(dot)
            self.accent_label = QLabel(title)
            self.accent_label.setObjectName("cardTitle")
            row.addWidget(self.accent_label)
            row.addStretch(1)
            holder = QWidget()
            holder.setLayout(row)
            holder.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
            self.body.addWidget(holder)
        if hint:
            hint_label = QLabel(hint)
            hint_label.setObjectName("muted")
            hint_label.setWordWrap(True)
            self.body.addWidget(hint_label)


class Badge(QLabel):
    """语义色小标签（B 站式 4px 小圆角）。"""

    def __init__(self, text: str = "", tone: str = "muted", parent=None):
        super().__init__(text, parent)
        self.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.set_tone(tone)

    def set_tone(self, tone: str, text: str | None = None) -> None:
        if text is not None:
            self.setText(text)
        bg, fg, border = TONES.get(tone, TONES["muted"])
        self.setStyleSheet(
            "QLabel {"
            f"background:{bg}; color:{fg}; border:1px solid {border};"
            "border-radius:4px; padding:1px 6px; font-size:11.5px;"
            "}"
        )


class ItemTooltipDelegate(QStyledItemDelegate):
    """表格列宽不够时，鼠标停在单元格上弹出完整文字。"""

    def helpEvent(self, event, view, option, index):
        if event.type() == QEvent.Type.ToolTip and index.isValid():
            text = str(index.data(Qt.ItemDataRole.DisplayRole) or "")
            if text:
                metrics = QFontMetrics(option.font)
                if metrics.horizontalAdvance(text) > option.rect.width() - 14:
                    QToolTip.showText(event.globalPos(), text, view)
                    return True
        return super().helpEvent(event, view, option, index)


class _EmptyMark(QWidget):
    """空态插图：一个浅灰的圆角「空盒子」，不看字体脸色。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(62, 50)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        rect = QRectF(3.5, 5.5, 55, 39)
        pen = QPen(QColor("#C9CCD0"))
        pen.setWidthF(2.0)
        painter.setPen(pen)
        painter.setBrush(QColor("#FAFBFC"))
        painter.drawRoundedRect(rect, 8, 8)
        painter.setBrush(QColor("#E3E5E7"))
        painter.setPen(Qt.PenStyle.NoPen)
        for index, width in enumerate((24.0, 16.0)):
            painter.drawRoundedRect(QRectF(16.0 + index * 0.0, 18.0 + index * 9.5, width, 3.6), 1.8, 1.8)
        painter.end()


class EmptyState(QWidget):
    """列表没数据时的空态：一句主文案 + 一句引导，可选图标。"""

    def __init__(self, text: str, hint: str = "", parent=None, min_height: int = 180):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(20, 28, 20, 28)
        layout.setSpacing(6)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        mark = _EmptyMark()
        layout.addWidget(mark, 0, Qt.AlignmentFlag.AlignHCenter)
        self.text_label = QLabel(text)
        self.text_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.text_label.setStyleSheet(f"color:{theme.TEXT_2}; font-size:14px; background:transparent;")
        layout.addWidget(self.text_label)
        if hint:
            hint_label = QLabel(hint)
            hint_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            hint_label.setWordWrap(True)
            hint_label.setStyleSheet(f"color:{theme.TEXT_3}; font-size:12px; background:transparent;")
            layout.addWidget(hint_label)
        self.setMinimumHeight(min_height)


class BiliCheckBox(QCheckBox):
    """自绘复选框：16px 圆角方框，选中后紫底白勾。"""

    BOX = 16

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._hover = False

    def sizeHint(self) -> QSize:
        fm = QFontMetrics(self.font())
        width = self.BOX + (8 + fm.horizontalAdvance(self.text()) if self.text() else 0)
        return QSize(width, max(self.BOX, fm.height()) + 4)

    def minimumSizeHint(self) -> QSize:
        return self.sizeHint()

    def enterEvent(self, event):
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        box = QRectF(0.5, (self.height() - self.BOX) / 2, self.BOX, self.BOX)
        checked = self.isChecked()
        enabled = self.isEnabled()
        if checked:
            fill = QColor(theme.ACCENT if enabled else theme.ACCENT_DISABLED)
            border = fill
        else:
            fill = QColor(theme.CARD if enabled else theme.GREY_SOFT)
            border = QColor(theme.ACCENT if self._hover and enabled else ("#D5D8DC" if enabled else theme.LINE))
        painter.setPen(QPen(border, 1.2))
        painter.setBrush(fill)
        painter.drawRoundedRect(box, 4, 4)
        if checked:
            pen = QPen(QColor("#FFFFFF"), 1.9)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            path = QPainterPath()
            base = box.topLeft()
            path.moveTo(base + QPointF(4.0, 8.2))
            path.lineTo(base + QPointF(7.0, 11.2))
            path.lineTo(base + QPointF(12.2, 4.6))
            painter.drawPath(path)
        if self.text():
            color = theme.TEXT if enabled else theme.TEXT_3
            painter.setPen(QColor(color))
            rect = QRectF(self.BOX + 8, 0, self.width() - self.BOX - 8, self.height())
            painter.drawText(rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), self.text())
        painter.end()


class Switch(QWidget):
    """小开关（B 站 App 那种胶囊拨动开关）。"""

    toggled = Signal(bool)

    def __init__(self, checked: bool = False, parent=None, tooltip: str = ""):
        super().__init__(parent)
        self._checked = bool(checked)
        self._hover = False
        self._offset = 1.0 if self._checked else 0.0
        self._anim = QTimer(self)
        self._anim.setInterval(12)
        self._anim.timeout.connect(self._step)
        self.setFixedSize(38, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        if tooltip:
            self.setToolTip(tooltip)

    def isChecked(self) -> bool:
        return self._checked

    def setChecked(self, value: bool) -> None:
        value = bool(value)
        if value == self._checked:
            return
        self._checked = value
        self._anim.start()

    def toggle(self) -> None:
        self.setChecked(not self._checked)
        self.toggled.emit(self._checked)

    def _step(self) -> None:
        target = 1.0 if self._checked else 0.0
        delta = target - self._offset
        if abs(delta) < 0.12:
            self._offset = target
            self._anim.stop()
        else:
            self._offset += delta * 0.35
        self.update()

    def enterEvent(self, event):
        self._hover = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._hover = False
        self.update()
        super().leaveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.toggle()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        track = QRectF(0.5, 1.5, self.width() - 1, self.height() - 3)
        if not self.isEnabled():
            # 禁用态：灰轨道、不高亮；旋钮照旧画白
            color = QColor("#E3E5E7")
        else:
            off = QColor("#D8DBDF")
            on = QColor(theme.ACCENT)
            if self._hover:
                off = QColor("#C7CBD0")
                on = QColor(theme.ACCENT_HOVER)
            color = QColor(
                int(off.red() + (on.red() - off.red()) * self._offset),
                int(off.green() + (on.green() - off.green()) * self._offset),
                int(off.blue() + (on.blue() - off.blue()) * self._offset),
            )
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(color)
        painter.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        knob = 16.0
        x = 3.0 + self._offset * (self.width() - knob - 6.0)
        painter.setBrush(QColor("#FFFFFF"))
        painter.drawEllipse(QRectF(x, (self.height() - knob) / 2, knob, knob))
        painter.end()


# ---- 封面 -----------------------------------------------------------------


def _looks_like_image(data: bytes) -> bool:
    """兼容旧引用；实现在 fileutil，scan 与桌面端共用同一套格式识别。"""
    return looks_like_image(data)


class _CoverJob(QRunnable):
    """后台取一张封面并落盘；结果用信号交回 GUI 线程（QPixmap 不能在工作线程造）。"""

    def __init__(self, bvid: str, url: str, path: Path, store: "CoverStore", epoch: int | None = None) -> None:
        super().__init__()
        self.bvid = bvid
        self.url = url
        self.path = path
        self.store = store
        self.epoch = store._epoch if epoch is None else epoch

    def run(self) -> None:
        try:
            request = urllib.request.Request(
                self.url,
                headers={
                    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) favsentinel",
                    "Referer": "https://www.bilibili.com/",
                },
            )
            limit = 2 * 1024 * 1024
            # 4 秒够取一张封面；超时再长，关窗时线程池析构会跟着卡住
            ctx = api.ssl_context()
            open_kw = {"context": ctx} if ctx is not None else {}
            with urllib.request.urlopen(request, timeout=4, **open_kw) as response:
                content_type = (response.headers.get("Content-Type") or "").split(";")[0].strip().lower()
                if content_type and not content_type.startswith("image/"):
                    raise ValueError(f"封面返回的不是图片（{content_type}）")
                declared = int(response.headers.get("Content-Length") or 0)
                if declared > limit:
                    # 超上限的图不落盘：写半张缓存只会变成一个永远解不开的坏文件
                    raise ValueError(f"封面太大（{declared} 字节），跳过")
                data = response.read(limit + 1)
            if len(data) < 512:
                raise ValueError("封面太小，可能不是图片")
            if len(data) > limit:
                raise ValueError("封面超过 2 MiB，跳过")
            if not _looks_like_image(data):
                raise ValueError("封面数据不是可识别的图片")
            if not self._write(data):
                # 代次已变（用户清了缓存或关了联网）：结果作废，不落盘
                self._report(None, "缓存已清理")
                return
            self._report(data, None)
        except Exception as exc:  # noqa: BLE001 - 封面失败不影响主流程
            self._report(None, str(exc))

    def _write(self, data: bytes) -> bool:
        """落盘；代次对不上（清缓存/关联网后）就不写，返回 False。"""
        if self.store._epoch != self.epoch:
            return False
        # 同目录 tmp + replace：写一半失败也不会留下能当缓存读的半张图
        atomic_write_bytes(self.path, data)
        return True

    def _report(self, data, error) -> None:
        """回传结果；窗口已关（信号源被销毁）时安静退出。"""
        try:
            self.store._done.emit(self.bvid, data, error, self.epoch)
        except RuntimeError:
            pass


MAX_MEMORY_BYTES = 128 * 1024 * 1024


class CoverStore(QObject):
    """封面懒加载：内存 + 磁盘缓存，后台线程池下载。

    ``enabled=False`` 时完全不联网，只读已有缓存（「只看本地」模式）。
    """

    ready = Signal(str)
    _done = Signal(str, object, object, int)   # bvid, bytes|None, error|None, 代次

    def __init__(
        self, cache_dir: Path, enabled: bool = True, limit: int = 3, parent=None, fallback_dir: Path | None = None
    ):
        super().__init__(parent)
        self.cache_dir = Path(cache_dir)
        # 留证目录里已有同一张封面（失效视频的证据），找图时先看它，别重复下一遍
        self.fallback_dir = Path(fallback_dir) if fallback_dir is not None else None
        try:
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        self._enabled = bool(enabled)
        self._epoch = 0
        self.limit = limit
        self._pool = QThreadPool(self)
        self._pool.setMaxThreadCount(limit)
        self._memory: OrderedDict[str, QPixmap] = OrderedDict()
        self._memory_bytes = 0  # 按像素估算，防止 200 张 1080p 封面吃掉 1.6GB
        # 按代次记在途/排队：清缓存后再回来的旧任务不能扣新代次的并发额度
        self._pending: dict[int, set[str]] = {}
        self._queue: deque[tuple[str, str]] = deque()
        self._queued: set[str] = set()
        self._failed: dict[str, float] = {}
        self._inflight: dict[int, set[str]] = {}
        self._done.connect(self._on_done)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @enabled.setter
    def enabled(self, value: bool) -> None:
        value = bool(value)
        if value == self._enabled:
            return
        self._enabled = value
        if not value:
            # 关掉联网：排队的不再发，在途结果靠代次作废（不落盘）
            self._queue.clear()
            self._queued.clear()
            self._epoch += 1

    def path_for(self, bvid: str) -> Path:
        path = self.cache_dir / f"{bvid}.jpg"
        if path.exists() or self.fallback_dir is None:
            return path
        alt = self.fallback_dir / f"{bvid}.jpg"
        return alt if alt.exists() else path

    def pixmap(self, bvid: str) -> QPixmap | None:
        if bvid in self._memory:
            self._memory.move_to_end(bvid)
            return self._memory[bvid]
        path = self.path_for(bvid)
        if path.exists():
            data = QPixmap(str(path))
            if not data.isNull():
                self._remember(bvid, data)
                return data
            # 缓存文件被截断（下到一半断电/磁盘满）：只删缓存，不能删留证目录里的证据
            if path.parent == self.cache_dir:
                try:
                    path.unlink()
                except OSError:
                    pass
        return None

    @staticmethod
    def _pixmap_bytes(pixmap: QPixmap) -> int:
        return int(pixmap.width()) * int(pixmap.height()) * 4

    def _remember(self, bvid: str, pixmap: QPixmap) -> None:
        """内存缓存最多 200 张、约 128MB；超了从最旧的丢（封面是缓存，丢了会重读盘）。"""
        old = self._memory.pop(bvid, None)
        if old is not None:
            self._memory_bytes -= self._pixmap_bytes(old)
        self._memory[bvid] = pixmap
        self._memory.move_to_end(bvid)
        self._memory_bytes += self._pixmap_bytes(pixmap)
        while self._memory and (len(self._memory) > 200 or self._memory_bytes > MAX_MEMORY_BYTES):
            _old_key, old_pixmap = self._memory.popitem(last=False)
            self._memory_bytes -= self._pixmap_bytes(old_pixmap)

    def clear(self) -> int:
        """清空磁盘与内存缓存，返回删掉的图片数。"""
        removed = 0
        try:
            for path in self.cache_dir.glob("*.jpg"):
                try:
                    path.unlink()
                    removed += 1
                except OSError:
                    continue
        except OSError:
            pass
        self._epoch += 1   # 在途任务的结果作废，不会再写回磁盘
        self._memory.clear()
        self._memory_bytes = 0
        self._failed.clear()
        self._queue.clear()
        self._queued.clear()
        self._pending.clear()
        self._inflight.clear()
        return removed

    def stop(self) -> None:
        """关窗：不再联网、清空排队并丢掉线程池里没跑的活，否则析构要等 urlopen 超时。"""
        self.enabled = False
        self._queue.clear()
        self._queued.clear()
        self._pool.clear()

    def stats(self) -> tuple[int, int]:
        """本机缓存了多少张封面、共多少字节。"""
        files = 0
        size = 0
        for path in self.cache_dir.glob("*.jpg"):
            files += 1
            try:
                size += path.stat().st_size
            except OSError:
                continue
        return files, size

    def _prune_failed(self) -> None:
        """失败只拉黑 10 分钟：一次瞬时失败不该让这张封面永远不再重试。"""
        cutoff = time.time() - 600
        for key in [key for key, when in self._failed.items() if when < cutoff]:
            del self._failed[key]

    def prune(self, keep) -> None:
        """翻页后旧页封面没人看了：排队里只留当前页的，别白占下载线程。"""
        keep = {str(bvid) for bvid in keep}
        self._queue = deque(item for item in self._queue if item[0] in keep)
        self._queued &= keep

    def request(self, bvid: str, url: str) -> QPixmap | None:
        """有缓存就返回，没有就排队；返回 None 表示图还没到手。"""
        self._prune_failed()
        if not bvid:
            return None
        if bvid in self._memory:
            return self.pixmap(bvid)
        if bvid in self._pending.get(self._epoch, ()) or bvid in self._queued:
            return None
        if bvid in self._failed:
            return None
        # 展示路径只探一次盘：拿不到就直接排队，_drain 不再重复 stat
        pixmap = self.pixmap(bvid)
        if pixmap is not None:
            return pixmap
        if not url or not self.enabled:
            return None
        clean = str(url)
        if clean.startswith("http://"):
            clean = "https://" + clean[len("http://"):]
        self._queue.append((bvid, clean))
        self._queued.add(bvid)
        self._drain(probed={bvid})
        return None

    def _drain(self, probed: set[str] | None = None) -> None:
        """按并发上限启动队列里的请求；超出的留在队列里，等上一批完成。"""
        if not self.enabled:
            return
        probed = probed or set()
        pending = self._pending.setdefault(self._epoch, set())
        inflight = self._inflight.setdefault(self._epoch, set())
        while self._queue and len(inflight) < self.limit:
            bvid, url = self._queue.popleft()
            self._queued.discard(bvid)
            if bvid in self._memory or bvid in pending or bvid in self._failed:
                continue
            if bvid not in probed and self.pixmap(bvid) is not None:
                continue
            pending.add(bvid)
            inflight.add(bvid)
            # 写目标永远在 cache_dir：path_for 只用于读取回退的留证目录
            self._pool.start(_CoverJob(bvid, url, self.cache_dir / f"{bvid}.jpg", self, self._epoch))

    def _on_done(self, bvid: str, data, error, epoch: int) -> None:
        """在 GUI 线程收尾：解码图片、更新缓存、通知卡片。"""
        for buckets in (self._pending, self._inflight):
            buckets.get(epoch, set()).discard(bvid)
            if not buckets.get(epoch):
                buckets.pop(epoch, None)
        if epoch != self._epoch:
            # 清缓存/关联网之后才回来的旧结果：忽略，既不进内存也不记为失败
            self._drain()
            return
        if data:
            pixmap = QPixmap()
            if pixmap.loadFromData(data):
                self._remember(bvid, pixmap)
                self.ready.emit(bvid)
                self._drain()
                return
        self._failed[bvid] = time.time()
        self._drain()


def fill_pixmap(painter: QPainter, pixmap: QPixmap, widget: QWidget) -> None:
    """封面按比例填满控件并居中；按逻辑尺寸算偏移，HiDPI 下才不会偏出画框。"""
    ratio = widget.devicePixelRatioF()
    scaled = pixmap.scaled(
        widget.size() * ratio,
        Qt.AspectRatioMode.KeepAspectRatioByExpanding,
        Qt.TransformationMode.SmoothTransformation,
    )
    scaled.setDevicePixelRatio(ratio)
    logical = scaled.deviceIndependentSize()
    painter.drawPixmap(
        QPointF((widget.width() - logical.width()) / 2, (widget.height() - logical.height()) / 2),
        scaled,
    )


def paint_cover_placeholder(painter, center, scale=1.0):
    painter.save()
    painter.setPen(QPen(QColor("#b0b3c1"), 1.5))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.translate(center)
    painter.scale(scale, scale)
    painter.drawRoundedRect(-11, -8, 22, 17, 3, 3)
    painter.drawEllipse(QPointF(-4, -2), 1.5, 1.5)
    painter.drawPolyline([QPointF(-6, 5), QPointF(3, -3), QPointF(10, 4)])
    painter.restore()


class CoverThumb(QWidget):
    """16:9 圆角封面：图片按比例填满裁切；没图时画浅灰色占位。"""

    clicked = Signal()

    def __init__(self, parent=None, ratio: float = 16 / 9):
        super().__init__(parent)
        self._pixmap: QPixmap | None = None
        self._ratio = ratio
        self.setMinimumHeight(60)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def heightForWidth(self, width: int) -> int:
        return max(40, int(width / self._ratio))

    def hasHeightForWidth(self) -> bool:
        return True

    def sizeHint(self) -> QSize:
        return QSize(240, int(240 / self._ratio))

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
            # 接受事件，别冒泡给 VideoCard，否则同一张卡片会弹两次详情
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(0, 0, self.width(), self.height())
        radius = 6.0
        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setClipPath(path)

        if self._pixmap is not None and not self._pixmap.isNull():
            fill_pixmap(painter, self._pixmap, self)
        else:
            painter.fillRect(rect, QColor(theme.GREY_SOFT))
            paint_cover_placeholder(painter, rect.center(), 1.6)

        painter.setClipping(False)
        painter.end()


# ---- 视频卡片 -------------------------------------------------------------


_ONLINE = {
    "present": ("dot", theme.TEXT_3),
    "unavailable": ("alert", theme.RED),
    "missing": ("clock", theme.TEXT_3),
}
_LOCAL = {
    "backed_up": ("check", theme.TEXT),
    "offline": ("alert", theme.ORANGE),
    "verify": ("clock", theme.ORANGE),
    "incomplete": ("alert", theme.ORANGE),
    "none": ("circle", theme.TEXT_3),
}


def _backup_status(video):
    return video.get("backup_status") or ("backed_up" if video.get("backed_up") else "none")


def _critical(video):
    return not video.get("archived_at") and video.get("state") == "unavailable" and _backup_status(video) == "none"


def _status(video, column):
    if column == 1:
        state = online_state(video)
        style = _ONLINE["present"] if video.get("archived_at") else _ONLINE.get(state, _ONLINE["present"])
        return theme.STATE_LABEL.get(state, "未知"), *style
    status = _backup_status(video)
    icon, color = _LOCAL.get(status, _LOCAL["none"])
    if video.get("archived_at"):
        icon, color = "circle", theme.TEXT_3
    return BACKUP_LABELS.get(status, "未知"), icon, theme.RED if _critical(video) else color


def _draw_status(painter, rect, status, size=18):
    text, icon, color = status
    painter.save()
    painter.translate(rect.left() + 20, rect.top() + rect.height() / 2)
    pen = QPen(QColor(color), 1.9, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    if icon == "dot":
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#a4a7b0"))
        painter.drawEllipse(QPointF(-3, 0), 5, 5)
    elif icon == "check":
        pen.setColor(QColor(theme.GREEN))
        pen.setWidthF(2.5)
        painter.setPen(pen)
        painter.drawPolyline([QPointF(-8, 0), QPointF(-2.5, 5.5), QPointF(9, -6)])
    else:
        painter.drawEllipse(QPointF(), 9, 9)
        if icon == "clock":
            painter.drawPolyline([QPointF(0, -5), QPointF(), QPointF(4, 2.5)])
        elif icon == "alert":
            painter.drawLine(0, -5, 0, 1)
            painter.drawPoint(0, 5)
    painter.restore()
    font = painter.font()
    font.setPixelSize(size)
    painter.setFont(font)
    painter.setPen(QColor(color))
    painter.drawText(rect.adjusted(38 if icon != "dot" else 33, 0, 0, 0),
                     Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft, text)


class VideoStatus(QWidget):
    """同一套图标、文字与风险颜色用于表格、卡片和详情。"""

    def __init__(self, video, column, size=16):
        super().__init__()
        self.status = _status(video, column)
        self.size_px = size
        self.setAccessibleName(self.status[0])
        self.setMinimumWidth(size * len(self.status[0]) + 32)
        self.setFixedHeight(size + 12)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _draw_status(painter, self.rect().adjusted(-9, 0, 0, 0), self.status, self.size_px)


def archive_reason(video):
    return {"manual": "手动归档", "auto": "已移出收藏夹"}.get(video.get("archive_reason"), "未记录原因")


class VideoCard(QFrame):
    """网格卡片。标题和状态独立于封面，操作始终绑定到夹内记录。"""

    opened = Signal(str)
    context_requested = Signal(str, object)

    def __init__(self, video: dict, cover_store: CoverStore | None = None, width: int = 236, parent=None):
        super().__init__(parent)
        self.video = dict(video or {})
        self.bvid = str(self.video.get("bvid") or "")
        self._cover_store = cover_store
        self.setObjectName("videoCard")
        self.setFixedWidth(width)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        color = theme.RED_SOFT if _critical(video) else theme.CARD
        self.setStyleSheet(f"""
            QFrame#videoCard {{ background:{color}; border-radius:9px }}
            QFrame#videoCard:hover {{ background:{theme.ACCENT_SOFT} }}
        """)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 6)
        layout.setSpacing(6)
        self.cover = CoverThumb(self)
        self.cover.setFixedSize(width, int(width * 9 / 16))
        layout.addWidget(self.cover)
        self.cover.clicked.connect(lambda: self.opened.emit(self.bvid))

        title = str(video.get("title") or self.bvid or "无标题")
        heading = QHBoxLayout()
        heading.setContentsMargins(3, 0, 0, 0)
        self.title_label = QLabel()
        self.title_label.setTextFormat(Qt.TextFormat.PlainText)
        self.title_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.title_label.setStyleSheet("font-size:17px; font-weight:600; background:transparent")
        self.title_label.ensurePolished()
        self.title_label.setText(self._two_lines(" ".join(title.splitlines()), width - 51))
        self.title_label.setToolTip(title)
        heading.addWidget(self.title_label, 1)
        more = QPushButton(theme.nav_icon("more", 23), "")
        more.setFixedSize(34, 30)
        more.setIconSize(QSize(23, 23))
        more.setStyleSheet("padding:0; min-height:0; border:none; background:transparent")
        more.setAccessibleName("更多操作")
        more.clicked.connect(lambda: self.context_requested.emit(self.bvid, more.mapToGlobal(more.rect().bottomLeft())))
        heading.addWidget(more, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(heading)
        if video.get("show_folder") or video.get("archived_at"):
            folder = QLabel()
            folder.setTextFormat(Qt.TextFormat.PlainText)
            folder.setObjectName("muted")
            name = video.get("favlist_title") or str(video.get("media_id") or "")
            folder.setToolTip(name)
            folder.setText(elide(name, folder.font(), width - 14))
            layout.addWidget(folder)
        status = QHBoxLayout()
        status.setSpacing(12)
        if video.get("archived_at"):
            reason = QLabel(archive_reason(video))
            reason.setObjectName("muted")
            status.addWidget(reason)
            status.addStretch()
            restore = QPushButton("恢复显示")
            restore.setProperty("variant", "ghost")
            restore.clicked.connect(self.restore_requested)
            status.addWidget(restore)
        else:
            status.addWidget(VideoStatus(video, 1))
            status.addWidget(VideoStatus(video, 2))
            status.addStretch()
        layout.addLayout(status)
        self.setToolTip(self._meta_tooltip())

    restore_requested = Signal()

    def load_cover(self) -> None:
        """卡片真正显示时才取图；清缓存后重新打开页面也会重取。"""
        if self._cover_store is None or not self.bvid:
            return
        pixmap = self._cover_store.request(self.bvid, str(self.video.get("cover_url") or ""))
        if pixmap is not None:
            self.cover.set_pixmap(pixmap)

    def showEvent(self, event):
        super().showEvent(event)
        self.load_cover()

    def set_cover(self, pixmap: QPixmap) -> None:
        self.cover.set_pixmap(pixmap)

    def _two_lines(self, text: str, width: int) -> str:
        """按宽度切成两行，超出的用省略号。"""
        fm = QFontMetrics(self.title_label.font())
        first = elide(text, self.title_label.font(), width)
        if first == text:
            return text
        break_at = 0
        acc = 0
        for index, char in enumerate(text):
            acc += fm.horizontalAdvance(char)
            if acc > width:
                break_at = index
                break
        if break_at <= 0:
            return first
        line1 = text[:break_at]
        rest = text[break_at:]
        line2 = elide(rest, self.title_label.font(), width)
        return f"{line1}\n{line2}"

    def _meta_tooltip(self) -> str:
        rows = [
            str(self.video.get("title") or ""),
            f"BV 号：{self.bvid}",
            f"UP 主：{self.video.get('up_name') or '—'}",
            f"时长：{fmt_duration(self.video.get('duration'))}",
            f"收藏时间：{fmt_ts(self.video.get('fav_time'))}",
            f"线上状态：{STATE_LABEL.get(online_state(self.video), '未知')}",
            f"收藏夹：{self.video.get('favlist_title') or '—'}",
            f"收藏状态：{_membership_label(self.video)}",
        ]
        if self.video.get("state") != "present":
            rows.append(f"状态依据：{video_state_reason(self.video)}")
        return "\n".join(rows)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.opened.emit(self.bvid)
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event):
        self.context_requested.emit(self.bvid, event.globalPos())


# ---- 收藏夹卡片 -----------------------------------------------------------


class FavlistCover(QWidget):
    """收藏夹封面：16:9 圆角图，底部压一条「N 条视频」；无图时显示文件夹图标。"""

    clicked = Signal()

    def __init__(self, width: int = 200, parent=None):
        super().__init__(parent)
        self.setFixedSize(width, int(width * 9 / 16))
        self._pixmap: QPixmap | None = None
        self._total = 0
        self._placeholder = theme.nav_icon("folder", 36)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def set_pixmap(self, pixmap: QPixmap | None) -> None:
        self._pixmap = pixmap
        self.update()

    def set_total(self, total: int) -> None:
        self._total = max(0, int(total))
        self.update()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.clicked.emit()
        super().mouseReleaseEvent(event)

    def paintEvent(self, _event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform, True)
        rect = QRectF(0, 0, self.width(), self.height())
        path = QPainterPath()
        path.addRoundedRect(rect, 8, 8)
        painter.setClipPath(path)

        if self._pixmap is not None and not self._pixmap.isNull():
            fill_pixmap(painter, self._pixmap, self)
        else:
            painter.fillRect(rect, QColor(theme.ACCENT_SOFT))
            self._placeholder.paint(painter, self.rect(), Qt.AlignmentFlag.AlignCenter)

        # 底部渐变保证条数在任何封面上都读得清
        shade = QLinearGradient(0, self.height() * 0.45, 0, self.height())
        shade.setColorAt(0.0, QColor(0, 0, 0, 0))
        shade.setColorAt(1.0, QColor(0, 0, 0, 125))
        painter.fillRect(QRectF(0, self.height() * 0.45, self.width(), self.height() * 0.55), shade)
        label = f"{self._total} 条视频"
        font = QFont(self.font())
        font.setPixelSize(11)
        font.setBold(True)
        painter.setFont(font)
        text_rect = QRectF(10, self.height() - 23, self.width() - 20, 16)
        painter.setPen(QColor(0, 0, 0, 90))
        painter.drawText(text_rect.adjusted(0, 1, 0, 1), Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)
        painter.setPen(QColor("#FFFFFF"))
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)

        painter.setClipping(False)
        painter.setPen(QPen(QColor(theme.LINE), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(0.5, 0.5, -0.5, -0.5), 8, 8)
        painter.end()


def video_action_icon(name: str) -> QIcon:
    """紫色主操作上的白色线条图标。"""
    pixmap = QPixmap(48, 48)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.scale(2, 2)
    painter.setPen(QPen(QColor("white"), 1.8, Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    if name == "login":
        for x, y in ((3, 3), (15, 3), (3, 15)):
            painter.drawRoundedRect(x, y, 6, 6, 1, 1)
        painter.drawLine(15, 15, 15, 18)
        painter.drawLine(18, 21, 21, 21)
        painter.drawLine(21, 15, 21, 17)
    elif name == "download":
        painter.drawLine(12, 3, 12, 15)
        painter.drawPolyline([QPointF(7, 10), QPointF(12, 15), QPointF(17, 10)])
        painter.drawPolyline([QPointF(3, 15), QPointF(3, 20), QPointF(21, 20), QPointF(21, 15)])
    else:
        painter.drawPolygon([QPointF(2, 5), QPointF(10, 5), QPointF(13, 8), QPointF(22, 8),
                             QPointF(22, 20), QPointF(2, 20)])
    painter.end()
    return QIcon(pixmap)


class WelcomeMark(QWidget):
    """首次使用插图。所有内容随设备比例绘制，不依赖缓存或远程封面。"""

    def __init__(self):
        super().__init__()
        self.setFixedSize(212, 164)
        self.icon = make_app_icon(104)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#F0EEFE"))
        painter.drawEllipse(QRectF(25, 128, 164, 18))
        painter.setBrush(QColor("#AF9DF8"))
        painter.drawRoundedRect(30, 32, 71, 66, 10, 10)
        painter.drawRoundedRect(30, 43, 150, 92, 12, 12)
        for x, y, angle, sky, mountain in (
            (82, 60, -13, "#B4DEF9", "#86A4D6"), (132, 50, 11, "#FFDCC4", "#A28AE8")
        ):
            painter.save()
            painter.translate(x, y)
            painter.rotate(angle)
            painter.setBrush(QColor("white"))
            painter.drawRoundedRect(-41, -33, 82, 72, 6, 6)
            painter.setBrush(QColor(sky))
            painter.drawRoundedRect(-36, -28, 72, 54, 4, 4)
            painter.setBrush(QColor("white"))
            painter.drawEllipse(15, -20, 11, 11)
            painter.setBrush(QColor(mountain))
            painter.drawPolygon([QPointF(-36, 10), QPointF(-14, -13), QPointF(8, 9),
                                 QPointF(19, -3), QPointF(36, 14), QPointF(36, 26), QPointF(-36, 26)])
            painter.restore()
        gradient = QLinearGradient(0, 64, 0, 140)
        gradient.setColorAt(0, QColor("#E6DEFF"))
        gradient.setColorAt(1, QColor("#BEADFA"))
        painter.setBrush(gradient)
        painter.drawRoundedRect(26, 63, 158, 75, 12, 12)
        painter.drawPixmap(136, 94, 55, 55, self.icon)


class VideoDetailDialog(QDialog):
    """抽屉按当前夹内记录选择操作，不产生播放或预览请求。"""

    backup_requested = Signal(bool)
    locate_requested = Signal()
    check_requested = Signal()
    archive_requested = Signal(bool)
    settings_requested = Signal()
    sources_requested = Signal()

    def __init__(self, video: dict, backup_root: str = "", parent=None):
        super().__init__(parent)
        self.video = dict(video)
        self.backup_root = backup_root
        self.task_actions = []
        self.setWindowTitle("视频详情")
        if parent is not None:
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground)
            self.setStyleSheet("VideoDetailDialog {background:white; border-left:1px solid #DFE1EA}")
            shadow = QGraphicsDropShadowEffect(self)
            shadow.setBlurRadius(26)
            shadow.setColor(QColor(23, 24, 53, 27))
            shadow.setOffset(-5, 0)
            self.setGraphicsEffect(shadow)
        else:
            self.resize(680, 560)
        self._build()

    @staticmethod
    def _label(text, style="", wrap=False):
        label = QLabel()
        label.setTextFormat(Qt.TextFormat.PlainText)
        label.setText(str(text))
        if style:
            label.setStyleSheet(style)
        if wrap:
            label.setMinimumWidth(1)
            label.setWordWrap(True)
            label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        return label

    def _button(self, text, callback, variant="", *, task=False):
        button = QPushButton(text)
        if task:
            self.task_actions.append(button)
        button.setAutoDefault(False)
        if variant:
            button.setProperty("variant", variant)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.clicked.connect(lambda: callback())
        return button

    def _build(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(24, 16, 20, 14)
        outer.setSpacing(11)
        top = QHBoxLayout()
        top.addWidget(self._label("视频详情", "font-size:21px; font-weight:700"), 1)
        if self.video.get("archived_at"):
            top.addWidget(self._label("已归档", f"color:{theme.TEXT_3}"))
        close_btn = self._button("×", self.reject, "ghost")
        close_btn.setAccessibleName("关闭详情")
        close_btn.setStyleSheet(f"font-size:26px; color:{theme.TEXT_2}; padding:0 9px")
        top.addWidget(close_btn)
        outer.addLayout(top)
        self.scroll = QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("page")
        self.scroll.setWidget(content)
        outer.addWidget(self.scroll, 1)
        root = QVBoxLayout(content)
        root.setContentsMargins(0, 0, 6, 0)
        root.setSpacing(12)
        v = self.video
        self.thumb = CoverThumb()
        self.thumb.setFixedHeight(164)
        self.thumb.setCursor(Qt.CursorShape.ArrowCursor)
        store = getattr(self.parentWidget(), "_cover_store", None)
        cover = store.pixmap(v["bvid"]) if store and v.get("bvid") else None
        self.thumb.set_pixmap(cover)
        self.thumb.setVisible(cover is not None)
        root.addWidget(self.thumb)
        title = self._label(v.get("title") or v.get("bvid") or "无标题", "font-size:21px; font-weight:600", True)
        root.addWidget(title)
        muted = f"color:{theme.TEXT_3}; font-size:15px"
        if v.get("up_name"):
            root.addWidget(self._label(v["up_name"], muted, True))

        state = v.get("state")
        status = _backup_status(v)
        files = [item for item in v.get("backup_files", []) if item.get("kind") != "archive"]
        missing_file = status == "backed_up" and (not files or not all(self._exists(item) for item in files))
        verify_dir = v.get("verify_dir")
        try:
            source_offline = status == "verify" and verify_dir and not Path(verify_dir).is_dir()
        except OSError:
            source_offline = True
        if missing_file or source_offline:
            status = v["backup_status"] = "offline"
            v["backed_up"] = False
        statuses = QGridLayout()
        statuses.setVerticalSpacing(1)
        for col, label in enumerate(("线上状态", "本地备份")):
            statuses.addWidget(self._label(label, muted), 0, col)
            statuses.addWidget(VideoStatus(v, col + 1, 18), 1, col)
            statuses.setColumnStretch(col, 1)
        root.addLayout(statuses)
        divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background:{theme.LINE}")
        root.addWidget(divider)

        archived = bool(v.get("archived_at"))
        rows = [("收藏夹", v.get("favlist_title") or v.get("media_id") or "—"),
                ("收藏状态", _membership_label(v))]
        if archived:
            rows += [("归档原因", archive_reason(v)), ("归档时间", fmt_ts(v["archived_at"]))]
        if v.get("removed_at"):
            rows.append(("上次移出", fmt_ts(v["removed_at"])))
        if v.get("unavailable_at"):
            rows.append(("上次失效", fmt_ts(v["unavailable_at"])))
        elif v.get("fav_time"):
            rows.append(("收藏时间", fmt_ts(v["fav_time"])))
        if state in ("missing", "unavailable"):
            rows.append(("状态依据", video_state_reason(v)))
        grid = QGridLayout()
        grid.setHorizontalSpacing(20)
        grid.setVerticalSpacing(8)
        for i, (key, value) in enumerate(rows):
            grid.addWidget(self._label(key, muted), i, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(self._label(value, wrap=True), i, 1)
        grid.setColumnStretch(1, 1)
        root.addLayout(grid)

        downloadable = not archived and state == "present" and v.get("in_favlist", True)
        if status in ("verify", "incomplete", "offline"):
            notice = {
                "verify": "只找到下载记录\n目录可以访问，但没有找到视频文件。",
                "offline": "无法访问备份\n请检查磁盘连接和文件位置，然后重新检查。",
                "incomplete": "备份不完整\n请核对分 P 和音视频轨。",
            }[status]
            root.addWidget(self._label(notice, f"background:{theme.ORANGE_SOFT}; color:#97530B; "
                                       "border-radius:7px; padding:12px", True))
        elif status == "none" and not downloadable and not archived:
            root.addWidget(self._label("当前备份目录中没有找到这个视频。", muted, True))
        if v.get("download_error") and status != "backed_up" and not archived:
            root.addWidget(self._label("上次下载失败：" + str(v["download_error"]), muted, True))
        if files:
            root.addWidget(self._label("本地文件", "font-weight:600"))
            for item in files:
                root.addWidget(self._file_row(item))
            QTimer.singleShot(0, self, self._elide_file_labels)
        file_path = next((Path(item["path"]) for item in files if self._exists(item)), None)
        folder = v.get("verify_dir") if status == "verify" else str(file_path.parent) if file_path else ""
        if folder:
            path = QHBoxLayout()
            path.addWidget(self._label(folder, muted, True), 1)
            if status == "verify":
                path.addWidget(self._button("打开目录", lambda: self._open(folder), "ghost"))
            root.addLayout(path)
        if downloadable and status in ("none", "incomplete", "verify"):
            destination = QHBoxLayout()
            destination.addWidget(self._label("预计备份到" if v.get("destination_estimated") else "备份到", muted))
            destination.addWidget(self._label(v.get("destination") or "尚未设置", wrap=True), 1)
            destination.addWidget(self._button("更改", self.settings_requested.emit, "ghost"))
            root.addLayout(destination)
        root.addStretch()
        self.status_label = self._label("", muted, True)
        self.status_label.hide()
        outer.addWidget(self.status_label)

        actions = QHBoxLayout()
        actions.setSpacing(10)
        direct_download = downloadable and status in ("none", "incomplete")
        if not archived and not direct_download:
            archive_action = self._button("归档", lambda: self.archive_requested.emit(True), task=True)
            archive_action.setStyleSheet("font-size:16px; padding:0 21px; min-height:44px")
        hint = "归档会暂停此条自动备份，保留本地文件和 B 站收藏。"
        if archived:
            main = self._button("恢复显示", lambda: self.archive_requested.emit(False), "primary")
            hint = "仅恢复当前夹内的记录，不会重新收藏。"
        elif status == "backed_up":
            main = self._button("打开所在目录", lambda: self._open(folder), "primary")
        elif status == "offline":
            main = self._button("重新检查", self.check_requested.emit, "primary")
        elif status == "verify":
            main = self._button("定位已有文件", self.locate_requested.emit, "primary")
        elif downloadable:
            label = "补全备份" if status == "incomplete" else "重试备份" if v.get("download_error") else "立即备份此视频"
            main = self._button(label, lambda: self.backup_requested.emit(False), "primary")
            hint = "仅下载这一条，不改变收藏夹设置。"
        else:
            main = self._button("查找本地备份", self.locate_requested.emit, "primary")
        main.setStyleSheet("font-size:16px; padding:0 15px; min-height:44px")
        if not archived and status != "offline":
            main.setIcon(video_action_icon("download" if direct_download else "folder"))
            main.setIconSize(QSize(20, 20))
        if status != "backed_up" or archived:
            self.task_actions.append(main)
        actions.addWidget(main, 1)
        if status == "verify" and downloadable:
            actions.addWidget(self._button("重新下载", lambda: self.backup_requested.emit(True), task=True))
            hint = "已放回文件？请重新检查。"
        elif direct_download:
            more = QPushButton(theme.nav_icon("more", 22), "")
            more.setFixedSize(46, 46)
            more.setAccessibleName("更多操作")
            more.setIconSize(QSize(22, 22))
            more.setStyleSheet("padding:0")
            menu = QMenu(more)
            menu.addAction("定位已有文件", lambda: self.locate_requested.emit())
            menu.addAction("查看备份来源", lambda: self.sources_requested.emit())
            menu.addAction("归档", lambda: self.archive_requested.emit(True))
            more.clicked.connect(lambda: menu.popup(more.mapToGlobal(more.rect().bottomLeft())))
            self.task_actions.append(more)
            actions.addWidget(more)
        elif not archived:
            actions.addWidget(archive_action)
        outer.addLayout(actions)
        helper = QHBoxLayout()
        helper.addWidget(self._label(hint, muted, True), 1)
        if status in ("verify", "incomplete"):
            helper.addWidget(self._button("重新检查", self.check_requested.emit, "ghost", task=True))
        elif status == "offline":
            helper.addWidget(self._button("查看来源", self.sources_requested.emit, "ghost"))
        outer.addLayout(helper)
        links = QHBoxLayout()
        copy = self._button("复制 BV 号", self._copy_bvid, "ghost")
        copy.setToolTip(v.get("bvid") or "")
        links.addWidget(copy)
        if online_state(v) == "present":
            links.addWidget(self._button("在 B 站打开", self._open_web, "ghost"))
        if status == "verify" and downloadable:
            links.addWidget(archive_action)
        links.addStretch()
        outer.addLayout(links)

    @staticmethod
    def _exists(item):
        try:
            return bool(item.get("path")) and Path(item["path"]).is_file()
        except OSError:
            return False

    def _elide_file_labels(self) -> None:
        """文件行按当前宽度重新省略：窗口拉宽能多看几个字，拉窄也不会撞到按钮上。"""
        for label in self.findChildren(QLabel):
            full = label.property("full_text")
            if not full:
                continue
            label.setText(elide(str(full), label.font(), label.width(), Qt.TextElideMode.ElideMiddle))

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        self._elide_file_labels()

    def _file_row(self, item: dict) -> QWidget:
        row = QWidget()
        layout = QHBoxLayout(row)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(8)
        path = str(item.get("path") or "")
        exists = self._exists(item)
        name = Path(path).name if path else "（未知文件）"
        text = f"{name}　·　{FILE_KIND_LABEL.get(str(item.get('kind')), item.get('kind') or '文件')}"
        if item.get("size_bytes"):
            text += f"　·　{fmt_bytes(item.get('size_bytes'))}"
        if not exists:
            text += "　（无法访问）"
        label = self._label(text)
        label.setObjectName("muted")
        label.setToolTip(path)
        # 长标题不换行、只在中间省略：这样「打开/定位」按钮永远有位置，类型和大小也不会被挤没
        label.setProperty("full_text", text)
        label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(label, 1)
        if exists:
            show_btn = self._button("定位", lambda: self._open(str(Path(path).parent)), "ghost")
            layout.addWidget(show_btn)
        return row

    def _message(self, text):
        self.status_label.setText(text)
        self.status_label.show()

    def _open(self, path: str) -> None:
        ok, message = open_local_path(path)
        if not ok:
            self._message(message)

    def _copy_bvid(self) -> None:
        bvid = str(self.video.get("bvid") or "")
        if not bvid:
            return
        QApplication.clipboard().setText(bvid)
        self._message(f"已复制：{bvid}")

    def _open_web(self) -> None:
        bvid = str(self.video.get("bvid") or "")
        if not bvid:
            return
        open_url(f"https://www.bilibili.com/video/{bvid}")
        self._message("已交给浏览器打开（会联网）")
