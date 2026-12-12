"""收藏夹管理、首次扫描、变化记录和各页面通用布局。"""

from __future__ import annotations

from datetime import date, timedelta

from PySide6.QtCore import Qt, QSignalBlocker
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QFrame, QHeaderView, QHBoxLayout, QLineEdit,
    QListWidget, QMenu, QMessageBox, QPushButton, QScrollArea,
    QStackedWidget, QTableWidget, QVBoxLayout, QWidget,
)

from . import config, desktop_flows as flows, jobs, store, theme
from .desktop_common import APP_TITLE, BACKUP_LABELS, Page
from .desktop_shell import SheetDialog
from .desktop_tables import _VideoCell, _button, _label, _set_action, _set_text, _set_video
from .desktop_widgets import BiliCheckBox, EmptyState, ItemTooltipDelegate, fmt_ts


class PagesMixin:
    def _new_page(self) -> tuple[QScrollArea, QVBoxLayout]:
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(20, 16, 20, 18)
        layout.setSpacing(12)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.setWidget(page)
        return scroll, layout

    @staticmethod
    def _prepare_table(table: QTableWidget) -> None:
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setAlternatingRowColors(False)
        table.verticalHeader().setVisible(False)
        table.verticalHeader().setDefaultSectionSize(38)
        table.horizontalHeader().setHighlightSections(False)
        table.horizontalHeader().setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        table.setWordWrap(False)
        table.setShowGrid(False)
        table.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setVerticalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        table.setMouseTracking(True)
        table.setItemDelegate(ItemTooltipDelegate(table))

    def _task_table(self, headers, widths, video_column=0):
        table = QTableWidget(0, len(headers))
        self._prepare_table(table)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().setDefaultSectionSize(80)
        table.horizontalHeader().setMinimumSectionSize(32)
        table.horizontalHeader().setStretchLastSection(False)
        for column, width in enumerate(widths):
            if width:
                table.setColumnWidth(column, width)
            else:
                table.horizontalHeader().setSectionResizeMode(column, QHeaderView.ResizeMode.Stretch)
        table.setItemDelegateForColumn(video_column, _VideoCell(table, self._cover_store))
        table.setStyleSheet(f"""
            QTableWidget {{border:none; background:white;}}
            QHeaderView::section {{background:white; color:{theme.TEXT_2}; padding:10px; border:none;}}
            QTableWidget::item {{padding:4px 10px; border-bottom:1px solid {theme.LINE_SOFT};}}
        """)
        return table

    def _flat_page(self):
        page = QWidget()
        page.setObjectName("page")
        layout = QVBoxLayout(page)
        layout.setContentsMargins(28, 8, 24, 12)
        layout.setSpacing(12)
        return page, layout

    def _build_favlists_page(self):
        page, layout = self._flat_page()
        top = QHBoxLayout()
        self.folder_summary = _label(muted=True)
        top.addWidget(self.folder_summary, 1)
        self.schedule_link = _button("", lambda: self._show_settings(1), "ghost")
        top.addWidget(self.schedule_link)
        layout.addLayout(top)
        actions = QHBoxLayout()
        self.all_folders = BiliCheckBox("全选")
        self.all_folders.clicked.connect(self._toggle_visible_folders)
        actions.addWidget(self.all_folders)
        self.batch_mode = _button("批量修改", lambda: self._choose_mode(self._selected_folders(), self.batch_mode))
        actions.addWidget(self.batch_mode)
        actions.addStretch()
        self.folder_search = QLineEdit()
        self.folder_search.setMaximumWidth(260)
        self.folder_search.setClearButtonEnabled(True)
        self.folder_search.setPlaceholderText("搜索收藏夹")
        self.folder_search.textChanged.connect(self._filter_folders)
        actions.addWidget(self.folder_search)
        refresh = _button("同步收藏夹", self._refresh_folders, "primary")
        actions.addWidget(refresh)
        layout.addLayout(actions)
        self.folder_table = self._task_table(
            ["", "收藏夹", "管理方式", "最近成功扫描", "操作"], [44, 0, 170, 170, 138], 1)
        self.folder_table.cellClicked.connect(self._folder_cell_clicked)
        self.folder_empty = EmptyState("还没有收藏夹", "登录后同步收藏夹，再选择需要扫描的范围。")
        self.folder_stack = QStackedWidget()
        self.folder_stack.addWidget(self.folder_table)
        self.folder_stack.addWidget(self.folder_empty)
        layout.addWidget(self.folder_stack, 1)
        self._long_actions.append(refresh)
        self._long_containers.extend([self.folder_table, self.batch_mode, self.all_folders])
        self._folder_checks = {}
        return page

    def _folder_cell_clicked(self, row, column):
        mid = self.folder_table.item(row, 1).data(Qt.ItemDataRole.UserRole)["media_id"]
        if column == 1:
            self._show_favlist_videos(mid)
        elif column == 0:
            self._folder_checks[mid].toggle()

    def _reload_favlists(self, conn=None):
        try:
            rows = self._with_db(flows.favlist_rows, conn)
            scopes = sorted({p for r in rows for p in r["scopes"]})
            n = self._with_db(lambda c: store.backup_stats(c, "", scopes=scopes), conn)["backed_up"] if scopes else 0
        except Exception as exc:  # noqa: BLE001
            self._status(f"读取收藏夹失败 · {flows.exc_text(exc)}")
            return
        monitoring = sum(bool(r["selected"]) for r in rows)
        self.folder_summary.setText(f"共 {len(rows)} 个收藏夹    ·    监控 {monitoring} 个    ·    已备份 {n} 条")
        self.schedule_link.setText(self._schedule_text() + "   ›")
        table = self.folder_table
        selected = set(self._selected_folders())
        self._folder_checks.clear()
        table.setRowCount(0)
        table.setRowCount(len(rows))
        self.folder_stack.setCurrentIndex(0 if rows else 1)
        for i, row in enumerate(rows):
            mid = row["media_id"]
            data = self._folders[mid]
            check = BiliCheckBox()
            check.setAccessibleName("选择 " + row["title"])
            check.setChecked(mid in selected)
            self._folder_checks[mid] = check
            check.toggled.connect(self._sync_batch)
            _set_action(table, i, 0, check)
            count = row["counts"]["total"] if data["last_ok_at"] or row["counts"]["total"] else data["media_count"]
            subtitle = f"{count} 个视频" if count is not None else "尚未扫描"
            if data["monitor_paused"]:
                subtitle = "连续无法读取，已暂停"
            elif data["scan_failed"]:
                subtitle = "上次扫描失败，保留之前的结果"
            elif data["offline_sources"] and data["offline_sources"] != "[]":
                subtitle = "备份来源不可用"

            _set_video(table, i, 1, dict(row, bvid="fav-" + mid, subtitle=subtitle))
            mode = flows.folder_mode(data)
            button = QPushButton(flows.MODE_LABELS[mode] + "  ▾")
            button.clicked.connect(lambda _, key=mid, b=button: self._choose_mode(key, b))
            button.setFixedSize(148, 36)
            if mode != "manual":
                color = theme.ORANGE if mode in ("paused", "legacy") else theme.ACCENT
                button.setStyleSheet(f"color:{color}; padding:0 10px; min-height:34px")
            _set_action(table, i, 2, button)
            _set_text(table, i, 3, fmt_ts(data["last_ok_at"]) if data["last_ok_at"] else "尚未成功扫描")
            action = "重新扫描" if data["scan_failed"] else "扫描此夹"
            buttons = QWidget()
            actions = QHBoxLayout(buttons)
            actions.setContentsMargins(0, 0, 0, 0)
            actions.setSpacing(0)
            actions.addWidget(_button(action, lambda key=mid: self._start_scan([key]), "ghost"))
            more = QPushButton(theme.nav_icon("more", 20), "")
            more.setAccessibleName(f"{row['title']}的更多操作")
            more.setProperty("variant", "ghost")
            more.setFixedWidth(36)
            more.setStyleSheet("padding:0")
            more.clicked.connect(lambda _, key=mid, b=more: self._folder_menu(b.mapToGlobal(b.rect().bottomLeft()), key))
            actions.addWidget(more)
            table.setCellWidget(i, 4, buttons)
        self._filter_folders()

    def _filter_folders(self):
        query = self.folder_search.text().casefold().strip()
        for i, (mid, check) in enumerate(self._folder_checks.items()):
            hidden = query not in self._folders[mid]["title"].casefold()
            self.folder_table.setRowHidden(i, hidden)
            if hidden:
                with QSignalBlocker(check):
                    check.setChecked(False)
        self._sync_batch()

    def _selected_folders(self):
        return [mid for mid, check in self._folder_checks.items() if check.isChecked()]

    def _toggle_visible_folders(self, checked):
        for i, check in enumerate(self._folder_checks.values()):
            with QSignalBlocker(check):
                check.setChecked(checked and not self.folder_table.isRowHidden(i))
        self._sync_batch()

    def _sync_batch(self):
        n = len(self._selected_folders())
        visible = sum(not self.folder_table.isRowHidden(i) for i in range(len(self._folder_checks)))
        self.all_folders.setChecked(bool(n and n == visible))
        self.batch_mode.setText(f"修改 {n} 个收藏夹  ▾" if n else "批量修改")
        self.batch_mode.setEnabled(bool(n) and self._worker is None)

    def _schedule_text(self):
        if not self.cfg.get("schedule_enabled"):
            return "定时未开启 · 去设置"
        return f"定时设置 · 每天 {self.cfg.get('schedule_time', '00:00')}"

    def _choose_mode(self, media_id, anchor):
        ids = [media_id] if isinstance(media_id, str) else list(media_id or [])
        if not ids or self._worker:
            return
        current = flows.folder_mode(self._folders[ids[0]]) if len(ids) == 1 else ""
        menu = QDialog(self, Qt.WindowType.Popup | Qt.WindowType.FramelessWindowHint)
        menu.setFixedWidth(364)
        menu.setObjectName("modePopup")
        menu.setStyleSheet(f"QDialog#modePopup {{background:white; border:1px solid {theme.LINE};}}")
        layout = QVBoxLayout(menu)
        layout.setContentsMargins(12, 14, 12, 10)
        layout.setSpacing(5)
        title = "管理方式" if len(ids) == 1 else f"修改 {len(ids)} 个收藏夹的管理方式"
        layout.addWidget(_label("  " + title, title=True))
        if current == "paused":
            layout.addWidget(_label("  连续无法读取，重新选择模式可恢复", muted=True))
        if current == "legacy":
            layout.addWidget(_label("  旧设置仍生效，选择新模式后替换", muted=True))
        modes = (("manual", "folder", "需要时手动扫描或备份"),
                 ("watch", "changes", "定时检查视频状态，仍可手动备份"),
                 ("backup", "backup", "定时扫描后补齐缺少的备份"))
        for i, (mode, icon, hint) in enumerate(modes, 1):
            button = QPushButton()
            button.setAccessibleName(flows.MODE_LABELS[mode] + "，" + hint)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            button.setFixedHeight(66)
            active = mode == current
            button.setStyleSheet(f"""
                QPushButton {{border:none; padding:0; min-height:66px; background:{theme.ACCENT_SOFT if active else theme.BG}; border-radius:8px}}
                QPushButton:hover, QPushButton:focus {{background:{theme.ACCENT_SOFT if active else theme.GREY_SOFT}}}
                QLabel {{ background:transparent; }}
            """)
            line = QHBoxLayout(button)
            line.setContentsMargins(12, 4, 12, 4)
            line.setSpacing(13)
            mark = _label()
            mark.setPixmap(theme.nav_icon(icon, 22).pixmap(22, 22))
            line.addWidget(mark)
            copy = QVBoxLayout()
            copy.setSpacing(0)
            name = _label(flows.MODE_LABELS[mode])
            name.setStyleSheet(f"font-size:16px; font-weight:600; color:{theme.ACCENT if active else theme.TEXT}")
            copy.addWidget(name)
            copy.addWidget(_label(hint, muted=True))
            line.addLayout(copy, 1)
            if active:
                tick = _label("✓")
                tick.setStyleSheet(f"color:{theme.ACCENT}; font-weight:700; font-size:20px")
                line.addWidget(tick)
            for child in button.findChildren(QWidget):
                child.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
            button.clicked.connect(lambda _, choice=i: menu.done(choice))
            layout.addWidget(button)
        layout.addWidget(_button(self._schedule_text() + "   ›", lambda: menu.done(4), "ghost"))
        menu.adjustSize()
        pos = anchor.mapToGlobal(anchor.rect().bottomLeft())
        screen = anchor.screen().availableGeometry()
        if pos.y() + menu.height() > screen.bottom():
            pos.setY(max(screen.top(), pos.y() - anchor.height() - menu.height()))
        pos.setX(min(pos.x(), screen.right() - menu.width()))
        menu.move(pos)
        choice = menu.exec()
        menu.deleteLater()
        if choice == 4:
            self._show_settings(1)
        elif choice:
            self._change_mode(ids, modes[choice - 1][0])

    def _change_mode(self, ids, mode):
        if mode != "backup":
            self._save_modes(ids, mode)
            return
        self._ensure_backup_root(lambda: self._preview_mode(ids))

    def _preview_mode(self, ids):
        def job(worker, stop):
            cfg = config.load_config()
            root = config.backup_root(cfg)
            if not root or not root.is_dir():
                raise ValueError("备份目录无法访问，请检查磁盘或更改保存位置。")
            plans = [flows.plan(mid, cfg)["favlists"][0] for mid in ids]
            status = flows.schedule_status() if cfg.get("schedule_enabled") else {}
            return plans, status, root

        def done(data):
            self._status("已核对首次备份范围")
            self._after_task = lambda: self._confirm_mode(ids, *data)

        self._start_task("mode-preview", job, "正在核对首次备份范围…", with_lock=True, on_ok=done)

    def _confirm_mode(self, ids, plans, status, root):
        dialog = SheetDialog(self)
        dialog.setWindowTitle("监控并备份")
        dialog.setFixedWidth(550)
        layout = dialog.body
        layout.setContentsMargins(26, 24, 26, 24)
        layout.setSpacing(14)
        layout.addWidget(_label("开启监控并备份？", title=True))
        count = sum(plan["counts"]["to_download"] for plan in plans)
        unknown = any(not self._folders[mid]["last_ok_at"] for mid in ids)
        offline = any(w["kind"] == "source_unreadable" for plan in plans for w in plan["warnings"])
        value = "首次扫描后确定数量，可能包含全部历史视频" if unknown else f"预计补下 {count} 条，包含历史视频"
        if offline:
            value = "部分来源无法读取，恢复连接前跳过对应收藏夹"
        if len(ids) == 1:
            root = next((s["path"] for s in plans[0]["sources"] if s["source"] == "own"), root)
        when = "定时未开启，保存后可前往设置" if not status else "定时尚未生效，请检查系统设置"
        if status.get("active") and status.get("enabled") and status.get("next"):
            when = "下次执行  " + status["next"]
        if len(plans) > 1:
            folders = QListWidget()
            folders.setFixedHeight(min(130, len(plans) * 28 + 10))
            for plan in plans:
                folders.addItem(f"{plan['title']}    ·    预计 {plan['counts']['to_download']} 条")
            layout.addWidget(folders)
        else:
            folder = _label(plans[0]["title"])
            folder.setWordWrap(True)
            layout.addWidget(folder)
        for label, text, edit, index in (("保存到", str(root), "更改目录", 2), ("执行时间", when, "调整时间", 3)):
            line = QHBoxLayout()
            line.addWidget(_label(label, muted=True))
            field = _label(text)
            field.setToolTip(text)
            field.setText(field.fontMetrics().elidedText(text, Qt.TextElideMode.ElideMiddle, 290))
            line.addWidget(field, 1)
            line.addWidget(_button(edit, lambda code=index: dialog.done(code), "ghost"))
            layout.addLayout(line)
        summary = _label(value)
        summary.setStyleSheet(f"background:{theme.ACCENT_SOFT}; color:{theme.ACCENT}; padding:13px; "
                              "border-radius:8px; font-weight:600; font-size:16px")
        summary.setWordWrap(True)
        layout.addWidget(summary)
        note = _label("现在不会下载。执行前会再次核对文件，跳过已归档和已完成的视频。", muted=True)
        note.setWordWrap(True)
        layout.addWidget(note)
        actions = QHBoxLayout()
        if len(ids) == 1:
            def view():
                dialog.reject()
                self._show_backup_for(ids[0])
            actions.addWidget(_button("查看清单", view, "ghost"))
        actions.addStretch()
        actions.addWidget(_button("取消", dialog.reject))
        actions.addWidget(_button("保存模式", dialog.accept, "primary"))
        layout.addLayout(actions)
        choice = dialog.exec()
        if choice in (2, 3):
            self._show_settings(choice - 2)
        elif choice == 1:
            self._enable_auto_backup(lambda: self._save_modes(ids, "backup"))
        dialog.deleteLater()

    def _save_modes(self, ids, mode):
        try:
            with jobs.exclusive_run():
                self._with_db(lambda c: store.set_modes(c, ids, mode))
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, APP_TITLE, f"管理方式未更改。{flows.exc_text(exc)}")
            return
        self._toggle_visible_folders(False)
        self._reload_all()
        note = "仅手动执行" if mode == "manual" else self._schedule_text()
        self._status(f"已将 {len(ids)} 个收藏夹设为{flows.MODE_LABELS[mode]}    ·    {note}")

    def _folder_menu(self, pos, mid=""):
        menu = QMenu(self)
        if mid:
            menu.addAction("扫描此夹", lambda: self._start_scan([mid])).setEnabled(self._worker is None)
            menu.addAction("查看备份计划", lambda: self._show_backup_for(mid))
            menu.addSeparator()
        menu.addAction("管理收藏夹", self._manage_folders)
        menu.addAction("同步收藏夹", self._refresh_folders).setEnabled(self._worker is None)
        menu.addAction("导出此夹快照" if mid else "导出全部快照",
                       lambda: self._export_snapshot(mid or None)).setEnabled(self._worker is None)
        menu.exec(pos)
        menu.deleteLater()

    def _select_scan(self):
        if not self._folders:
            if self._logged_in:
                self._refresh_folders()
            else:
                self._open_login()
            return
        dialog = SheetDialog(self)
        dialog.setWindowTitle("选择收藏夹")
        dialog.resize(610, 570)
        layout = dialog.body
        layout.setContentsMargins(26, 24, 26, 24)
        layout.setSpacing(12)
        layout.addWidget(_label("选择要扫描的收藏夹", title=True))
        layout.addWidget(_label("只检查这一次线上状态，不下载视频，也不改变管理方式。", muted=True))
        select_all = BiliCheckBox("全选")
        layout.addWidget(select_all)
        choices = self._task_table(["", "收藏夹", "视频数"], [42, 0, 96], 1)
        choices.horizontalHeader().hide()
        choices.setRowCount(len(self._folders))
        choices.verticalHeader().setDefaultSectionSize(70)
        checks = {}
        for i, (mid, row) in enumerate(self._folders.items()):
            check = BiliCheckBox()
            check.setAccessibleName("扫描 " + row["title"])
            check.setChecked(mid == self._videos_media if self._videos_media else bool(row["selected"]))
            checks[mid] = check
            _set_action(choices, i, 0, check)
            _set_video(choices, i, 1, dict(row, bvid="fav-" + mid, subtitle=flows.MODE_LABELS[flows.folder_mode(row)]))
            count = row["media_count"]
            _set_text(choices, i, 2, f"{count} 条" if count is not None else "—")
        choices.cellClicked.connect(lambda i, _: list(checks.values())[i].toggle())
        layout.addWidget(choices)
        actions = QHBoxLayout()
        actions.addWidget(_button("暂不扫描", dialog.reject))
        actions.addStretch()
        scan = _button("", dialog.accept, "primary")
        actions.addWidget(scan)
        layout.addLayout(actions)

        def selected():
            return [mid for mid, check in checks.items() if check.isChecked()]

        def update():
            n = len(selected())
            scan.setEnabled(n > 0)
            scan.setText(f"扫描选中的 {n} 个收藏夹")
            select_all.setChecked(n == len(checks))

        def toggle(checked):
            for check in checks.values():
                with QSignalBlocker(check):
                    check.setChecked(checked)
            update()

        select_all.clicked.connect(toggle)
        for check in checks.values():
            check.toggled.connect(update)
        update()
        if dialog.exec() and selected():
            self._start_scan(selected())
        dialog.deleteLater()

    def _scan_report(self, result):
        dialog = SheetDialog(self)
        dialog.setWindowTitle("扫描结果")
        dialog.resize(550, 370)
        layout = dialog.body
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)
        failed = result.get("errors", [])
        n = result["favlists"]
        total = n + len(result.get("skipped", []))
        layout.addWidget(_label(f"{total} 个收藏夹中，{n - len(failed)} 个扫描成功", title=True))
        for key, label, icon in (("invalidated", "新发现失效", "changes"), ("departed", "移出收藏夹", "folder"),
                                 ("archived", "自动归档", "archive")):
            line = QHBoxLayout()
            mark = _label()
            mark.setPixmap(theme.nav_icon(icon, 20).pixmap(20, 20))
            line.addWidget(mark)
            line.addWidget(_label(label), 1)
            line.addWidget(_label(f"{result.get(key, 0)} 条"))
            layout.addLayout(line)
        errors = QListWidget()
        errors.setStyleSheet(f"QListWidget {{background:{theme.ORANGE_SOFT}; border:none; border-radius:8px}}"
                             "QListWidget::item {padding:8px}")
        errors.setWordWrap(True)
        for error in result.get("errors", []):
            mid, _, reason = error.partition("：")
            folder = self._folders.get(mid, {})
            last = fmt_ts(folder["last_ok_at"]) if folder.get("last_ok_at") else "暂无"
            errors.addItem(f"{folder.get('title', mid)} · 扫描失败    {reason}\n最近成功扫描  {last}")
        for mid in result.get("skipped", []):
            errors.addItem(f"{self._folders.get(mid, {}).get('title', mid)}    本轮提前结束，未扫描")
        layout.addWidget(errors)
        layout.addWidget(_label("移出与自动归档可能包含同一条视频。", muted=True))
        actions = QHBoxLayout()
        actions.addWidget(_button("查看变化", lambda: dialog.done(2), "ghost"))
        actions.addStretch()
        actions.addWidget(_button("关闭", dialog.reject))
        ids = result.get("failed_ids", [])
        if ids:
            actions.addWidget(_button(f"重试失败的 {len(ids)} 个", dialog.accept, "primary"))
        layout.addLayout(actions)
        choice = dialog.exec()
        if choice == 1 and ids:
            self._start_scan(ids)
        elif choice == 2:
            self._on_nav(Page.CHANGES)
        dialog.deleteLater()

    def _build_changes_page(self):
        page, layout = self._flat_page()
        top = QHBoxLayout()
        self.changes_folder = QComboBox()
        self.changes_folder.setMaximumWidth(190)
        self.changes_type = QComboBox()
        for label, state in (("全部变化", ""), ("已失效", "unavailable"), ("已移出", "removed"), ("已恢复", "present")):
            self.changes_type.addItem(label, state)
        self.changes_unseen = BiliCheckBox("只看未读")
        self.changes_count = _label(muted=True)
        self._change_limit = 100
        for widget in (self.changes_folder, self.changes_type, self.changes_unseen):
            top.addWidget(widget)
        self.changes_folder.currentIndexChanged.connect(self._filter_changes)
        self.changes_type.currentIndexChanged.connect(self._filter_changes)
        self.changes_unseen.toggled.connect(self._filter_changes)
        top.addStretch()
        top.addWidget(self.changes_count)
        self.ack_btn = _button("本页标为已读", self._ack_visible)
        top.addWidget(self.ack_btn)
        top.addWidget(_button("刷新", self._refresh_changes))
        layout.addLayout(top)
        self.changes_table = self._task_table(["", "视频", "变化", "本地备份", "时间"],
                                              [38, 0, 134, 124, 160], 1)
        self.changes_table.cellClicked.connect(self._read_change)

        self.changes_stack = QStackedWidget()
        self.changes_stack.addWidget(self.changes_table)
        self.changes_stack.addWidget(EmptyState("没有符合条件的变化", "首次扫描建立记录，后续变化会出现在这里。"))
        layout.addWidget(self.changes_stack, 1)
        self.change_more = _button("加载更早的变化", self._load_more_changes, "ghost")
        layout.addWidget(self.change_more)
        return page

    def _refresh_changes(self):
        self._reload_sidebar()
        self._reload_changes()

    def _load_more_changes(self):
        self._change_limit += 100
        self._reload_changes()

    def _filter_changes(self):
        self._change_limit = 100
        self._reload_changes()
        self.changes_table.scrollToTop()

    def _reload_changes(self, conn=None):
        folder = self.changes_folder
        mid = folder.currentData()
        with QSignalBlocker(folder):
            folder.clear()
            folder.addItem("全部收藏夹", "")
            for key, data in self._folders.items():
                folder.addItem(data["title"], key)
            folder.setCurrentIndex(max(0, folder.findData(mid)))
        state = self.changes_type.currentData()

        def load(c):
            rows = store.recent_events(c, limit=self._change_limit + 1, unseen_only=self.changes_unseen.isChecked(),
                                       states=(state,) if state else None, media_id=folder.currentData())
            return flows.annotate_backups(c, [dict(r) for r in rows], folder.currentData() or None)

        try:
            rows = self._with_db(load, conn)
        except Exception as exc:  # noqa: BLE001
            self._status(f"读取变化失败 · {flows.exc_text(exc)}")
            return
        self.change_more.setVisible(len(rows) > self._change_limit)
        self._events = rows[:self._change_limit]
        unread = sum(not e["seen"] for e in self._events)
        self.changes_count.setText(f"本页未读 {unread}")
        self.ack_btn.setEnabled(bool(unread))
        table = self.changes_table
        scroll = table.verticalScrollBar().value()
        table.setRowCount(len(self._events))
        today = date.today()
        days = {today.isoformat(): "今天", (today - timedelta(days=1)).isoformat(): "昨天"}
        previous_day = ""
        for i, event in enumerate(self._events):
            state = event["to_state"]
            name = {"unavailable": "视频失效", "removed": "移出收藏夹", "present": "恢复正常"}.get(state, "有变化")
            _set_text(table, i, 0, "" if event["seen"] else "●", theme.ACCENT)
            subtitle = ("已归档   ·   " if event["archived_at"] else "") + (event["favlist_title"] or "—")
            _set_video(table, i, 1, dict(event, subtitle=subtitle))
            _set_text(table, i, 2, name, theme.RED if state == "unavailable" else theme.TEXT_2)
            status = event["backup_status"]
            critical = state == "unavailable" and status == "none" and not event["archived_at"]
            color = theme.GREEN if status == "backed_up" else (
                theme.ORANGE if status in ("verify", "incomplete", "offline") else theme.TEXT_3)
            _set_text(table, i, 3, BACKUP_LABELS.get(status, "—"), theme.RED if critical else color)
            stamp = fmt_ts(event["at"])
            day, _, clock = stamp.partition(" ")
            prefix = days.get(day, day) if day != previous_day else ""
            _set_text(table, i, 4, f"{prefix}   {clock}    ›", theme.TEXT_3)
            table.item(i, 4).setToolTip(stamp)
            table.item(i, 4).setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
            previous_day = day
            if critical:
                for column in range(table.columnCount()):
                    table.item(i, column).setBackground(QColor(theme.RED_SOFT))
        table.verticalScrollBar().setValue(scroll)
        self.changes_stack.setCurrentIndex(0 if self._events else 1)

    def _read_change(self, row, column):
        if row >= len(self._events):
            return
        event = self._events[row]
        self._open_video_by_id(event["media_id"], event["bvid"])
        if self._detail and not event["seen"]:
            self._ack_changes([event["id"]])

    def _ack_visible(self):
        self._ack_changes([e["id"] for e in self._events if not e["seen"]])

    def _ack_changes(self, ids):
        try:
            self._with_db(lambda c: store.ack_events(c, ids))
        except Exception as exc:  # noqa: BLE001
            self._status(f"未能标为已读 · {flows.exc_text(exc)}")
            return
        self._reload_sidebar()
        self._reload_changes()
