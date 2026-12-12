"""视频管理与详情。"""

from __future__ import annotations

from collections import Counter
from functools import partial

from PySide6.QtCore import QSize, Qt, QTimer, QEvent
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QApplication, QButtonGroup, QComboBox, QFrame, QGridLayout, QHBoxLayout, QLabel,
    QMenu, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget,
)

from . import backup, config, jobs, store, theme, desktop_flows as flows
from .desktop_common import Page, VIDEO_PAGE_SIZE
from .desktop_flows import exc_text as _exc_text
from .desktop_widgets import (
    VideoCard, VideoDetailDialog, WelcomeMark, clear_layout, online_state, open_url, video_action_icon,
)
from .theme import STATE_LABEL, STATE_ORDER
from .video_list import VideoList


class VideosMixin:
    def _build_videos_page(self) -> QWidget:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        tools = self.video_tools = QFrame()
        tools.setStyleSheet(f"""
            QPushButton {{padding:0 7px; min-height:36px; background:transparent; color:{theme.TEXT_2};
                          font-size:17px; border:none; border-radius:7px}}
            QPushButton:hover {{background:#F5F5FB; color:{theme.ACCENT}}}
            QPushButton:checked {{background:{theme.ACCENT_SOFT}; color:{theme.ACCENT}}}
            QPushButton[tab="true"] {{min-height:41px; border-radius:0; border-bottom:3px solid transparent}}
            QPushButton[tab="true"]:checked {{background:transparent; color:{theme.ACCENT};
                                              border-bottom-color:{theme.ACCENT}; font-weight:600}}
        """)
        bar = QHBoxLayout(tools)
        bar.setContentsMargins(30, 10, 17, 16)
        bar.setSpacing(10)
        self.quick_group = QButtonGroup(self)
        self.quick_tabs = {}
        for key, label in (("", "全部"), ("unavailable", "已失效"), ("none", "未备份"), ("verify", "待核对")):
            button = QPushButton(label)
            button.setCheckable(True)
            button.setProperty("tab", True)
            button.setProperty("label", label)
            button.setFixedHeight(44)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            self.quick_group.addButton(button)
            self.quick_tabs[key] = button
            button.clicked.connect(lambda checked, k=key: self._select_quick(k))
            bar.addWidget(button)
        self.quick_tabs[""].setChecked(True)
        self.archive_bar = QWidget()
        archive = QHBoxLayout(self.archive_bar)
        archive.setContentsMargins(0, 0, 0, 0)
        archive.setSpacing(13)
        self.archive_scope = QComboBox()
        self.archive_scope.setAccessibleName("归档记录所属收藏夹")
        self.archive_scope.setFixedWidth(174)
        self.archive_scope.activated.connect(self._select_archive_scope)
        archive.addWidget(self.archive_scope)
        self.return_current_btn = QPushButton("返回当前列表")
        self.return_current_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.return_current_btn.clicked.connect(lambda: self._set_archive_view(False))
        archive.addWidget(self.return_current_btn)

        self.archive_bar.setFixedHeight(44)
        self.archive_bar.hide()
        bar.addWidget(self.archive_bar)
        bar.addStretch(1)
        self.archive_btn = QPushButton("已归档")
        self.archive_btn.clicked.connect(lambda: self._set_archive_view(True))
        bar.addWidget(self.archive_btn)
        self.filter_btn = QPushButton(theme.nav_icon("filter", 21), " 筛选")
        self.filter_btn.setIconSize(QSize(21, 21))
        self.filter_btn.setFixedHeight(36)
        self.filter_btn.clicked.connect(self._video_filter_menu)
        bar.addWidget(self.filter_btn)
        line = QFrame()
        line.setFixedSize(1, 24)
        line.setStyleSheet(f"background:{theme.LINE}")
        bar.addWidget(line)
        self.view_group = QButtonGroup(self)
        self.view_list_btn = QPushButton()
        self.view_cards_btn = QPushButton()
        for index, button, icon, label in (
            (1, self.view_list_btn, "list", "图文列表"), (0, self.view_cards_btn, "grid", "封面网格")
        ):
            button.setIcon(theme.nav_icon(icon, 22))
            button.setIconSize(QSize(22, 22))
            button.setFixedSize(38, 36)
            button.setToolTip(label)
            button.setAccessibleName(label)
            button.setCheckable(True)
            self.view_group.addButton(button, index)
            bar.addWidget(button)
        self.view_list_btn.setChecked(True)
        self.view_group.idClicked.connect(self._switch_video_view)
        self.archive_note = QLabel("归档记录不参与自动备份，恢复显示不会重新收藏。")
        self.archive_note.setStyleSheet(f"padding-left:30px; color:{theme.TEXT_3}; font-size:15px")
        self.archive_note.hide()
        layout.addWidget(self.archive_note)
        layout.addWidget(tools)
        divider = self.video_divider = QFrame()
        divider.setFixedHeight(1)
        divider.setStyleSheet(f"background:{theme.LINE}")
        layout.addWidget(divider)

        self.filter_chips = QWidget()
        self.chips = QHBoxLayout(self.filter_chips)
        self.chips.setContentsMargins(28, 8, 18, 4)
        self.filter_chips.setStyleSheet(f"""
            QPushButton {{ color:{theme.ACCENT}; background:{theme.ACCENT_SOFT};
                           border:none; padding:0 12px; min-height:32px; border-radius:8px }}
            QPushButton:hover {{ background:#E0D9FB }}
            QPushButton#reset {{ background:transparent }}
        """)
        layout.addWidget(self.filter_chips)
        self.video_stack = QStackedWidget()
        self.video_stack.setContentsMargins(19, 0, 9, 0)
        self.video_grid_scroll = QScrollArea()
        self.video_grid_scroll.setWidgetResizable(True)
        self.video_grid_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.video_grid_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.video_grid_host = QWidget()
        self.video_grid_host.setObjectName("page")
        self.video_grid = QGridLayout(self.video_grid_host)
        self.video_grid.setContentsMargins(2, 12, 8, 12)
        self.video_grid.setHorizontalSpacing(20)
        self.video_grid.setVerticalSpacing(21)
        self.video_grid_scroll.setWidget(self.video_grid_host)
        self.video_grid_scroll.viewport().installEventFilter(self)
        self.video_stack.addWidget(self.video_grid_scroll)
        self.video_table = VideoList(self._cover_store)
        self.video_table.restore_requested.connect(lambda video: self._set_video_archived(video, False))
        self.video_table.opened.connect(lambda video: self._open_video_detail(video))
        self.video_table.context_requested.connect(lambda video, pos: self._video_context_menu(video, pos))
        self.video_stack.addWidget(self.video_table)
        self.video_stack.setCurrentIndex(1)
        layout.addWidget(self.video_stack, 1)

        self.empty_panel = QWidget()
        empty = QVBoxLayout(self.empty_panel)
        empty.setSpacing(14)
        empty.addStretch(1)
        self.welcome_mark = WelcomeMark()
        self.welcome_note = QLabel("登录不会自动下载视频")
        self.welcome_note.setObjectName("muted")
        self.empty_title = QLabel()
        self.empty_title.setStyleSheet("font-size:21px; font-weight:600")
        self.empty_hint = QLabel()
        self.empty_hint.setStyleSheet(f"font-size:15px; color:{theme.TEXT_3}")
        self.empty_action = QPushButton()
        self.empty_action.setProperty("variant", "primary")
        self.empty_action.clicked.connect(self._empty_clicked)
        self._long_actions.append(self.empty_action)
        self.empty_action.setStyleSheet("font-size:17px; padding:0 26px; min-height:44px; border-radius:9px")
        for widget in (self.welcome_mark, self.empty_title, self.empty_hint, self.empty_action, self.welcome_note):
            empty.addWidget(widget, 0, Qt.AlignmentFlag.AlignHCenter)
        empty.addStretch(1)
        layout.addWidget(self.empty_panel, 1)

        self.video_pager = QWidget()
        pager = QHBoxLayout(self.video_pager)
        pager.setContentsMargins(0, 6, 20, 6)
        pager.addStretch(1)
        self.video_prev_btn = QPushButton("上一页")
        self.video_prev_btn.clicked.connect(lambda: self._flip_video_page(-1))
        self.video_next_btn = QPushButton("下一页")
        self.video_next_btn.clicked.connect(lambda: self._flip_video_page(1))
        self.video_page_label = QLabel()
        for widget in (self.video_prev_btn, self.video_page_label, self.video_next_btn):
            pager.addWidget(widget)
        layout.addWidget(self.video_pager)
        self.archive_message = QFrame(self)
        self.archive_message.setObjectName("archiveMessage")
        self.archive_message.setStyleSheet(f"""
            QFrame#archiveMessage {{ background:{theme.ACCENT_SOFT}; border:1px solid #D5CBFF;
                                    border-radius:10px }}
        """)
        message = QHBoxLayout(self.archive_message)
        message.setContentsMargins(26, 3, 18, 3)
        message.addWidget(QLabel("已归档，已暂停该条自动备份。保留本地文件和 B 站收藏。"))
        self.undo_archive = QPushButton("撤销")
        self.undo_archive.setProperty("variant", "ghost")
        self.undo_archive.clicked.connect(lambda: self._set_video_archived(self._undo_video, False))
        message.addWidget(self.undo_archive)
        message.addStretch()
        self.archive_message.hide()
        self._undo_timer = QTimer(self, singleShot=True, interval=9000)
        self._undo_timer.timeout.connect(self.archive_message.hide)
        self._grid_timer = QTimer(self)
        self._grid_timer.setSingleShot(True)
        self._grid_timer.setInterval(150)
        self._grid_timer.timeout.connect(self._rebuild_video_grid)
        return page

    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Resize:
            video_scroll = getattr(self, "video_grid_scroll", None)
            if video_scroll is not None and obj is video_scroll.viewport():
                width = video_scroll.viewport().width()
                if width != self._video_view_width:  # 只变高不重建网格
                    self._video_view_width = width
                    if hasattr(self, "_grid_timer"):
                        self._grid_timer.start()
        return super().eventFilter(obj, event)

    def _reload_videos(self, reset_page: bool = False, conn=None) -> None:
        try:
            videos = self._with_db(lambda c: flows.collect_videos(c, self._videos_media or None), conn)
        except Exception as exc:  # noqa: BLE001
            self._video_read_failed(exc)
            return
        duplicates = Counter(video["bvid"] for video in videos)
        titles = Counter(row["title"] for row in self._folders.values())
        for video in videos:
            video["show_folder"] = duplicates[video["bvid"]] > 1
            name = video.get("favlist_title") or video["media_id"]
            video["favlist_title"] = f"{name} [{video['media_id']}]" if titles[name] > 1 else name
        self._videos = videos
        self._filter_videos(reset_page=reset_page)
        if reset_page:
            self.archive_message.hide()
        elif self._detail and self.stack.currentIndex() == Page.VIDEOS:
            self._refresh_video_detail(videos)

    def _video_read_failed(self, exc):
        self._videos = []
        self._filter_videos()
        self._show_video_tools(False)
        self.empty_title.setText("读取视频失败")
        self.empty_hint.setText("请检查本地状态库后重试")
        self.empty_action.setText("重试")
        self._empty_callback = self._reload_current_page
        self._status(f"读取视频失败：{_exc_text(exc)}")

    def _select_quick(self, key: str) -> None:
        self._quick = key
        self._state_filter = self._membership_filter = self._backup_filter = ""
        self.quick_tabs[key].setChecked(True)
        self._filter_videos()

    def _select_archive_scope(self):
        mid = self.archive_scope.currentData()
        if mid != self._videos_media:
            self._videos_media = mid
            self._reload_current_page(reset_page=True)

    def _set_archive_view(self, archived: bool) -> None:
        if archived == self._archive_view:
            return
        if archived:
            self._current_filters = (
                self._quick, self._state_filter, self._membership_filter, self._backup_filter,
                self._sort, self.video_search.text()
            )
            self.video_search.clear()
            self._quick = self._state_filter = self._membership_filter = self._backup_filter = self._sort = ""
        else:
            (self._quick, self._state_filter, self._membership_filter,
             self._backup_filter, self._sort, query) = self._current_filters
            self.video_search.setText(query)
        self._search_timer.stop()
        self._archive_view = archived
        self.archive_note.setVisible(archived)
        self.archive_bar.setVisible(archived)
        self.archive_btn.setVisible(not archived)
        self.archive_message.hide()
        for button in self.quick_tabs.values():
            button.setVisible(not archived)
        self.quick_tabs[self._quick].setChecked(True)
        self._filter_videos()

    def _filter_options(self):
        default_sort = "最近归档" if self._archive_view else "风险优先"
        online = {k: STATE_LABEL[k] for k in ("present", "unavailable", "missing")}
        return (
            ("线上状态", "_state_filter", {"": "全部", **online}),
            ("本地备份", "_backup_filter", {"": "全部", "backed_up": "已备份", "none": "未备份",
                                          "incomplete": "不完整", "verify": "待核对", "offline": "无法访问"}),
            ("收藏状态", "_membership_filter", {"": "全部", "in": "收藏中", "out": "已移出收藏夹"}),
            ("排序", "_sort", {"": default_sort, "lost": "最近失效", "date": "最近收藏", "title": "按标题"}),
        )

    def _video_filter_menu(self):
        popup = QFrame(self, Qt.WindowType.Popup)
        popup.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        popup.setObjectName("videoFilter")
        popup.setStyleSheet(f"QFrame#videoFilter {{background:white; border:1px solid {theme.LINE}; border-radius:12px}}")
        grid = QGridLayout(popup)
        grid.setContentsMargins(22, 19, 22, 18)
        grid.setSpacing(14)
        heading = QLabel("筛选")
        heading.setStyleSheet("font-size:19px; font-weight:600")
        grid.addWidget(heading, 0, 0, 1, 2)
        controls = {}
        for row, (title, attr, choices) in enumerate(self._filter_options(), 1):
            combo = QComboBox()
            combo.setAccessibleName(title)
            combo.setMinimumWidth(194)
            for key, label in choices.items():
                combo.addItem(label, key)
            value = getattr(self, attr)
            if self._quick == "unavailable" and attr == "_state_filter":
                value = self._quick
            if self._quick in ("none", "verify") and attr == "_backup_filter":
                value = self._quick
            combo.setCurrentIndex(combo.findData(value))
            controls[attr] = combo
            grid.addWidget(QLabel(title), row, 0)
            grid.addWidget(combo, row, 1)

        reset = QPushButton("重置")
        apply = QPushButton()
        apply.setProperty("variant", "primary")
        grid.addWidget(reset, 5, 0)
        grid.addWidget(apply, 5, 1)

        def preview():
            values = [combo.currentData() for combo in controls.values()]
            result = sum(self._matches(v, *values[:3]) for v in self._searched_videos())
            apply.setText(f"查看 {result:,} 条结果")

        def reset_choices():
            for combo in controls.values():
                combo.setCurrentIndex(0)

        def commit():
            for attr, combo in controls.items():
                setattr(self, attr, combo.currentData())
            self._quick = ""
            self.quick_tabs[""].setChecked(True)
            popup.close()
            self._filter_videos()

        for combo in controls.values():
            combo.currentIndexChanged.connect(preview)
        reset.clicked.connect(reset_choices)
        apply.clicked.connect(commit)
        preview()
        popup.adjustSize()
        origin = self.filter_btn.mapToGlobal(self.filter_btn.rect().bottomRight())
        popup.move(origin.x() - popup.width(), origin.y() + 5)
        popup.show()

    def _remove_filter(self, attr):
        setattr(self, attr, "")
        self._filter_videos()

    def _show_chips(self):
        clear_layout(self.chips)
        active = False
        for title, attr, choices in self._filter_options():
            value = getattr(self, attr)
            if value:
                active = True
                chip = QPushButton(choices[value] + "  ×")
                chip.setAccessibleName("移除" + title + "筛选")
                chip.clicked.connect(lambda checked, a=attr: self._remove_filter(a))
                self.chips.addWidget(chip)
        self.filter_chips.setVisible(active)
        if active:
            reset = QPushButton("清除")
            reset.setObjectName("reset")
            reset.clicked.connect(self._clear_filters)
            self.chips.addWidget(reset)
            self.chips.addStretch()

    def _clear_filters(self):
        self.video_search.clear()
        self._search_timer.stop()
        self._sort = ""
        self._select_quick("")

    def _searched_videos(self):
        query = self.video_search.text().strip().casefold()
        for video in self._videos:
            if bool(video.get("archived_at")) != self._archive_view:
                continue
            if not query or any(query in str(video.get(k) or "").casefold()
                                for k in ("title", "up_name", "bvid", "favlist_title")):
                yield video

    @staticmethod
    def _matches(video, state, status, membership):
        return ((not state or online_state(video) == state)
                and (not status or video["backup_status"] == status)
                and (not membership or video["in_favlist"] == (membership == "in")))

    def _filter_videos(self, reset_page: bool = True) -> None:
        """快捷标签独立计数。失效且没有备份的记录同时出现在两个标签下。"""
        if reset_page:
            self._close_detail()
            self._video_page = 0
        counts = Counter()
        rows = []
        for video in self._searched_videos():
            state, status = online_state(video), video["backup_status"]
            counts[state] += 1
            counts[status] += 1
            if self._quick and self._quick not in (state, status):
                continue
            if self._matches(video, self._state_filter, self._backup_filter, self._membership_filter):
                rows.append(video)

        def order(video):
            recent = -int(video.get("fav_time") or 0)
            if self._sort == "date":
                return recent
            if self._sort == "title":
                return (video.get("title") or video["bvid"]).casefold()
            state, status = video["state"], video["backup_status"]
            if state == "unavailable":
                return (0, status != "none", recent)
            return (1, STATE_ORDER.get(state, 9), recent)

        if self._archive_view and not self._sort:
            rows.sort(key=lambda video: video["archived_at"], reverse=True)
        elif self._sort == "lost":
            rows.sort(key=lambda video: video.get("unavailable_at") or "", reverse=True)
        else:
            rows.sort(key=order)
        if not self._archive_view:
            for key, button in self.quick_tabs.items():
                if key:
                    button.setText(f"{button.property('label')} {counts[key]:,}")
        self._show_chips()
        self._video_rows = rows
        self.video_count.setText(f"{len(rows):,}")
        self._sync_video_pager()
        self.video_stack.setVisible(bool(rows))
        self.empty_panel.setVisible(not rows)
        welcome = not self._folders and not self._videos and not self._logged_in and not self._archive_view
        self._show_video_tools(welcome)
        if not rows:
            self._show_empty()
        if self.video_stack.currentIndex() == 1:
            self.video_table.set_rows(rows)
            if reset_page:
                self.video_table.scrollToTop()
        else:
            self._rebuild_video_grid()
            if reset_page:
                self.video_grid_scroll.verticalScrollBar().setValue(0)

    def _show_video_tools(self, welcome):
        self.video_tools.setVisible(not welcome)
        self.video_divider.setVisible(not welcome)
        self.welcome_note.setVisible(welcome)
        self.welcome_mark.setVisible(welcome)
        if self.stack.currentIndex() == Page.VIDEOS:
            self.video_search.setPlaceholderText("搜索已归档视频" if self._archive_view else "搜索标题、UP 主、BV 号")
            for widget in (self.video_search, self.video_count):
                widget.setVisible(not welcome)
            for widget in (self.scan_btn, self.scan_scope):
                widget.setVisible(not welcome and not self._archive_view)
            self.manage_btn.setVisible(not welcome)
            self.mode_btn.setVisible(bool(self._videos_media) and not self._archive_view)
            title = self.page_title.toolTip() or "全部视频"
            if self._archive_view:
                self.archive_scope.clear()
                self.archive_scope.addItem("全部收藏夹", "")
                for mid, folder in self._folders.items():
                    self.archive_scope.addItem(folder["title"] or mid, mid)
                self.archive_scope.setCurrentIndex(self.archive_scope.findData(self._videos_media))
                self.return_current_btn.setText("返回当前列表" if self._videos_media else "返回全部视频")
                self.page_title.setText("已归档")
            else:
                self.page_title.setText(self.page_title.fontMetrics().elidedText(title, Qt.TextElideMode.ElideRight, 224))

    def _show_empty(self):
        if self.video_search.text().strip() or self._quick or self._state_filter or self._membership_filter or self._backup_filter:
            title, hint, action, callback = "没有匹配的视频", "试试其他关键词或筛选条件", "清除筛选", self._clear_filters
        elif self._archive_view:
            title, hint, action = "暂无已归档的视频", "归档的视频会显示在这里", "返回当前列表"
            callback = self.return_current_btn.click
        elif self._videos:
            title, hint, action = "当前列表为空", "这里的视频都已归档", "查看已归档"
            callback = partial(self._set_archive_view, True)
        elif not self._logged_in and not self._folders:
            title, hint = "从收藏夹开始", "登录后，检查视频是否失效、是否已有备份。"
            action, callback = "扫码登录 B 站", self._open_login
        elif not self._logged_in:
            title, hint, action, callback = "还没有视频", "登录 B 站账号后即可读取收藏夹", "扫码登录", self._open_login
        elif not self._folders:
            title, hint, action, callback = "还没有收藏夹", "从 B 站读取你的收藏夹列表", "刷新收藏夹", self._refresh_folders
        else:
            title, hint, action, callback = "还没有视频", "扫描收藏夹以更新视频列表", "立即扫描", self.scan_btn.click
        self.empty_title.setText(title)
        self.empty_hint.setText(hint)
        icon = video_action_icon("login") if callback == self._open_login else QIcon()
        self.empty_action.setIcon(icon)
        self.empty_action.setIconSize(QSize(20, 20))
        self.empty_action.setText(action)
        self._empty_callback = callback

    def _empty_clicked(self):
        self._empty_callback()

    def _video_page_total(self) -> int:
        return max(1, (len(self._video_rows) + VIDEO_PAGE_SIZE - 1) // VIDEO_PAGE_SIZE)

    def _sync_video_pager(self) -> None:
        total = self._video_page_total()
        self._video_page = max(0, min(self._video_page, total - 1))
        # 分页器只管卡片视图；表格一次列全，留着它只会空转
        self.video_pager.setVisible(
            self.video_stack.currentIndex() == 0 and len(self._video_rows) > VIDEO_PAGE_SIZE
        )
        self.video_page_label.setText(f"{self._video_page + 1} / {total}")
        self.video_prev_btn.setEnabled(self._video_page > 0)
        self.video_next_btn.setEnabled(self._video_page < total - 1)

    def _switch_video_view(self, index: int) -> None:
        if self.video_stack.currentIndex() == index:
            return
        self._close_detail()
        if index == 0:
            first = max(0, self.video_table.rowAt(0))
            self._video_page = first // VIDEO_PAGE_SIZE
        else:
            offset = self.video_grid_scroll.verticalScrollBar().value()
            first = self._video_page * VIDEO_PAGE_SIZE
            for i in range(len(self._video_page_rows())):
                item = self.video_grid.itemAt(i)
                if item and item.geometry().bottom() >= offset:
                    first += i
                    break
        self.video_table.set_remote_enabled(index == 1)
        self.video_stack.setCurrentIndex(index)
        self._sync_video_pager()
        if index == 1:
            self.video_table.set_rows(self._video_rows)
            self.video_table.scrollTo(self.video_table.model().index(first, 0),
                                      VideoList.ScrollHint.PositionAtTop)
        else:
            self._rebuild_video_grid()
            self._grid_anchor = first % VIDEO_PAGE_SIZE
            QTimer.singleShot(0, self, self._scroll_grid_to_anchor)

    def _scroll_grid_to_anchor(self):
        self.video_grid.activate()
        item = self.video_grid.itemAt(self._grid_anchor)
        if item:
            self.video_grid_scroll.verticalScrollBar().setValue(item.geometry().top() - 12)


    def _flip_video_page(self, delta: int) -> None:
        self._close_detail()
        self._video_page += delta
        self._sync_video_pager()
        self._rebuild_video_grid()
        self.video_grid_scroll.verticalScrollBar().setValue(0)

    def _rebuild_video_grid(self) -> None:
        if self.stack.currentIndex() != Page.VIDEOS or self.video_stack.currentIndex() != 0:
            return
        rows = self._video_page_rows()
        avail = max(320, self.video_grid_scroll.viewport().width() - 10)
        spacing = self.video_grid.horizontalSpacing()
        columns = max(1, min(6, (avail + spacing) // (280 + spacing)))
        card_width = int((avail - spacing * (columns - 1)) / columns)
        signature = (
            self._video_page,
            columns,
            card_width,
            tuple(rows),  # 同一 BV 在不同夹里的状态、时间和备份来源各自独立
        )
        self._cover_store.prune(str(v.get("bvid") or "") for v in rows)
        if signature == self._grid_sig:
            return  # 只是窗口变高/没换列宽：48 张卡不必重造
        self._grid_sig = signature

        grid = self.video_grid
        clear_layout(grid)
        self._video_cards = {}
        for column in range(12):
            grid.setColumnStretch(column, 0)
        # 窄窗口时 used_rows 可达 24–48，只清 range(12) 会留下底部拉伸空白
        for row in range(max(12, self._grid_used_rows + 2)):
            grid.setRowStretch(row, 0)
        if not rows:
            self.video_grid_host.setMinimumHeight(0)
            self._grid_used_rows = 1
            return

        for index, video in enumerate(rows):
            card = VideoCard(video, self._cover_store, width=card_width, parent=self.video_grid_host)
            card.opened.connect(lambda _bv, v=video: self._open_video_detail(v))
            if video.get("archived_at"):
                card.restore_requested.connect(lambda v=video: self._set_video_archived(v, False))
            card.context_requested.connect(lambda _bv, pos, v=video: self._video_context_menu(v, pos))
            grid.addWidget(
                card,
                index // columns,
                index % columns,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop,
            )
            card.show()
            self._video_cards.setdefault(str(video.get("bvid") or ""), []).append(card)
        self._grid_used_rows = (len(rows) - 1) // columns + 1
        grid.setColumnStretch(columns, 1)
        grid.setRowStretch(self._grid_used_rows, 1)
        self.video_grid_host.setMinimumHeight(grid.minimumSize().height())
        grid.activate()

    def _video_page_rows(self) -> list[dict]:
        start = self._video_page * VIDEO_PAGE_SIZE
        return self._video_rows[start:start + VIDEO_PAGE_SIZE]

    def _on_cover_ready(self, bvid: str) -> None:
        pixmap = self._cover_store.pixmap(bvid)
        if pixmap is None:
            return
        if self._detail and self._detail.video.get("bvid") == bvid:
            self._detail.thumb.set_pixmap(pixmap)
            self._detail.thumb.show()
        for card in self._video_cards.get(bvid, []):
            try:
                card.set_cover(pixmap)
            except RuntimeError:  # 卡片已被销毁
                continue

    def _video_context_menu(self, video: dict, global_pos) -> None:
        """视频右键菜单：卡片与表格共用一份。"""
        bvid = str(video.get("bvid") or "")
        root = str(config.backup_root(config.load_config()) or "")
        menu = QMenu(self)
        menu.setToolTipsVisible(True)
        archived = bool(video.get("archived_at"))
        archive_action = menu.addAction(
            theme.nav_icon("restore" if archived else "archive"), "恢复显示" if archived else "归档"
        )
        archive_action.setEnabled(self._worker is None)
        archive_action.setToolTip(
            "恢复到当前列表，不改变 B 站收藏" if archived
            else "从当前列表隐藏，暂停此收藏夹中该视频的自动备份。保留本地文件和 B 站收藏。"
        )
        menu.addSeparator()
        detail_action = menu.addAction(theme.nav_icon("detail"), "查看详情")
        copy_action = menu.addAction(theme.nav_icon("copy"), "复制 BV 号")
        web_action = menu.addAction(theme.nav_icon("external"), "在 B 站打开")
        open_root = menu.addAction(theme.nav_icon("folder"), "打开备份根目录") if root else None
        chosen = menu.exec(global_pos)
        menu.deleteLater()
        if chosen is None:
            return
        if chosen is archive_action:
            self._set_video_archived(video, not archived)
        elif chosen is detail_action:
            self._open_video_detail(video)
        elif chosen is copy_action:
            QApplication.clipboard().setText(bvid)
            self._status(f"已复制：{bvid}")
        elif chosen is web_action:
            open_url(f"https://www.bilibili.com/video/{bvid}")
            self._status("已交给浏览器打开（会联网）")
        elif open_root is not None and chosen is open_root:
            self._open_path(root)

    def _set_video_archived(self, video: dict, archived: bool) -> None:
        if self._worker is not None:
            self._status("当前任务完成后才能更新归档状态")
            return
        try:
            with jobs.exclusive_run():
                changed = self._with_db(
                    lambda conn: store.set_archived(conn, video["media_id"], video["bvid"], archived)
                )
        except jobs.AlreadyRunning:
            self._status("扫描或备份正在进行，请在完成后再操作")
            return
        except Exception as exc:  # noqa: BLE001
            self._status(f"更新归档状态失败：{_exc_text(exc)}")
            return
        self._plan_loaded = False
        self._close_detail()
        self.archive_message.hide()
        if self.stack.currentIndex() == Page.VIDEOS:
            self._reload_videos()
        else:
            self._reload_current_page()
        if not changed:
            self._status("记录已变化，已重新读取本地数据")
        elif archived:
            self._status("已归档，暂停该条自动备份。可在「已归档」中恢复显示。")
            self._undo_video = video
            self._place_archive_message()
            self.archive_message.show()
            self.archive_message.raise_()
            self._undo_timer.start()
        else:
            self._status("已恢复显示，B 站收藏未改变")

    def _place_archive_message(self):
        message = self.archive_message
        message.adjustSize()
        message.move((self.width() - message.width()) // 2, self.height() - message.height() - 62)

    def _open_video_by_id(self, mid, bvid):
        try:
            records = self._with_db(lambda conn: flows.collect_videos(conn, str(mid)))
        except Exception as exc:  # noqa: BLE001
            self._status(f"读取视频失败：{_exc_text(exc)}")
            return
        record = next((v for v in records if v["bvid"] == bvid), None)
        if record:
            self._open_video_detail(record)
        else:
            self._status("当前收藏夹中找不到该视频记录")

    def _refresh_video_detail(self, records=None):
        if self._detail is None:
            return
        video = self._detail.video
        offset = self._detail.scroll.verticalScrollBar().value()
        self._close_detail()
        if records is None:
            self._open_video_by_id(video["media_id"], video["bvid"])
        else:
            for record in records:
                if record["media_id"] == video["media_id"] and record["bvid"] == video["bvid"]:
                    self._open_video_detail(record)
                    break
        if self._detail:
            bar = self._detail.scroll.verticalScrollBar()
            QTimer.singleShot(0, bar, lambda: bar.setValue(offset))

    def _open_video_detail(self, video: dict) -> None:
        if self._detail is not None and all(
            self._detail.video.get(key) == video.get(key) for key in ("media_id", "bvid")
        ):
            return
        self._close_detail()
        media_id = str(video.get("media_id") or "")
        bvid = str(video.get("bvid") or "")
        root = str(config.backup_root(config.load_config()) or "")

        def _files_of(conn):
            # 账本属于目录不属于夹：按本夹来源路径读，后认领者才不会看到空明细
            directories = backup.DirectoryMap(conn, root)
            if media_id not in directories.titles:
                return [], "", False
            sources = directories.sources(media_id, cached=True)
            scopes = [src["path"] for src in sources]
            files = [dict(r) for r in store.backup_files_of(conn, media_id, bvid, scopes=scopes)]
            destination = next((src["path"] for src in sources if src["source"] == "own"), "")
            estimated = False
            if not destination and directories.root and not directories.root_protected:
                # 展示预计位置，不在查看详情时替用户分配或创建目录。
                name = backup.own_dir_name(directories.titles[media_id], media_id, directories.titles)
                destination = str(directories.root / name)
                estimated = True
            return files, destination, estimated

        try:
            files, destination, estimated = self._with_db(_files_of)
        except Exception as exc:  # noqa: BLE001
            self._status(f"读取备份文件失败：{_exc_text(exc)}")
            return
        data = dict(video)
        data["backup_files"] = files
        data["destination"] = destination
        data["destination_estimated"] = estimated
        data["verify_dir"] = next((f["scope"] for f in files if f["kind"] == "archive"), "")
        detail = VideoDetailDialog(data, backup_root=root, parent=self)
        self._detail = detail
        self._long_actions.extend(detail.task_actions)
        if self._worker is not None:
            for button in detail.task_actions:
                button.setEnabled(False)
        if self.stack.currentIndex() == Page.VIDEOS and self.video_stack.currentIndex() == 1:
            self.video_table.detail_open = True
            for row, item in enumerate(self._video_rows):
                if item["media_id"] == media_id and item["bvid"] == bvid:
                    self.video_table.selectRow(row)
                    break
        detail.backup_requested.connect(lambda force: self._backup_one(video, force=force))
        detail.locate_requested.connect(lambda: self._locate_backup(video))
        detail.archive_requested.connect(lambda archived: self._set_video_archived(video, archived))
        detail.check_requested.connect(lambda: self._check_local(media_id))
        detail.settings_requested.connect(lambda: self._show_settings(0))
        detail.sources_requested.connect(lambda: self._show_backup_for(media_id, tab=1))
        detail.finished.connect(self._detail_closed)
        detail.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self._place_detail()
        detail.show()
        detail.raise_()
        detail.setFocus()

    def _detail_closed(self):
        if self._detail:
            for button in self._detail.task_actions:
                self._long_actions.remove(button)
        self._detail = None
        self.video_table.detail_open = False
        self.video_table.clearSelection()

    def _close_detail(self):
        if self._detail is not None:
            self._detail.reject()

    def _place_detail(self):
        if self._detail is not None:
            width = min(570, max(425, round(self.width() * .37)))
            self._detail.setGeometry(self.width() - width, 0, width, self.height())

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._place_detail()
        if self.archive_message.isVisible():
            self._place_archive_message()
