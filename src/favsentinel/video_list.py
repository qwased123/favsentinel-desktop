"""视频管理列表。仅绘制可见行，封面加载与绘制分开。"""

from __future__ import annotations

from PySide6.QtCore import (
    QAbstractTableModel, QEvent, QModelIndex, QPointF, QRect, QRectF, QSize, Qt, QTimer, Signal,
)
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath, QPixmap
from PySide6.QtWidgets import QHeaderView, QStyledItemDelegate, QStyle, QTableView

from . import theme
from .desktop_widgets import (
    CoverStore, _critical, _draw_status, _status, archive_reason, fmt_ts,
    paint_cover_placeholder, video_state_reason,
)

_HEADERS = ("视频", "线上状态", "本地备份", "")
_THUMB = QSize(118, 66)
_ARCHIVE_HEADERS = ("视频", "所属收藏夹", "归档原因", "操作", "")


class _Videos(QAbstractTableModel):
    def __init__(self, parent):
        super().__init__(parent)
        self.rows = []
        self.headers = _HEADERS

    def replace(self, rows):
        self.beginResetModel()
        self.rows = rows
        self.headers = _ARCHIVE_HEADERS if rows and rows[0].get("archived_at") else _HEADERS
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return self.headers[section]
        return None

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid():
            return None
        video = self.rows[index.row()]
        col = index.column()
        if role == Qt.ItemDataRole.UserRole:
            return video
        if role not in (Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole):
            return None
        if col == 0:
            title = video.get("title") or video.get("bvid")
            subtitle = video.get("up_name") or "—"
            if video.get("archived_at"):
                subtitle = fmt_ts(video["archived_at"])
            elif video.get("show_folder"):
                subtitle = f"{video['favlist_title']}   ·   {subtitle}"
            return f"{title}\n{subtitle}"
        if video.get("archived_at"):
            return (None, video.get("favlist_title"), archive_reason(video), "恢复显示", "更多操作")[col]
        if role == Qt.ItemDataRole.ToolTipRole and col == 1:
            return video_state_reason(video)
        if role == Qt.ItemDataRole.ToolTipRole and col == 2:
            if video.get("backup_status") == "offline":
                return "备份目录无法访问，请连接设备后重新检查"
            if video.get("backup_status") == "verify":
                return "只找到下载记录，请核对本地文件"
            if video.get("backup_partial"):
                return "本地文件不完整，请核对分 P 和音视频轨"
            if video.get("download_error") and not video.get("backed_up"):
                return video["download_error"]
        return "更多操作" if col == 3 else _status(video, col)[0]


def _text(painter, rect, text, size, color, weight=QFont.Weight.Normal):
    font = painter.font()
    font.setPixelSize(size)
    font.setWeight(weight)
    painter.setFont(font)
    painter.setPen(QColor(color))
    label = painter.fontMetrics().elidedText(str(text), Qt.TextElideMode.ElideRight, rect.width())
    painter.drawText(rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, label)


class _RowDelegate(QStyledItemDelegate):
    def paint(self, painter, option, index):
        view = self.parent()
        video = index.model().rows[index.row()]
        col = index.column()
        rect = option.rect
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setClipRect(rect)
        focused = bool(option.state & QStyle.StateFlag.State_Selected) and (view.hasFocus() or view.detail_open)
        hover = index.row() == view.hover_row
        if _critical(video):
            background = "#fce5eb" if hover or focused else theme.RED_SOFT
        else:
            background = theme.ACCENT_SOFT if focused else theme.GREY_SOFT if hover else theme.CARD
        painter.setPen(Qt.PenStyle.NoPen)
        painter.fillRect(rect, QColor(theme.CARD))
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(QRect(0, rect.y(), view.viewport().width(), rect.height()), 7, 7)
        painter.fillRect(rect.left(), rect.bottom(), rect.width(), 1, QColor(theme.LINE))

        if col == 0:
            thumb = QRect(rect.x() + 10, rect.y() + (rect.height() - _THUMB.height()) // 2,
                          _THUMB.width(), _THUMB.height())
            clip = QPainterPath()
            clip.addRoundedRect(QRectF(thumb), 6, 6)
            image = view.thumbs.get(video.get("bvid"))
            if image is not None:
                painter.save()
                painter.setClipPath(clip, Qt.ClipOperation.IntersectClip)
                painter.drawPixmap(thumb, image)
                painter.restore()
            else:
                painter.fillPath(clip, QColor("#eff0f5"))
                paint_cover_placeholder(painter, thumb.center())
            left = thumb.right() + 18
            line = QRect(left, thumb.y() + 4, rect.right() - left - 12, 30)
            _text(painter, line, video.get("title") or video.get("bvid") or "无标题",
                  19, theme.TEXT, QFont.Weight.Bold)
            _text(painter, line.translated(0, 28), index.data().rsplit("\n", 1)[1], 16, theme.TEXT_3)
        elif video.get("archived_at") and col in (1, 2, 3):
            if col == 3:
                view.restore_icon.paint(painter, rect.left() + 6, rect.center().y() - 10, 20, 20)
            _text(painter, rect.adjusted(33 if col == 3 else 10, 0, -5, 0),
                  index.data(), 16, theme.ACCENT if col == 3 else theme.TEXT_2)
        elif col in (1, 2):
            _draw_status(painter, rect, _status(video, col))
        else:
            painter.setBrush(QColor("#797d8a"))
            for offset in (-8, 0, 8):
                painter.drawEllipse(QPointF(rect.center()) + QPointF(offset, 0), 1.8, 1.8)
        painter.restore()


class VideoList(QTableView):
    opened = Signal(object)
    restore_requested = Signal(object)
    context_requested = Signal(object, object)

    def __init__(self, cover_store: CoverStore, parent=None):
        super().__init__(parent)
        self._store = cover_store
        self.detail_open = False
        self.restore_icon = theme.nav_icon("restore", 20)
        self._remote = False
        self._urls: dict[str, str] = {}
        self.thumbs: dict[str, QPixmap | None] = {}
        self._cover_timer = QTimer(self)
        self._cover_timer.setSingleShot(True)
        self._cover_timer.timeout.connect(self._update_covers)
        self._store.ready.connect(self._cover_ready)
        self.hover_row = -1
        self._videos = _Videos(self)
        self.setModel(self._videos)
        self.setItemDelegate(_RowDelegate(self))
        self.setSelectionBehavior(QTableView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QTableView.SelectionMode.SingleSelection)
        self.setEditTriggers(QTableView.EditTrigger.NoEditTriggers)
        self.setShowGrid(False)
        self.setVerticalScrollMode(QTableView.ScrollMode.ScrollPerPixel)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.verticalHeader().hide()
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        self.verticalHeader().setDefaultSectionSize(78)
        header = self.horizontalHeader()
        header.setFixedHeight(47)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Fixed)
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        header.setHighlightSections(False)
        self.setStyleSheet("""
            QTableView { background: white; border: none; outline: none; }
            QHeaderView::section { background: white; color: #707380; border: none;
                font-size: 16px; font-weight: 500; padding: 0 0 0 10px; }
        """)
        self.setMouseTracking(True)
        self.viewport().setCursor(Qt.CursorShape.PointingHandCursor)
        self.entered.connect(lambda index: self._hover(index.row()))
        self.viewportEntered.connect(lambda: self._hover(-1))
        self.clicked.connect(self._open)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.customContextMenuRequested.connect(self._context)
        self.verticalScrollBar().valueChanged.connect(self._scroll_changed)

    def _scroll_changed(self):
        self._hover(-1)
        self._cover_timer.start(55)

    def _hover(self, row):
        old, self.hover_row = self.hover_row, row
        if old != row:
            for r in (old, row):
                if 0 <= r < self.rowCount():
                    self.viewport().update(0, self.rowViewportPosition(r), self.viewport().width(), self.rowHeight(r))

    def viewportEvent(self, event):
        if event.type() == QEvent.Type.Leave:
            self._hover(-1)
        return super().viewportEvent(event)

    def _context(self, pos):
        index = self.indexAt(pos)
        if index.isValid():
            self.context_requested.emit(self._videos.rows[index.row()], self.viewport().mapToGlobal(pos))

    def _open(self, index):
        if index.column() == 3 and index.data(Qt.ItemDataRole.UserRole).get("archived_at"):
            self.restore_requested.emit(index.data(Qt.ItemDataRole.UserRole))
        elif index.column() >= 3:
            self._context(self.visualRect(index).center())
        else:
            self.opened.emit(self._videos.rows[index.row()])

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and self.currentIndex().isValid():
            self._open(self.currentIndex())
            return
        super().keyPressEvent(event)

    def set_rows(self, rows: list[dict]):
        self.hover_row = -1
        self._videos.replace(rows)
        self._size_columns()
        self.thumbs.clear()
        self._cover_timer.start(0)

    def rowCount(self):
        return self._videos.rowCount()

    def set_remote_enabled(self, enabled: bool):
        if self._remote != enabled:
            self._remote = enabled
            self.thumbs.clear()
            self._cover_timer.start(0)

    def showEvent(self, event):
        super().showEvent(event)
        self.thumbs.clear()
        self._cover_timer.start(0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._size_columns()
        self._cover_timer.start(0)

    def _size_columns(self):
        width = self.viewport().width()
        self.setColumnWidth(1, max(144, round(width * .19)))
        self.setColumnWidth(2, max(128, round(width * .20)))
        if self._videos.columnCount() == 5:
            self.setColumnWidth(3, 106)
            self.setColumnWidth(4, 48)
        else:
            self.setColumnWidth(3, 54)

    def _visible(self):
        start = self.rowAt(0)
        if start == -1 or not self.isVisible():
            return range(0)
        end = self.rowAt(self.viewport().height() - 1)
        return range(start, self.rowCount() if end == -1 else end + 1)

    def _thumbnail(self, source):
        if source is None or source.isNull():
            return None
        size = _THUMB * self.devicePixelRatioF()
        scaled = source.scaled(size, Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                               Qt.TransformationMode.SmoothTransformation)
        return scaled.copy((scaled.width() - size.width()) // 2, (scaled.height() - size.height()) // 2,
                           size.width(), size.height())

    def _update_covers(self):
        if not self.isVisible():
            return
        urls = {}
        for i in self._visible():
            row = self._videos.rows[i]
            bvid = row.get("bvid")
            if bvid:
                urls[bvid] = row.get("cover_url") or urls.get(bvid, "")
        if urls == self._urls and self.thumbs.keys() == urls.keys():
            return
        if self._remote:
            self._store.prune(urls)
        # 只缓存可见缩略图（包括未命中），鼠标移过不会探盘、重复请求或解码大图。
        for key in self.thumbs.keys() - urls.keys():
            del self.thumbs[key]
        for key, url in urls.items():
            # 同一 BV 在不同夹里可能只有一处保存了封面地址。
            if key not in self.thumbs or (self.thumbs[key] is None and url and not self._urls.get(key)):
                source = (self._store.request(key, url) if self._remote and url and self._store.enabled
                          else self._store.pixmap(key))
                self.thumbs[key] = self._thumbnail(source)
        self._urls = urls
        self.viewport().update(0, 0, self.columnWidth(0), self.viewport().height())

    def _cover_ready(self, bvid):
        if self.isVisible() and bvid in self.thumbs:
            self.thumbs[bvid] = self._thumbnail(self._store.pixmap(bvid))
            for i in self._visible():
                if self._videos.rows[i].get("bvid") == bvid:
                    self.update(self._videos.index(i, 0))
