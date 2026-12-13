"""独立桌面窗口（PySide6）。

用法：
    python -m favsentinel.desktop
或用打包后的入口（`favsentinel-desktop`）。

设计要点：
- 不启动任何 HTTP 服务，也不打开浏览器；
- 启动时只读本地状态库/配置/凭据，不发网络请求；主动浏览时可按设置联网补取封面；
- 所有耗时操作都在 QThread 里跑，每个任务自己开 sqlite 连接，绝不在工作线程
  里用 `App.conn`；
- 同一时刻只跑一个任务，按钮统一禁用，避免用户连点；
- 退出时如果备份还在下载，先让用户选择「停止下载并退出」，不强杀后台进程。
"""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

from PySide6.QtCore import (
    QSettings,
    QSize,
    Qt,
    QTimer,
)
from PySide6.QtGui import (
    QIcon,
)
from PySide6.QtWidgets import (
    QApplication,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QSystemTrayIcon,
    QVBoxLayout,
    QWidget,
)

from . import __version__, api, applog, backup, config, jobs, store, theme
from .desktop_common import APP_TITLE, Page, PAGE_TITLES
from .desktop_pages import PagesMixin
from .desktop_videos import VideosMixin
from .desktop_backup import BackupMixin
from .desktop_settings import SettingsMixin
from .desktop_shell import (
    _LIVE_WORKERS,
    LoginDialog,
    SingleInstance,
    Worker,
    _fmt_seconds,
    _make_qr_png,
)
from . import desktop_flows as flows
from .desktop_flows import exc_text as _exc_text
from .desktop_flows import open_db as _open_db
from .desktop_widgets import (
    CoverStore,
    VideoCard,
    apply_theme,
    fmt_ts,
    make_app_icon,
    open_local_path,
)

# 拆分后仍从这里导入的公开名字：测试与外部调用方不感知子模块
__all__ = ["LoginDialog", "MainWindow", "SingleInstance", "_make_qr_png", "api", "main", "run"]



class MainWindow(VideosMixin, BackupMixin, SettingsMixin, PagesMixin, QMainWindow):
    def __init__(self, instance: SingleInstance | None = None):
        super().__init__()
        self.instance = instance
        self.cfg = config.load_config()
        self._cover_store = CoverStore(
            config.cache_dir() / "covers",
            enabled=bool(self.cfg.get("covers", True)),
            limit=3,
            parent=self,
            fallback_dir=config.covers_dir(),
        )
        self._cover_store.ready.connect(self._on_cover_ready)
        self._video_page = 0
        self._video_rows: list[dict] = []
        self._video_cards: dict[str, list[VideoCard]] = {}
        self._detail = None
        self._worker: Worker | None = None
        self._task_kind = ""
        self._task_on_ok = None
        self._task_on_error = None
        self._task_on_progress = None
        self._task_on_event = None
        self._close_when_done = False
        self._shutdown_done = False
        self._tray: QSystemTrayIcon | None = None
        self._exiting = False
        self._started_at = 0.0
        self._long_actions: list[QWidget] = []
        self._long_containers: list[QWidget] = []
        self._login_dialog: LoginDialog | None = None
        self._plan_data: dict | None = None
        self._plan_loaded = False
        self._pending_plan = False
        self._videos: list[dict] = []
        self._videos_media = ""
        self._folders = {}
        self._archive_view = False
        self._quick = self._state_filter = self._membership_filter = self._backup_filter = self._sort = ""
        # 网格重建去重：高度变化/列宽没变时不重造 48 张卡
        self._grid_sig = None
        self._grid_used_rows = 0
        self._video_view_width = -1
        self._external_round = ""
        self._after_task = None
        self._task_block_ui = True

        self.setWindowTitle(APP_TITLE)
        self.setMinimumSize(1080, 700)
        self.resize(1280, 800)
        self._build_ui()
        self._load_settings()
        self._reload_backup_targets()
        self._reload_all()

        self._elapsed_timer = QTimer(self)
        self._elapsed_timer.setInterval(1000)
        self._elapsed_timer.timeout.connect(self._tick_elapsed)

        self._restore_geometry()
        self._round_timer = QTimer(self, interval=1400)
        self._round_timer.timeout.connect(self._poll_round)
        self._round_timer.start()
        self._poll_round()

    # ==================================================================
    # 搭界面
    # ==================================================================

    def _build_ui(self) -> None:
        root = QWidget()
        root.setObjectName("root")
        self.setCentralWidget(root)
        outer = QHBoxLayout(root)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)
        outer.addWidget(self._build_sidebar())

        right = QVBoxLayout()
        right.setContentsMargins(0, 0, 0, 0)
        right.setSpacing(0)
        right.addWidget(self._build_header())
        self.stack = QStackedWidget()
        pages = {
            Page.VIDEOS: self._build_videos_page, Page.FOLDERS: self._build_favlists_page,
            Page.CHANGES: self._build_changes_page, Page.BACKUP: self._build_backup_page,
            Page.SETTINGS: self._build_settings_page,
        }
        for page in Page:
            self.stack.addWidget(pages[page]())
        right.addWidget(self.stack, 1)
        right.addWidget(self._build_statusbar())
        outer.addLayout(right, 1)

    def _build_sidebar(self) -> QWidget:
        side = QFrame()
        side.setObjectName("sidebar")
        side.setFixedWidth(248)
        side.setStyleSheet(f"""
            QFrame#sidebar {{background:{theme.SIDEBAR}; border-right:1px solid {theme.LINE}}}
            QPushButton {{text-align:left; background:transparent; border:none; padding:0 16px; min-height:44px;
                          color:{theme.TEXT}; font-size:18px; font-weight:500; border-radius:9px}}
            QPushButton:hover, QListWidget::item:hover {{background:#EBECF3}}
            QPushButton:checked, QListWidget::item:selected {{
                color:{theme.ACCENT}; background:{theme.ACCENT_SOFT}; font-weight:600}}
            QListWidget#folders {{background:transparent; border:none; outline:none;
                                 font-size:17px; color:{theme.TEXT}}}
            QListWidget#folders::item {{height:40px; padding-left:16px; border-radius:8px}}
            QListWidget#folders::item:selected {{background:{theme.ACCENT_SOFT}; color:{theme.ACCENT}}}
        """)
        layout = QVBoxLayout(side)
        layout.setContentsMargins(10, 15, 11, 15)
        layout.setSpacing(4)
        brand = QHBoxLayout()
        brand.setContentsMargins(17, 0, 0, 0)
        brand.setSpacing(12)
        logo = QLabel()
        logo.setPixmap(make_app_icon(104))
        logo.setFixedSize(27, 27)
        logo.setScaledContents(True)
        brand.addWidget(logo)
        name = QLabel("FavSentinel")
        name.setObjectName("brandTitle")
        brand.addWidget(name, 1)
        layout.addLayout(brand)
        layout.addSpacing(24)

        def side_button(key, text, size=22):
            button = QPushButton(theme.nav_icon(key, size), "    " + text)
            button.setIconSize(QSize(size, size))
            button.setFixedHeight(44)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            layout.addWidget(button)
            return button

        self.nav_buttons = {}

        def add_nav(page, key):
            button = side_button(key, PAGE_TITLES[page])
            button.setCheckable(True)
            button.clicked.connect(lambda: self._on_nav(page))
            self.nav_buttons[page] = button

        add_nav(Page.VIDEOS, "videos")
        add_nav(Page.CHANGES, "changes")
        add_nav(Page.BACKUP, "backup")
        self.nav_buttons[Page.VIDEOS].setChecked(True)
        layout.addSpacing(11)
        heading = QHBoxLayout()
        heading.setContentsMargins(12, 0, 2, 0)
        folders = QLabel("收藏夹")
        folders.setStyleSheet(f"color:{theme.TEXT_3}; font-size:15px; font-weight:600")
        heading.addWidget(folders, 1)
        self.manage_btn = QPushButton("管理")
        self.manage_btn.setFixedSize(56, 30)
        self.manage_btn.setStyleSheet(f"padding:0; color:{theme.ACCENT}; text-align:center; min-height:30px; font-size:15px")
        self.manage_btn.clicked.connect(self._manage_folders)
        heading.addWidget(self.manage_btn)
        layout.addLayout(heading)
        self.folder_list = QListWidget()
        self.folder_list.setObjectName("folders")
        self.folder_list.setIconSize(QSize(22, 22))
        self.folder_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.folder_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.folder_list.customContextMenuRequested.connect(self._folder_context_menu)
        self.folder_list.itemClicked.connect(self._folder_selected)
        self.folder_list.itemActivated.connect(self._folder_selected)
        layout.addWidget(self.folder_list, 1)
        add_nav(Page.SETTINGS, "settings")
        self.login_btn = side_button("account", "扫码登录", 29)
        self.login_btn.clicked.connect(self._open_login)
        self._long_actions.append(self.login_btn)
        return side

    def _build_header(self) -> QWidget:
        header = QFrame()
        header.setObjectName("headerBar")
        layout = QHBoxLayout(header)
        layout.setContentsMargins(30, 17, 20, 12)
        layout.setSpacing(14)
        self.page_title = QLabel(PAGE_TITLES[Page.VIDEOS])
        self.page_title.setTextFormat(Qt.TextFormat.PlainText)
        self.page_title.setObjectName("pageTitle")
        layout.addWidget(self.page_title)
        self.backup_heading_host = QWidget()
        self.backup_heading = QHBoxLayout(self.backup_heading_host)
        self.backup_heading.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.backup_heading_host)
        self.backup_heading_host.hide()
        self.mode_btn = QPushButton()
        self.mode_btn.setFixedHeight(36)
        self.mode_btn.clicked.connect(lambda: self._choose_mode(self._videos_media, self.mode_btn))
        self.mode_btn.hide()
        self._long_actions.append(self.mode_btn)
        self.video_count = QLabel()
        self.video_count.setStyleSheet(f"font-size:19px; font-weight:500; color:{theme.TEXT_3}")
        layout.addWidget(self.video_count)
        layout.addWidget(self.mode_btn)
        layout.addStretch(1)

        self.video_search = QLineEdit()
        self.video_search.setPlaceholderText("搜索标题、UP 主")
        self.video_search.setToolTip("搜索标题、UP 主、BV 号或收藏夹")
        self.video_search.setClearButtonEnabled(True)
        self.video_search.addAction(theme.nav_icon("search", 20), QLineEdit.ActionPosition.LeadingPosition)
        self.video_search.setStyleSheet("font-size:16px; border-radius:9px; padding:0 10px; min-height:0")
        self.video_search.setMaximumWidth(326)
        self.video_search.setMinimumWidth(180)
        self.video_search.setFixedHeight(42)
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(150)
        self._search_timer.timeout.connect(lambda: self._filter_videos())
        self.video_search.textChanged.connect(lambda: self._search_timer.start())
        layout.addWidget(self.video_search, 20)
        self.scan_btn = QPushButton(theme.nav_icon("scan", 22), " 立即扫描")
        self.scan_btn.setProperty("variant", "primary")
        self.scan_btn.setIconSize(QSize(22, 22))
        self.scan_btn.setStyleSheet(
            "font-size:17px; padding:0 12px; border-radius:0; border-top-left-radius:9px; border-bottom-left-radius:9px"
        )
        self.scan_btn.setFixedHeight(42)
        self.scan_btn.clicked.connect(lambda: self._start_scan([self._videos_media] if self._videos_media else None))
        self.scan_scope = QPushButton("▾")
        self.scan_scope.setAccessibleName("选择本次扫描范围")
        self.scan_scope.setToolTip("选择本次扫描范围")
        self.scan_scope.setFixedSize(34, 42)
        self.scan_scope.setProperty("variant", "primary")
        self.scan_scope.setStyleSheet(
            "padding:0; font-size:17px; border-radius:0; border-top-right-radius:9px; "
            "border-bottom-right-radius:9px; border-left:1px solid #967AF0"
        )
        self.scan_scope.clicked.connect(self._select_scan)
        split = QHBoxLayout()
        split.setSpacing(0)
        split.addWidget(self.scan_btn)
        split.addWidget(self.scan_scope)
        layout.addLayout(split)
        self._long_actions.extend([self.scan_btn, self.scan_scope])
        return header

    def _build_statusbar(self) -> QWidget:
        bar = QFrame()
        bar.setObjectName("taskStatus")
        bar.setStyleSheet(f"QFrame#taskStatus {{border-top:1px solid {theme.LINE}; background:white}}"
                          f"QLabel {{color:{theme.TEXT_3}; font-size:14px}}")
        layout = QHBoxLayout(bar)
        layout.setContentsMargins(30, 8, 20, 11)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        layout.addWidget(self.status_label, 1)
        self.schedule_shortcut = QPushButton("定时未开启 · 去设置")
        self.schedule_shortcut.setStyleSheet(
            f"border:none; color:{theme.ACCENT}; padding:0 6px; min-height:24px; font-size:14px"
        )
        self.schedule_shortcut.clicked.connect(lambda: self._show_settings(1))
        self.schedule_shortcut.hide()
        layout.addWidget(self.schedule_shortcut)
        self.local_stamp = QLabel()
        layout.addWidget(self.local_stamp)
        self.local_check = QPushButton("检查本地备份")
        self.local_check.setStyleSheet(f"border:none; color:{theme.ACCENT}; padding:0 6px; min-height:24px; font-size:14px")
        self.local_check.clicked.connect(lambda: self._check_local(self._videos_media or None))
        self._long_actions.append(self.local_check)
        layout.addWidget(self.local_check)
        self.stop_task = QPushButton("停止任务")
        self.stop_task.clicked.connect(self._request_stop)
        self.stop_task.hide()
        layout.addWidget(self.stop_task)
        self.busy_bar = QProgressBar()
        self.busy_bar.setFixedWidth(180)
        self.busy_bar.setTextVisible(False)
        self.busy_bar.setValue(0)
        self.busy_bar.hide()
        layout.addWidget(self.busy_bar)
        self.elapsed_label = QLabel()
        layout.addWidget(self.elapsed_label)
        return bar

    def _with_db(self, fn, conn=None):
        """跑一段读库逻辑。给了 conn 就复用（一次刷新共用一个连接），没给就临时开一个。"""
        if conn is not None:
            return fn(conn)
        conn = _open_db()
        try:
            return fn(conn)
        finally:
            conn.close()

    def _reload_all(self) -> None:
        self.cfg = config.load_config()
        self._reload_header()
        self._plan_loaded = False
        self._reload_current_page()

    def _reload_current_page(self, *, reset_page=False) -> None:
        index = self.stack.currentIndex()
        try:
            conn = _open_db()
        except Exception as exc:  # noqa: BLE001
            if index == Page.VIDEOS:
                self._video_read_failed(exc)
            else:
                self._status(f"读取数据失败：{_exc_text(exc)}")
            return
        try:
            self._reload_sidebar(conn)
            if index == Page.VIDEOS:
                self._reload_videos(reset_page=reset_page, conn=conn)
            elif index == Page.FOLDERS:
                self._reload_favlists(conn)
            elif index == Page.BACKUP:
                self._reload_backup_targets(conn)
                self._refresh_sources(conn)
                self._reload_download_log(conn)
                self._ensure_plan()
            elif index == Page.CHANGES:
                self._reload_changes(conn)
            elif index == Page.SETTINGS:
                self._refresh_settings_summary()
        finally:
            conn.close()

    def _reload_header(self) -> None:
        creds = config.load_credentials()
        self._logged_in = bool(creds.get("cookies"))
        name = (creds.get("uname") or "B 站账号") if self._logged_in else "扫码登录"
        self.login_btn.setToolTip(f"{name} · 重新登录" if self._logged_in else name)
        label = self.login_btn.fontMetrics().elidedText(name, Qt.TextElideMode.ElideRight, 130)
        self.login_btn.setText("  " + label.replace("&", "&&"))

    def _reload_sidebar(self, conn=None) -> None:
        try:
            rows = self._with_db(store.list_favlists, conn)
            unseen = self._with_db(store.count_unseen, conn)
        except Exception as exc:  # noqa: BLE001
            self._status(f"读取收藏夹失败：{_exc_text(exc)}")
            return
        self.nav_buttons[Page.CHANGES].setText("    最近变化" + (f"   {unseen}" if unseen else ""))
        folders = {str(row["media_id"]): dict(row) for row in rows}
        changed = list(folders.items()) != list(self._folders.items())
        self._folders = folders
        if self._videos_media not in self._folders:
            self._videos_media = ""
        if changed:
            self.folder_list.clear()
            icon = theme.nav_icon("folder", 21)
            for mid, folder in self._folders.items():
                name = folder["title"] or mid
                item = QListWidgetItem(icon, "  " + name, self.folder_list)
                item.setData(Qt.ItemDataRole.UserRole, mid)
                item.setToolTip(name)
        self._sync_folder_selection()
        if self.stack.currentIndex() == Page.VIDEOS:
            current = self._folders.get(self._videos_media)
            title = (current["title"] or self._videos_media) if current else "全部视频"
            self.page_title.setToolTip(title)
            self.page_title.setText(self.page_title.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 224))
            targets = [row["title"] for row in rows if row["selected"]]
            self.scan_btn.setText(" 扫描此夹" if current else (
                f" 扫描 {len(targets)} 个收藏夹" if targets else " 选择收藏夹"))
            self.scan_btn.setToolTip("只检查线上状态，不下载视频\n" + ("、".join(targets) if not current else title))
            self.mode_btn.setVisible(bool(current))
            self._sync_schedule_shortcut()
            if current:
                self.mode_btn.setText(flows.MODE_LABELS[flows.folder_mode(current)] + "  ▾")
                self.mode_btn.setToolTip(self._schedule_text())
            for widget in (self.local_check, self.local_stamp):
                widget.setVisible(bool(rows))
            folders = [current] if current else rows
            stamp = max((r["inventory_at"] or "" for r in folders), default="")
            self.local_stamp.setText("上次本地检查  " + fmt_ts(stamp) if stamp else "尚未检查本地备份")
            self.local_check.setToolTip("核对本地文件，不访问 B 站 · " + (title if current else "全部收藏夹"))
            self.nav_buttons[Page.VIDEOS].setChecked(not current)
            if self._worker is None and not self._external_round:
                self._scan_status()

    def _sync_schedule_shortcut(self):
        current = self._folders.get(self._videos_media)
        self.schedule_shortcut.setVisible(bool(
            current and flows.folder_mode(current) in ("watch", "backup", "legacy")
            and not self.cfg.get("schedule_enabled") and not self._external_round and not self._worker
        ))

    def _sync_folder_selection(self):
        selected = self._videos_media if self.stack.currentIndex() == Page.VIDEOS else ""
        self.folder_list.setCurrentRow(list(self._folders).index(selected) if selected in self._folders else -1)

    def _scan_status(self):
        folders = [self._folders[self._videos_media]] if self._videos_media else self._folders.values()
        last = max((r["last_ok_at"] or "" for r in folders), default="")
        stamp = fmt_ts(last).replace(time.strftime("%Y-%m-%d "), "今天 ")
        failed = sum(r["scan_failed"] for r in folders)
        text = f"最近成功扫描  {stamp}" if last else "尚未成功扫描"
        self._status(text + (f"   ·   {failed} 个收藏夹扫描失败" if failed else "") if folders else "")

    def _on_nav(self, page: Page, media_id: str = "") -> None:
        if self.stack.currentIndex() == Page.SETTINGS and page != Page.SETTINGS and not self._can_leave_settings():
            for key, button in self.nav_buttons.items():
                button.setChecked(key == Page.SETTINGS)
            self._sync_folder_selection()
            return
        self._close_detail()
        self.backup_heading_host.setVisible(page == Page.BACKUP)
        self.manage_btn.show()
        self.manage_btn.setEnabled(page != Page.FOLDERS)
        if not self._worker and not self._external_round:
            self._status("")
        for widget in (self.local_check, self.local_stamp, self.mode_btn, self.schedule_shortcut):
            widget.hide()
        videos = page == Page.VIDEOS
        changed_scope = videos and self._videos_media != media_id
        if videos:
            if self._archive_view:
                self._set_archive_view(False)
            self._videos_media = media_id
        self.video_table.set_remote_enabled(videos and self.video_stack.currentIndex() == 1)
        for key, button in self.nav_buttons.items():
            button.setChecked(key == page and not media_id)
        for control in (self.video_search, self.scan_btn, self.scan_scope, self.video_count):
            control.setVisible(videos)
        self.page_title.setText(PAGE_TITLES[page])
        self.page_title.setToolTip("")
        self.stack.setCurrentIndex(page)
        self._reload_current_page(reset_page=changed_scope)

    def _manage_folders(self):
        self._on_nav(Page.FOLDERS)

    def _folder_selected(self, item):
        mid = item.data(Qt.ItemDataRole.UserRole)
        if self._archive_view or self.stack.currentIndex() != Page.VIDEOS or mid != self._videos_media:
            self._show_favlist_videos(mid)

    def _folder_context_menu(self, pos):
        item = self.folder_list.itemAt(pos)
        mid = item.data(Qt.ItemDataRole.UserRole) if item else ""
        self._folder_menu(self.folder_list.viewport().mapToGlobal(pos), mid)
        # 右击仅打开菜单，结束后恢复正在浏览的收藏夹。
        self._sync_folder_selection()

    def _status(self, text: str) -> None:
        self.status_label.setText(text)
        self.status_label.setToolTip(text)

    def _set_busy(self, busy: bool, text: str = "", stoppable: bool = False) -> None:
        for widget in self._long_actions:
            widget.setEnabled(not busy)
        for widget in self._long_containers:
            widget.setEnabled(not busy)
        self.backup_stop_btn.setEnabled(bool(busy and stoppable))
        self.stop_task.setVisible(bool(busy and stoppable))
        if busy:
            self.schedule_shortcut.hide()
        self.stop_task.setEnabled(bool(busy and stoppable))
        if busy:
            self._show_progress(None)
            if text:
                self._status(text)
            self._started_at = time.monotonic()
            self.elapsed_label.setText("已运行 0 秒")
            self._elapsed_timer.start()
            self.setWindowTitle(f"{APP_TITLE} · 任务进行中")
        else:
            self.busy_bar.setVisible(False)
            self.busy_bar.setRange(0, 100)
            self.busy_bar.setValue(0)
            self._elapsed_timer.stop()
            self.elapsed_label.setText("")
            self.setWindowTitle(APP_TITLE)

    def _tick_elapsed(self) -> None:
        if not self._started_at:
            return
        self.elapsed_label.setText(f"已运行 {_fmt_seconds(int(time.monotonic() - self._started_at))}")

    def _show_progress(self, value: float | None) -> None:
        self.busy_bar.setVisible(True)
        if value is None:
            self.busy_bar.setRange(0, 0)
        else:
            self.busy_bar.setRange(0, 100)
            self.busy_bar.setValue(max(0, min(100, int(value))))

    # ==================================================================
    # 任务调度
    # ==================================================================

    def _start_task(
        self,
        kind: str,
        fn,
        message: str,
        *,
        stoppable: bool = False,
        with_lock: bool = False,
        block_ui: bool = True,
        on_ok=None,
        on_error=None,
        on_progress=None,
        on_event=None,
    ) -> bool:
        if self._worker is not None or (self._external_round and (with_lock or kind == "scheduled")):
            self._status("还有任务在跑，等它结束再试")
            return False
        if with_lock:
            # 与 CLI / 定时任务共用 jobs.exclusive_run：同一时间只允许一轮
            # 扫描/备份/认领等修改数据的操作，后来者直接报「上一轮还没跑完」。
            # scheduled 自己会在 run_scheduled(lock=True) 里加锁，故不叠这一层。
            def locked_fn(worker, stop, _fn=fn):
                with jobs.exclusive_run():
                    return _fn(worker, stop)
            fn = locked_fn

        worker = Worker(fn)
        self._worker = worker
        self._task_kind = kind
        self._task_on_ok = on_ok
        self._task_on_error = on_error
        self._task_on_progress = on_progress
        self._task_on_event = on_event
        worker.progressed.connect(self._on_task_progress)
        worker.evented.connect(self._on_task_event)
        worker.succeeded.connect(self._on_task_success)
        worker.failed.connect(self._on_task_failed)
        worker.finished.connect(self._on_task_finished)
        _LIVE_WORKERS.add(worker)
        self._task_block_ui = block_ui
        if block_ui:
            self._set_busy(True, message, stoppable)
        else:
            # 后台盘点只占状态栏，不把整窗按钮全禁掉
            self._show_progress(None)
            self._status(message)
        worker.start()
        return True

    def _on_task_progress(self, text: str) -> None:
        if text:
            self._status(text)
        if callable(self._task_on_progress):
            try:
                self._task_on_progress(text)
            except Exception:  # noqa: BLE001 - 进度回调失败不影响任务
                pass

    def _on_task_event(self, payload) -> None:
        if callable(self._task_on_event):
            try:
                self._task_on_event(payload)
            except Exception:  # noqa: BLE001
                pass

    def _on_task_success(self, result) -> None:
        callback = self._task_on_ok
        if callable(callback):
            try:
                callback(result)
            except Exception as exc:  # noqa: BLE001
                QMessageBox.warning(self, APP_TITLE, f"任务完成了，但界面刷新出错：{_exc_text(exc)}")

    def _on_task_failed(self, message: str) -> None:
        self._status(f"失败：{message}")
        if callable(self._task_on_error):
            try:
                self._task_on_error(message)
                return
            except Exception:  # noqa: BLE001
                pass
        QMessageBox.warning(self, "任务失败", message)

    def _on_task_finished(self) -> None:
        worker = self._worker
        self._worker = None
        self._task_kind = ""
        self._task_on_ok = None
        self._task_on_error = None
        self._task_on_progress = None
        self._task_on_event = None
        if worker is not None:
            _LIVE_WORKERS.discard(worker)
            worker.deleteLater()
        if self._task_block_ui:
            self._set_busy(False)
        else:
            self.busy_bar.setVisible(False)
            self.busy_bar.setRange(0, 100)
            self.busy_bar.setValue(0)
        self._task_block_ui = True
        followup, self._after_task = self._after_task, None
        if self.stack.currentIndex() == Page.FOLDERS:
            self._sync_batch()
        elif self.stack.currentIndex() == Page.VIDEOS:
            self._sync_schedule_shortcut()
        if followup and not self._close_when_done:
            QTimer.singleShot(0, self, followup)
        if self._pending_plan:
            self._pending_plan = False
            self._plan_loaded = False
            if not self._close_when_done and self.stack.currentIndex() == Page.BACKUP:
                QTimer.singleShot(0, self._refresh_visible_plan)
        if self._close_when_done:
            self._close_when_done = False
            QTimer.singleShot(0, self._request_exit)

    def _poll_round(self):
        if self._worker or self._shutdown_done:
            return
        info = jobs.active_round()
        uid = info.get("id", "")
        if not uid:
            if self._external_round:
                self._external_round = ""
                self.stop_task.hide()
                self.busy_bar.hide()
                self._reload_all()
                if not self._worker:
                    self._status(jobs.read_last_run().get("message") or "定时任务已结束")
            return
        if uid != self._external_round:
            self._external_round = uid
            self.schedule_shortcut.hide()
            self._invalidate_plan()
            self.stop_task.setEnabled(True)
        self.stop_task.show()
        done = int(info.get("done") or 0)
        total = int(info.get("total") or 0)
        text = f"定时备份    已处理 {done} / {total} 条" if total else "定时任务正在检查收藏夹…"
        if not self.stop_task.isEnabled():
            text = "已请求停止定时任务，等待当前操作收尾…"
        self._status(text)
        self._show_progress((100 * done + (info.get("percent") or 0)) / total if total else None)
        self._empty_plan(text, "本轮由系统启动，可在窗口底部停止。已完成的文件会保留。")
        self.plan_refresh.hide()

    def _request_stop(self) -> None:
        if self._external_round:
            try:
                if jobs.request_round_stop(self._external_round):
                    self.stop_task.setEnabled(False)
                self._poll_round()
            except OSError as exc:
                self._status(f"停止请求未发送 · {_exc_text(exc)}")
            return
        if self._worker is None or self._task_kind not in ("backup", "scheduled"):
            return
        self._worker.request_stop()
        self.stop_task.setEnabled(False)
        self.backup_stop_btn.setEnabled(False)
        self._status("正在停止，等待当前操作收尾…")
        self.backup_phase.setText("正在停止，收尾后退出")

    # ==================================================================
    # 登录
    # ==================================================================

    def _open_login(self) -> None:
        if self._worker is not None:
            QMessageBox.information(self, APP_TITLE, "先等当前任务结束再登录。")
            return
        dialog = LoginDialog(self)
        dialog.logged_in.connect(self._on_logged_in)
        self._login_dialog = dialog
        dialog.exec()

    def _on_logged_in(self, creds: dict) -> None:
        self._reload_header()
        self._status(f"已登录：{creds.get('uname') or 'B 站账号'}，正在刷新收藏夹…")
        self._refresh_folders()

    # ==================================================================
    # 收藏夹操作
    # ==================================================================

    def _show_favlist_videos(self, media_id: str) -> None:
        self._on_nav(Page.VIDEOS, str(media_id))

    def _refresh_folders(self) -> None:
        first = not self._folders
        def job(worker, stop):
            return flows.refresh_folders(worker.progressed.emit)

        def done(result):
            self.cfg = config.load_config()
            self._reload_all()
            self._status(f"刷新完成：{result.get('count', 0)} 个收藏夹（{result.get('uname') or 'B 站账号'}）")

            if first and self._folders:
                self._after_task = self._select_scan

        self._start_task("refresh", job, "正在刷新收藏夹列表…", with_lock=True, on_ok=done)

    def _scan_done(self, result: dict) -> None:
        self.cfg = config.load_config()
        self._reload_all()
        self._status(flows.scan_summary(result))
        if result.get("errors") or result.get("skipped"):
            self._after_task = lambda: self._scan_report(result)

    def _start_scan(self, media_ids=None) -> None:
        if media_ids is None:
            media_ids = [mid for mid, row in self._folders.items() if row["selected"]]
        if not media_ids:
            self._select_scan()
            return

        def job(worker, stop):
            return flows.scan_favlists(
                config.load_config(),
                media_ids=media_ids,
                on_progress=worker.progressed.emit,
            )

        self._start_task("scan", job, "正在扫描收藏夹…", with_lock=True, on_ok=self._scan_done)

    def _export_snapshot(self, media_id=None) -> None:
        root = config.backup_root(config.load_config())
        if root is None:
            QMessageBox.information(self, APP_TITLE, "还没设置备份目录，先到「设置」里选一个。")
            return

        def job(worker, stop):
            return flows.export_snapshot(str(root), worker.progressed.emit, media_id)

        def done(result):
            count = result.get("count", 0)
            self._status(f"已导出 {count} 份快照到备份目录")
            if count:
                QMessageBox.information(self, APP_TITLE, f"已导出 {count} 份。\n例如：{result['first']}")
            else:
                QMessageBox.information(
                    self,
                    APP_TITLE,
                    "没有可导出的快照：快照只写在真下过视频的收藏夹目录里。",
                )

        self._start_task("export", job, "正在导出快照…", with_lock=True, on_ok=done)

    def _backup_one(self, video, force=False):
        if video.get("archived_at") or video["state"] != "present" or self._worker:
            return
        mid, bv = video["media_id"], video["bvid"]
        self._ensure_backup_root(lambda: self._start_backup([mid], selected={(mid, bv)}, force=force, stay=True))

    def _locate_backup(self, video):
        if self._worker:
            return
        mid, bv = video["media_id"], video["bvid"]
        filename, _ = QFileDialog.getOpenFileName(self, f"定位已有文件 · 文件名需包含 {bv}")
        if not filename:
            return
        file = Path(filename)
        if not backup.name_has_bv(file.name, bv) or not backup.classify_file(file):
            QMessageBox.warning(self, APP_TITLE, f"无法确认这是该视频的文件。请选择文件名包含 {bv} 的音视频文件。")
            return
        sources = self._with_db(lambda c: flows.sources_for(c, mid))
        if any(Path(s["path"]) == file.parent for s in sources):
            self._check_local(mid)
        else:
            self._claim_source(mid, str(file.parent))

    def _check_local(self, mid=None):
        def job(worker, stop):
            return flows.check_local(mid, worker.progressed.emit)

        def done(result):
            self._reload_all()
            if self._detail and self.stack.currentIndex() != Page.VIDEOS:
                self._refresh_video_detail()
            if result["offline"]:
                self._status(f"{result['offline']} 个来源无法访问，请检查磁盘连接。已保留上次记录。")
            elif result["checked"]:
                self._status(f"本地备份检查完成    ·    {result['checked']} 个收藏夹")
            else:
                self._status("还没有备份来源，请先在备份任务中关联目录，或在设置中选择保存位置。")

        self._start_task("inventory", job, "正在检查本地备份…", with_lock=True, on_ok=done)

    def _open_path(self, path: str) -> None:
        if not path:
            QMessageBox.information(self, APP_TITLE, "还没有设置路径。")
            return
        ok, message = open_local_path(path)
        if not ok:
            QMessageBox.warning(self, APP_TITLE, message)

    # ==================================================================
    # 窗口关闭
    # ==================================================================

    def _restore_geometry(self) -> None:
        settings = QSettings("FavSentinel", APP_TITLE)
        geometry = settings.value("window/geometry")
        if geometry is not None:
            try:
                self.restoreGeometry(geometry)
            except Exception:  # noqa: BLE001
                pass

    def _save_geometry(self) -> None:
        settings = QSettings("FavSentinel", APP_TITLE)
        settings.setValue("window/geometry", self.saveGeometry())

    def raise_activate(self) -> None:
        if self.isMinimized():
            self.showNormal()
        self.show()
        self.raise_()
        self.activateWindow()

    def install_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        self._tray = QSystemTrayIcon(self.windowIcon(), self)
        self._tray.setToolTip(APP_TITLE)
        menu = QMenu(self)
        menu.addAction("打开主窗口", self.raise_activate)
        menu.addSeparator()
        menu.addAction("退出", self._request_exit)
        self._tray.setContextMenu(menu)
        self._tray.activated.connect(self._tray_activated)
        self._tray.show()

    def _tray_activated(self, reason: QSystemTrayIcon.ActivationReason) -> None:
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            self.raise_activate()

    def _request_exit(self) -> None:
        # 让确认框有可见的父窗口，并让 Qt 在真正关窗时结束事件循环。
        if not self.isVisible() or self.isMinimized():
            self.raise_activate()
        self._exiting = True
        try:
            self.close()
        finally:
            self._exiting = False

    def shutdown(self) -> None:
        if self._shutdown_done:
            return
        self._shutdown_done = True
        if self._tray is not None:
            self._tray.hide()
        self._round_timer.stop()
        # 封面池里排着的图没人要了：先停掉，否则线程池析构要等 urlopen 超时
        self._cover_store.stop()
        if self.instance is not None:
            try:
                self.instance.close()
            except Exception:  # noqa: BLE001
                pass
        # 还在跑的线程不等它结束就被析构，Qt 会直接 qFatal 中止进程
        for worker in list(_LIVE_WORKERS):
            try:
                worker.request_stop()
                if worker.wait(2000):
                    _LIVE_WORKERS.discard(worker)
                # 等不到（比如卡在一次 HTTP 里）就留在集合里，别让它被析构
            except RuntimeError:  # 线程对象已经没了
                _LIVE_WORKERS.discard(worker)

    def closeEvent(self, event) -> None:
        if (not self._exiting and self._tray is not None and self._tray.isVisible()
                and QSystemTrayIcon.isSystemTrayAvailable()):
            event.ignore()
            self.hide()
            return
        if not self._can_leave_settings():
            event.ignore()
            return
        worker = self._worker
        if worker is not None:
            if self._close_when_done:
                event.ignore()
                return
            backup_running = self._task_kind in ("backup", "scheduled")
            box = QMessageBox(self)
            if backup_running:
                box.setWindowTitle("备份还在进行")
                box.setIcon(QMessageBox.Icon.Warning)
                box.setText("视频还在下载。直接退出会中断正在下载的文件。")
                box.setInformativeText("要停止下载并退出，还是等它下完？")
                exit_btn = box.addButton("停止下载并退出", QMessageBox.ButtonRole.DestructiveRole)
            else:
                box.setWindowTitle("任务还在进行")
                box.setIcon(QMessageBox.Icon.Information)
                box.setText("还有一个任务在跑。")
                box.setInformativeText("可以等它结束后自动退出，也可以留在窗口里等。")
                exit_btn = box.addButton("结束后自动退出", QMessageBox.ButtonRole.AcceptRole)
            stay_btn = box.addButton("继续等待", QMessageBox.ButtonRole.RejectRole)
            box.setDefaultButton(stay_btn)
            box.exec()
            if box.clickedButton() is not exit_btn:
                event.ignore()
                return
            # 弹窗运行期间任务可能已结束，或已接着启动盘点。只停止原来的下载。
            if self._worker is not None:
                self._close_when_done = True
                if backup_running and self._worker is worker:
                    worker.request_stop()
                    self.backup_stop_btn.setEnabled(False)
                    self._status("正在停止下载，收尾后自动退出…")
                    self.backup_phase.setText("正在停止，收尾后退出")
                else:
                    self._status("任务结束后会自动退出…")
                event.ignore()
                return

        self._save_geometry()
        self.shutdown()
        event.accept()


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def run(argv: list[str] | None = None) -> int:
    """启动桌面窗口，返回进程退出码。"""
    applog.setup_app_logging()
    logging.getLogger(__name__).info(
        "桌面端启动 v%s (platform=%s, frozen=%s)",
        __version__,
        sys.platform,
        getattr(sys, "frozen", False),
    )
    argv = list(sys.argv if argv is None else argv)
    app = QApplication.instance()
    if app is None:
        app = QApplication(argv)
    app.setApplicationName(APP_TITLE)
    app.setApplicationDisplayName(APP_TITLE)
    app.setOrganizationName("FavSentinel")
    app.setDesktopFileName("favsentinel")
    apply_theme(app)
    app.setWindowIcon(QIcon(make_app_icon(128)))

    instance = SingleInstance()
    if not instance.is_primary:
        if sys.stderr is not None:
            print("收藏夹守望已经在运行。", file=sys.stderr)
        return 0

    try:
        config.ensure_dirs()
        window = MainWindow(instance)
    except Exception as exc:
        logging.getLogger(__name__).exception("桌面界面启动失败")
        QMessageBox.critical(None, APP_TITLE, f"界面启动失败：{_exc_text(exc)}")
        instance.close()
        return 1

    window.instance = instance
    window.install_tray()
    instance.activated.connect(window.raise_activate)
    app.aboutToQuit.connect(window.shutdown)
    window.show()
    return int(app.exec())


def main(argv: list[str] | None = None) -> int:
    """兼容入口（也方便测试直接调用）。"""
    return run(argv)


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
