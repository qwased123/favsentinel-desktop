"""FavSentinel 桌面主题、状态色和图标。"""

from __future__ import annotations

import sys

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPalette,
    QPen,
    QPixmap,
)
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QApplication

# ---- 色板 -----------------------------------------------------------------

ACCENT = "#6039E8"
ACCENT_HOVER = "#512DCB"
ACCENT_PRESSED = "#4527B0"
ACCENT_SOFT = "#EDE9FC"
ACCENT_DISABLED = "#B7A9EC"
SIDEBAR = "#F5F6FA"

TEXT = "#1B1C22"
TEXT_2 = "#575B65"
TEXT_3 = "#747884"
LINE = "#E4E6ED"
LINE_SOFT = "#EFF0F4"
FIELD_LINE = "#CFD2DD"
BG = CARD = "#FFFFFF"

GREEN = "#12965A"
GREEN_SOFT = "#EAF8F1"
ORANGE = "#C66D06"
ORANGE_SOFT = "#FFF5E6"
RED = "#D82136"
RED_SOFT = "#FFF0F3"
GREY_SOFT = "#F5F6FA"

# 视频状态的唯一一份映射：排序权重、详情页文案、角标配色、表格文字色。
# 下面四个字典都由它派生，别再各处另写一套。
STATE_INFO = {
    "present": (3, "正常", "ok", "#12794b"),
    "unavailable": (0, "已失效", "bad", RED),
    "removed": (1, "已取消收藏", "warn", ORANGE),
    "missing": (2, "待核实", "muted", TEXT_3),
}
STATE_ORDER = {k: v[0] for k, v in STATE_INFO.items()}
STATE_LABEL = {k: v[1] for k, v in STATE_INFO.items()}
STATE_TONE = {k: v[2] for k, v in STATE_INFO.items()}
STATE_COLOR = {k: v[3] for k, v in STATE_INFO.items()}

TONES = {
    "ok": (GREEN_SOFT, "#107347", "#BFE6D5"),
    "bad": (RED_SOFT, RED, "#F5C6C8"),
    "warn": (ORANGE_SOFT, "#B26A00", "#F7D9A8"),
    "muted": (GREY_SOFT, TEXT_2, "#E3E5E7"),
    "info": (ACCENT_SOFT, ACCENT_HOVER, "#DCD5FD"),
}

FONT_STACK = (
    [
        "Microsoft YaHei UI",
        "Microsoft YaHei",
        "Segoe UI",
        "Noto Sans SC",
        "SimSun",
    ]
    if sys.platform == "win32"
    else [
        "Noto Sans CJK SC",
        "Source Han Sans SC",
        "Noto Sans SC",
        "HarmonyOS Sans SC",
        "Microsoft YaHei",
        "WenQuanYi Micro Hei",
        "DejaVu Sans",
    ]
)


# ---- 全局样式 -------------------------------------------------------------


def _chevron_image() -> str:
    """QSS 只认图片文件，这里把下拉小箭头画成 PNG 并缓存。"""
    try:
        from . import config

        target = config.cache_dir() / "chevron-down.png"
        if target.exists():
            return target.as_posix()
        target.parent.mkdir(parents=True, exist_ok=True)
        pix = QPixmap(20, 12)
        pix.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pix)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(QColor(TEXT_3))
        pen.setWidthF(1.6)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        painter.setPen(pen)
        painter.drawLine(QPointF(5.0, 4.0), QPointF(10.0, 9.0))
        painter.drawLine(QPointF(10.0, 9.0), QPointF(15.0, 4.0))
        painter.end()
        if pix.save(str(target), "PNG"):
            return target.as_posix()
    except Exception:  # noqa: BLE001  主题不该因为画不出箭头就崩
        pass
    return ""


def build_qss() -> str:
    chevron = _chevron_image()
    return f"""
/* ============ 基础 ============ */
* {{ outline: none; }}
QWidget {{ color: {TEXT}; font-size: 14px; }}
QMainWindow, QStackedWidget, QWidget#root, QWidget#page {{ background: {BG}; }}
QToolTip {{
    background: #2B3038; color: #FFFFFF; border: none;
    padding: 6px 10px; border-radius: 6px; font-size: 12px;
}}
QDialog {{ background: {CARD}; }}

/* ============ 导航与标题 ============ */
QWidget#sidebar {{ background: {SIDEBAR}; border-right: 1px solid {LINE}; }}
QLabel#brandTitle {{ color: {TEXT}; font-size: 23px; font-weight: 800; }}
QFrame#headerBar {{ background: {CARD}; border: none; }}
QLabel#pageTitle {{ font-size: 31px; font-weight: 700; color: #101117; }}

/* ============ 卡片 ============ */
QFrame#card, QFrame#favCard, QFrame#panel {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 8px;
}}
QFrame#panel[frameless="true"] {{ border: none; }}
QLabel#cardTitle {{ font-size: 15px; font-weight: 700; color: {TEXT}; }}
QLabel#muted {{ color: {TEXT_3}; font-size: 12px; }}
QLabel#favTitle {{ font-size: 15px; font-weight: 700; color: {TEXT}; }}
QLabel#sectionTitle {{ font-size: 14px; font-weight: 700; color: {TEXT}; }}

/* ============ 按钮 ============ */
QPushButton {{
    background: {CARD}; border: 1px solid {FIELD_LINE}; border-radius: 7px;
    padding: 6px 13px; min-height: 20px; color: {TEXT};
}}
QPushButton:hover {{ background: {GREY_SOFT}; border-color: #BDC0CC; }}
QPushButton:focus {{ border-color: {ACCENT}; }}
QPushButton:pressed {{ background: {ACCENT_SOFT}; }}
QPushButton[variant="primary"], QPushButton[variant="blue"] {{
    background: {ACCENT}; border-color: {ACCENT}; color: white; font-weight: 600;
}}
QPushButton[variant="primary"]:hover, QPushButton[variant="blue"]:hover {{
    background: {ACCENT_HOVER}; border-color: {ACCENT_HOVER};
}}
QPushButton[variant="primary"]:pressed, QPushButton[variant="blue"]:pressed {{
    background: {ACCENT_PRESSED}; border-color: {ACCENT_PRESSED};
}}
QPushButton[variant="danger"] {{ border-color: #F3C9CA; color: {RED}; }}
QPushButton[variant="danger"]:hover {{ background: {RED_SOFT}; }}
QPushButton[variant="ghost"], QPushButton[variant="pill"] {{
    background: transparent; border-color: transparent; color: {ACCENT};
}}
QPushButton[variant="pill"] {{ background: {GREY_SOFT}; color: {TEXT_2}; }}
QPushButton[variant="ghost"]:hover, QPushButton[variant="pill"]:hover {{
    background: {ACCENT_SOFT}; color: {ACCENT_HOVER};
}}
QPushButton:disabled {{ color: {TEXT_3}; background: {GREY_SOFT}; border-color: {LINE}; }}
QPushButton[variant="primary"]:disabled, QPushButton[variant="blue"]:disabled {{
    background: {ACCENT_DISABLED}; border-color: {ACCENT_DISABLED}; color: white;
}}

/* ============ 输入 ============ */
QLineEdit, QComboBox {{
    background: {CARD}; border: 1px solid {FIELD_LINE}; border-radius: 7px;
    padding: 6px 10px; color: {TEXT};
    selection-background-color: {ACCENT}; selection-color: white;
}}
QLineEdit:hover, QComboBox:hover {{
    border-color: #A6A9B7;
}}
QLineEdit:focus, QComboBox:focus {{
    border-color: {ACCENT};
}}
QLineEdit:disabled, QComboBox:disabled {{ color: {TEXT_3}; background: {GREY_SOFT}; }}
QComboBox {{ padding-right: 26px; }}
QComboBox::drop-down {{ border: none; width: 24px; }}
QComboBox::down-arrow {{ image: url("{chevron}"); width: 10px; height: 6px; }}
QComboBox QAbstractItemView {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 6px;
    selection-background-color: {ACCENT_SOFT}; selection-color: {ACCENT};
    padding: 4px; outline: none;
}}
/* ============ 表格 ============ */
QTableWidget {{
    background: {CARD}; border: 1px solid {LINE}; border-radius: 8px;
    gridline-color: transparent; selection-background-color: {ACCENT_SOFT};
    selection-color: {TEXT};
}}
QTableWidget::item {{ padding: 4px 10px; border-bottom: 1px solid {LINE_SOFT}; }}
QTableWidget::item:hover {{ background: #FAFAFD; }}
QTableWidget::item:selected {{ background: {ACCENT_SOFT}; color: {TEXT}; }}
QHeaderView {{ background: transparent; }}
QHeaderView::section {{
    background: {GREY_SOFT}; color: {TEXT_2}; padding: 8px 10px;
    border: none; border-bottom: 1px solid {LINE}; font-weight: 600; font-size: 12px;
}}
QTableCornerButton::section {{ background: {GREY_SOFT}; border: none; }}

/* ============ 标签页（下划线式） ============ */
QTabWidget::pane {{ border: none; background: transparent; }}
QTabBar {{ background: transparent; }}
QTabBar::tab {{
    background: transparent; padding: 8px 4px; margin-right: 22px;
    color: {TEXT_2}; border: none; border-bottom: 2px solid transparent;
}}
QTabBar::tab:hover {{ color: {ACCENT}; }}
QTabBar::tab:selected {{ color: {ACCENT}; border-bottom: 2px solid {ACCENT}; font-weight: 600; }}

/* ============ 进度与滚动 ============ */
QProgressBar {{
    background: {GREY_SOFT}; border: none; border-radius: 3px; height: 6px;
    text-align: center; color: {TEXT_3}; font-size: 10px;
}}
QProgressBar::chunk {{ background: {ACCENT}; border-radius: 3px; }}
QScrollArea {{ background: transparent; border: none; }}
QScrollArea > QWidget > QWidget {{ background: transparent; }}
QScrollArea > QWidget#page {{ background: {BG}; }}
QSplitter::handle {{ background: {LINE}; }}
QScrollBar:vertical {{ background: transparent; width: 10px; margin: 2px; }}
QScrollBar::handle:vertical {{ background: #CACDD8; border-radius: 4px; min-height: 32px; }}
QScrollBar::handle:vertical:hover {{ background: #ABAEBB; }}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {{ height: 0; }}
QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {{ background: transparent; }}
QScrollBar:horizontal {{ background: transparent; height: 10px; margin: 2px; }}
QScrollBar::handle:horizontal {{ background: #CACDD8; border-radius: 4px; min-width: 32px; }}
QScrollBar::handle:horizontal:hover {{ background: #ABAEBB; }}
QScrollBar::add-line:horizontal, QScrollBar::sub-line:horizontal {{ width: 0; }}
QScrollBar::add-page:horizontal, QScrollBar::sub-page:horizontal {{ background: transparent; }}

/* ============ 状态栏 ============ */
QStatusBar {{ background: {CARD}; border-top: 1px solid {LINE}; }}
QStatusBar QLabel {{ color: {TEXT_2}; font-size: 12px; }}
QStatusBar::item {{ border: none; }}
QLabel#statusTime {{ color: {TEXT_3}; }}

/* ============ 菜单 ============ */
QMenu {{ background: {CARD}; border: 1px solid {LINE}; border-radius: 8px; padding: 5px; }}
QMenu::item {{ padding: 7px 24px 7px 14px; border-radius: 6px; }}
QMenu::item:selected {{ background: {ACCENT_SOFT}; color: {ACCENT}; }}
QMenu::item:disabled {{ color: {TEXT_3}; }}
QMenu::separator {{ height: 1px; background: {LINE}; margin: 4px 8px; }}
"""


def apply_theme(app: QApplication) -> None:
    app.setStyle("Fusion")
    # 深色系统主题下也保留浅色输入框、占位符和弹出菜单的对比度。
    palette = app.style().standardPalette()
    palette.setColor(QPalette.ColorRole.Window, QColor(BG))
    palette.setColor(QPalette.ColorRole.Base, QColor(CARD))
    palette.setColor(QPalette.ColorRole.AlternateBase, QColor(GREY_SOFT))
    palette.setColor(QPalette.ColorRole.Text, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.WindowText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.ButtonText, QColor(TEXT))
    palette.setColor(QPalette.ColorRole.Highlight, QColor(ACCENT))
    palette.setColor(QPalette.ColorRole.HighlightedText, QColor(CARD))
    palette.setColor(QPalette.ColorRole.PlaceholderText, QColor(TEXT_3))
    app.setPalette(palette)
    font = QFont()
    font.setFamilies(FONT_STACK)
    font.setPointSize(10)
    app.setFont(font)
    app.setStyleSheet(build_qss())


# ---- 图标 -----------------------------------------------------------------


# 所有图标共用 24×24 坐标系。由 QtSvg 在内存中渲染，随 Qt 缩放选择合适分辨率。
_ICONS = {
    "videos": '<rect x="2" y="4" width="20" height="16" rx="2.7"/><path d="M10 8.5 15.5 12 10 15.5Z"/>',
    "changes": '<circle cx="12" cy="12" r="9.6"/><path d="M12 6.8V12L16 13"/>',
    "backup": '<path d="M2 7 12 2 22 7 12 12Z M2 12l10 5 10-5 M2 17l10 5 10-5"/>',
    "archive": (
        '<path d="M2 8l2-5h16l2 5H2Z M3 8v12h18V8"/>'
        f'<path stroke="none" fill="{ACCENT}" d="M12 16l-2-2.2c-2-2.2 1-3.8 2-2.1 1-1.7 4-.1 2 2.1Z"/>'
    ),
    "detail": '<rect x="4" y="2" width="16" height="20" rx="2"/><path d="M8 7h8 M8 12h8 M8 17h4"/>',
    "copy": '<rect x="7" y="3" width="13" height="16" rx="2"/><path d="M4 6v15h13"/>',
    "external": '<path d="M10 4H3v17h17v-7 M12 12l9-9 M14 3h7v7"/>',
    "folder": '<path d="M2 18V6a2 2 0 0 1 2-2h5l3 3h8a2 2 0 0 1 2 2v9a2 2 0 0 1-2 2H4a2 2 0 0 1-2-2Z"/>',
    "settings": (
        '<circle cx="12" cy="12" r="3.4"/>'
        '<path d="M10 2h4l.8 2.7 1.9.8 2.5-1.1 2.1 3.5-2 2 .3 2.1-.3 2.1 2 2-2.1 3.5-2.5-1.1-1.9.8'
        'L14 22h-4l-.8-2.7-1.9-.8-2.5 1.1-2.1-3.5 2-2L4.4 12l.3-2.1-2-2 2.1-3.5 2.5 1.1 1.9-.8Z"/>'
    ),
    "account": (
        '<circle cx="12" cy="12" r="11.5" fill="#A3A6B0" stroke="none"/>'
        '<circle cx="12" cy="8.6" r="3.3" fill="white" stroke="none"/>'
        '<path d="M5.8 18.6c0-6.7 12.4-6.7 12.4 0Z" fill="white" stroke="none"/>'
    ),
    "list": '<path d="M8 5h13 M8 12h13 M8 19h13 M3 5h.4 M3 12h.4 M3 19h.4" stroke-width="2.1"/>',
    "grid": ''.join(
        f'<rect x="{x}" y="{y}" width="7" height="7" rx="1.2"/>'
        for x in (3, 14) for y in (3, 14)
    ),
    "filter": '<path d="M3 3h18a1 1 0 0 1 .7 1.7L14 13v8l-4-2v-6L2.3 4.7A1 1 0 0 1 3 3Z"/>',
    "more": '<path d="M4 12h.01 M12 12h.01 M20 12h.01" stroke-width="3.4"/>',
    "search": '<circle cx="10.5" cy="10.5" r="8"/><path d="m16.5 16.5 5 5"/>',
    "scan": '<path d="M3 10a9 9 0 0 1 16-3l2 2 M21 4v5h-5 M21 14a9 9 0 0 1-16 3l-2-2 M3 20v-5h5"/>',
}


def _render_svg(svg: str, size: int) -> QPixmap:
    pixmap = QPixmap(size, size)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    QSvgRenderer(svg.encode()).render(painter)
    painter.end()
    return pixmap


def nav_icon(key: str, size: int = 18) -> QIcon:
    """侧栏与工具栏共用图标，兼容列表选中和按钮按下两种状态。"""
    shape = _ICONS.get("scan" if key == "restore" else key, _ICONS["grid"])
    icon = QIcon()
    normal = {"scan": "#FFFFFF", "folder": TEXT_3, "search": TEXT_3, "more": TEXT_3,
              "archive": ACCENT, "restore": ACCENT}.get(key, TEXT_2)
    for selected, color in ((False, normal), (True, ACCENT)):
        svg = (
            f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" '
            f'stroke="{color}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round">'
            f'{shape}</svg>'
        )
        for scale in (1, 2):
            pixmap = _render_svg(svg, size * scale)
            if selected:
                icon.addPixmap(pixmap, QIcon.Mode.Selected, QIcon.State.Off)
                icon.addPixmap(pixmap, QIcon.Mode.Selected, QIcon.State.On)
                icon.addPixmap(pixmap, QIcon.Mode.Normal, QIcon.State.On)
            else:
                icon.addPixmap(pixmap)
    return icon


def app_icon(size: int = 64) -> QPixmap:
    """紫色盾牌与白色爱心，和 AppImage 启动器共用造型。"""
    return _render_svg(
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
        '<path fill="#6039E8" d="M15 1.5Q16 1.1 17 1.5L28 6Q29.5 6.7 29.5 8V15'
        'Q29.5 23.7 17 30.3Q16 30.9 15 30.3Q2.5 23.7 2.5 15V8Q2.5 6.7 4 6Z"/>'
        '<path fill="#fff" d="M16 22.7C13.7 20.8 8.3 17 8.3 13A4.1 4.1 0 0 1 16 11.2'
        'A4.1 4.1 0 0 1 23.7 13C23.7 17 18.3 20.8 16 22.7Z"/></svg>',
        size,
    )
