"""管理页、变化和备份任务共用的图文单元格。"""

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QColor, QFont, QPainter, QPainterPath
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QStyledItemDelegate, QTableWidgetItem, QWidget

from . import theme


def _button(text, callback, variant=""):
    button = QPushButton(text)
    if variant:
        button.setProperty("variant", variant)
    button.clicked.connect(lambda: callback())
    button.setCursor(Qt.CursorShape.PointingHandCursor)
    return button


def _label(text="", *, title=False, muted=False):
    label = QLabel(text)
    label.setTextFormat(Qt.TextFormat.PlainText)
    if title:
        label.setStyleSheet("font-weight:700; font-size:18px")
    elif muted:
        label.setStyleSheet(f"color:{theme.TEXT_2}; font-size:13px")
    return label


class _VideoCell(QStyledItemDelegate):
    """只绘制可见行、按需请求封面。计划、进度和历史共用图文排版。"""

    def __init__(self, table, covers):
        super().__init__(table)
        self.covers = covers
        covers.ready.connect(table.viewport().update)

    def paint(self, painter, option, index):
        item = index.data(Qt.ItemDataRole.UserRole)
        if not item:
            return
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        rect = option.rect
        bg = index.data(Qt.ItemDataRole.BackgroundRole)
        if bg:
            painter.fillRect(rect, bg)
        painter.setPen(QColor(theme.LINE_SOFT))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        height = rect.height() - 16
        cover = QRect(rect.x() + 4, rect.y() + 8, height * 16 // 9, height)
        path = QPainterPath()
        path.addRoundedRect(cover, 6, 6)
        painter.save()
        painter.setClipPath(path)
        painter.fillRect(cover, QColor(theme.GREY_SOFT))
        pixmap = self.covers.request(item["bvid"], item.get("cover_url") or "")
        if pixmap and not pixmap.isNull():
            scaled = pixmap.scaled(cover.size(), Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                                   Qt.TransformationMode.SmoothTransformation)
            painter.drawPixmap(cover.center() - scaled.rect().center(), scaled)
        else:
            theme.nav_icon("folder" if item["bvid"].startswith("fav-") else "videos", 15).paint(painter, cover, Qt.AlignmentFlag.AlignCenter)
        painter.restore()
        text = rect.adjusted(cover.width() + 20, 0, -10, 0)
        align = Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        font = QFont(option.font)
        for offset, value, color in (
            (-13, item.get("title") or item["bvid"], theme.TEXT),
            (13, item.get("subtitle") or item.get("up_name") or item["bvid"], item.get("color", theme.TEXT_2)),
        ):
            font.setPixelSize(15 if offset < 0 else 13)
            font.setBold(offset < 0)
            painter.setFont(font)
            painter.setPen(QColor(color))
            line = painter.fontMetrics().elidedText(value, Qt.TextElideMode.ElideRight, text.width())
            painter.drawText(text.translated(0, offset), align, line)
        painter.restore()


def _set_video(table, row, column, item):
    title = item.get("title") or item["bvid"]
    cell = QTableWidgetItem(title)
    cell.setData(Qt.ItemDataRole.UserRole, item)
    cell.setToolTip(title + "\n" + (item.get("subtitle") or item["bvid"]))
    table.setItem(row, column, cell)


def _set_text(table, row, column, text, color=theme.TEXT_2):
    cell = QTableWidgetItem(text)
    cell.setForeground(QColor(color))
    table.setItem(row, column, cell)


def _set_action(table, row, column, button):
    host = QWidget()
    layout = QHBoxLayout(host)
    layout.setContentsMargins(2, 0, 2, 0)
    layout.addWidget(button, 0, Qt.AlignmentFlag.AlignCenter)
    table.setCellWidget(row, column, host)
