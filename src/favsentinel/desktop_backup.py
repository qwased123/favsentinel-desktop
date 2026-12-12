"""备份任务：一个收藏夹范围，三种视图。"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QHBoxLayout, QLabel, QLineEdit, QListWidget, QMenu, QMessageBox, QProgressBar, QPushButton,
    QSizePolicy, QStackedWidget, QStyledItemDelegate, QTableWidgetItem,
    QTabWidget, QVBoxLayout, QWidget,
)

from . import config, desktop_flows as flows, store, theme
from .desktop_common import APP_TITLE, Page
from .desktop_tables import _button, _label, _set_action, _set_text, _set_video
from .desktop_widgets import clear_layout, fmt_bytes, fmt_ts


def _key(item):
    return item["media_id"], item["bvid"]


class _PlanCell(QStyledItemDelegate):
    def editorEvent(self, event, model, option, index):
        # 鼠标由整行共用的 cellClicked 处理；空格键仍可勾选。
        if event.type() == QEvent.Type.KeyPress:
            return super().editorEvent(event, model, option, index)
        return False

    def paint(self, painter, option, index):
        painter.save()
        rect = option.rect
        bg = index.data(Qt.ItemDataRole.BackgroundRole)
        if bg:
            painter.fillRect(rect, bg)
        painter.setPen(QColor(theme.LINE_SOFT))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        if index.column() == 0:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            checked = index.data(Qt.ItemDataRole.CheckStateRole) == Qt.CheckState.Checked.value
            center = rect.center()
            painter.translate(center)
            painter.setPen(QColor(theme.ACCENT if checked else theme.TEXT_3))
            painter.setBrush(QColor(theme.ACCENT if checked else theme.BG))
            painter.drawRoundedRect(-9, -9, 18, 18, 4, 4)
            if checked:
                painter.setPen(QPen(QColor("white"), 2))
                painter.drawLine(-5, 0, -1, 4)
                painter.drawLine(-1, 4, 5, -4)
        else:
            painter.setPen(index.data(Qt.ItemDataRole.ForegroundRole).color())
            painter.drawText(rect.adjusted(10, 0, 0, 0), Qt.AlignmentFlag.AlignVCenter, index.data())
        painter.restore()


class _SourcePreview(QDialog):
    def __init__(self, result, parent):
        super().__init__(parent)
        self.setWindowTitle("关联已有备份目录")
        self.setMinimumWidth(500)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 22, 24, 22)
        layout.setSpacing(14)
        layout.addWidget(_label("关联已有备份目录", title=True))
        folder = result["folder"] or result["media_id"]
        for label, value in (("关联到", folder), ("目录", result["path"])):
            line = _label(f"{label}　　{value}")
            line.setWordWrap(True)
            layout.addWidget(line)
        matched = [f"{title}　{bv}" for bv, title in result["matched"].items()]
        for values, label, color in (
            (matched, f"✓　匹配到 {len(matched)} 个视频", theme.GREEN),
            (result["unmatched"], f"！　{len(result['unmatched'])} 个文件未匹配", theme.ORANGE),
        ):
            line = QHBoxLayout()
            count = _label(label)
            count.setStyleSheet(f"color:{color}")
            line.addWidget(count, 1)
            view = _button("查看", lambda items=values, name=label: self._details(items, name), "ghost")
            view.setEnabled(bool(values))
            line.addWidget(view)
            layout.addLayout(line)
        layout.addWidget(_label("只读检查，不移动或修改原文件。关联后会核对分 P 和音视频轨。", muted=True))
        actions = QHBoxLayout()
        actions.addStretch()
        actions.addWidget(_button("取消", self.reject))
        short = self.fontMetrics().elidedText(folder, Qt.TextElideMode.ElideRight, 180)
        actions.addWidget(_button(f"关联到{short}", self.accept, "primary"))
        layout.addLayout(actions)

    def _details(self, values, label):
        dialog = QDialog(self)
        dialog.setWindowTitle(label)
        layout = QVBoxLayout(dialog)
        rows = QListWidget()
        rows.addItems(values)
        layout.addWidget(rows)
        layout.addWidget(_button("返回", dialog.accept), 0, Qt.AlignmentFlag.AlignRight)
        dialog.resize(560, 400)
        dialog.exec()


class BackupMixin:
    def _build_backup_page(self):
        scroll, layout = self._new_page()
        layout.setContentsMargins(24, 0, 24, 14)
        self._backup_running = False
        self._backup_modes = {}
        self._queue_rows = {}
        self._last_inventory = ""
        self._checked = set()
        self.backup_target = QComboBox()
        self.backup_target.setMinimumWidth(170)
        self.backup_target.setMaximumWidth(290)
        self.backup_target.setAccessibleName("备份任务的收藏夹范围")
        self.backup_target.currentIndexChanged.connect(self._on_backup_target_changed)
        self.backup_heading.addWidget(self.backup_target)
        self.backup_mode = _label(muted=True)
        self.backup_heading.addWidget(self.backup_mode)
        self.backup_change = _button(
            "更改", lambda: self._choose_mode(self.backup_target.currentData(), self.backup_change), "ghost"
        )
        self.backup_heading.addWidget(self.backup_change)
        self._backup_tabs = QTabWidget()
        for title, build in (("下载计划", self._build_plan), ("备份来源", self._build_sources),
                             ("下载记录", self._build_history)):
            pane = QWidget()
            body = QVBoxLayout(pane)
            body.setContentsMargins(0, 12, 0, 0)
            body.setSpacing(12)
            build(body)
            self._backup_tabs.addTab(pane, title)
        layout.addWidget(self._backup_tabs)
        return scroll

    def _build_plan(self, body):
        line = QHBoxLayout()
        self.plan_path = _label()
        self.plan_path.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        folder = QLabel()
        folder.setPixmap(theme.nav_icon("folder", 20).pixmap(20))
        line.addWidget(folder)
        line.addWidget(_label("备份到"))
        line.addWidget(self.plan_path, 1)
        self.plan_refresh = _button("重新检查", lambda: self._ensure_plan(force=True))
        line.addWidget(self.plan_refresh)
        body.addLayout(line)

        self.plan_stack = QStackedWidget()
        body.addWidget(self.plan_stack, 1)
        self.plan_empty = QWidget()
        empty = QVBoxLayout(self.plan_empty)
        empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.setSpacing(14)
        icon = QLabel()
        icon.setPixmap(theme.nav_icon("folder", 54).pixmap(54))
        empty.addWidget(icon, 0, Qt.AlignmentFlag.AlignCenter)
        self.plan_empty_title = _label("正在检查本地备份…", title=True)
        empty.addWidget(self.plan_empty_title, 0, Qt.AlignmentFlag.AlignCenter)
        self.plan_hint = _label(muted=True)
        self.plan_hint.setWordWrap(True)
        self.plan_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        empty.addWidget(self.plan_hint)
        actions = QHBoxLayout()
        actions.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.plan_fix = _button("更改目录", self._repair_plan)
        self.plan_retry = _button("重新检查", lambda: self._ensure_plan(force=True), "primary")
        actions.addWidget(self.plan_fix)
        actions.addWidget(self.plan_retry)
        empty.addLayout(actions)
        self.plan_stack.addWidget(self.plan_empty)

        self.plan_list = QWidget()
        plan = QVBoxLayout(self.plan_list)
        plan.setContentsMargins(0, 0, 0, 0)
        self.plan_table = self._task_table(["", "可下载", "本地备份", "本次操作"], [44, 0, 150, 130], 1)
        self.plan_table.setItemDelegate(_PlanCell(self.plan_table))
        self.plan_table.itemChanged.connect(self._check_changed)
        self.plan_table.cellClicked.connect(self._click_plan_row)
        plan.addWidget(self.plan_table)
        selection = QHBoxLayout()
        self.plan_summary = _label("已选 0 条")
        selection.addWidget(self.plan_summary)
        self.select_plan = _button("选择全部", self._toggle_plan_selection, "ghost")
        selection.addWidget(self.select_plan)
        selection.addStretch()
        self.backup_start_btn = _button("备份选中的 0 条", self._start_backup_from_ui, "primary")
        self.backup_start_btn.setEnabled(False)
        selection.addWidget(self.backup_start_btn)
        plan.addLayout(selection)
        self.plan_stack.addWidget(self.plan_list)

        self.progress_page = QWidget()
        progress = QVBoxLayout(self.progress_page)
        progress.setContentsMargins(0, 0, 0, 0)
        headline = QHBoxLayout()
        self.backup_phase = _label(title=True)
        headline.addWidget(self.backup_phase, 1)
        self.backup_stop_btn = _button("停止下载", self._request_stop, "danger")
        self.backup_stop_btn.setEnabled(False)
        headline.addWidget(self.backup_stop_btn)
        progress.addLayout(headline)
        self.backup_progress = QProgressBar()
        self.backup_progress.setTextVisible(False)
        self.backup_progress.setFixedHeight(5)
        progress.addWidget(self.backup_progress)
        self.backup_current = _label(muted=True)
        self.backup_current.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        progress.addWidget(self.backup_current)
        self.queue_table = self._task_table(["视频", "状态", "进度"], [0, 126, 166])
        self.queue_table.horizontalHeader().hide()
        self.queue_table.verticalHeader().setDefaultSectionSize(98)
        progress.addWidget(self.queue_table)
        progress.addWidget(_label("停止后会保留已完成的文件。", muted=True))
        self.plan_stack.addWidget(self.progress_page)
        self._empty_plan("正在检查本地备份…")

    def _build_sources(self, body):
        body.addWidget(_label("下载位置", title=True))
        body.addWidget(_label("新文件保存在这里。", muted=True))
        line = QHBoxLayout()
        self.source_own_label = _label()
        self.source_own_label.setWordWrap(True)
        self.source_own_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        line.addWidget(self.source_own_label, 1)
        self.source_creation = _label("首次下载时创建", muted=True)
        line.addWidget(self.source_creation)
        self.source_open = _button("打开目录", lambda: self._open_path(self.source_own_label.text()), "ghost")
        self.source_open.setIcon(theme.nav_icon("folder"))
        line.addWidget(self.source_open)
        body.addLayout(line)
        body.addSpacing(14)
        line = QHBoxLayout()
        line.addWidget(_label("已有备份目录", title=True), 1)
        self.source_claim_btn = _button(
            "＋ 关联目录", lambda: self._browse_source_dir(self.backup_target.currentData()), "primary"
        )
        line.addWidget(self.source_claim_btn)
        body.addLayout(line)
        body.addWidget(_label("只读取已有文件，不会移动或修改它们。", muted=True))
        self.source_box = QVBoxLayout()
        body.addLayout(self.source_box)
        body.addStretch()

    def _build_history(self, body):
        line = QHBoxLayout()
        self.log_all = _button("全部", lambda: self._filter_history(False), "ghost")
        self.log_failed = _button("失败", lambda: self._filter_history(True), "ghost")
        self._failed_only = False
        line.addWidget(self.log_all)
        line.addWidget(self.log_failed)
        line.addStretch()
        self.log_search = QLineEdit()
        self.log_search.setPlaceholderText("搜索标题或 BV 号")
        self.log_search.setClearButtonEnabled(True)
        self.log_search.setMaximumWidth(300)
        self.log_search.addAction(theme.nav_icon("search"), QLineEdit.ActionPosition.LeadingPosition)
        self.log_search.textChanged.connect(lambda: self._reload_download_log())
        line.addWidget(self.log_search)
        line.addWidget(_button("刷新", self._reload_download_log))
        body.addLayout(line)
        self.log_table = self._task_table(["视频", "结果", "完成时间", "操作"], [0, 102, 164, 144])
        body.addWidget(self.log_table)
        self.log_hint = _label(muted=True)
        body.addWidget(self.log_hint)

    # 三个页签共用一个范围。切换时先使旧计划失效，再等工作线程返回。
    def _show_backup_for(self, mid, tab=0):
        if not self._backup_running:
            self._reload_backup_targets()
            index = self.backup_target.findData(str(mid) if mid is not None else None)
            if index < 0:
                self._status("找不到这个收藏夹，请刷新收藏夹列表。")
                return
            self.backup_target.setCurrentIndex(index)
        self._backup_tabs.setCurrentIndex(tab)
        self._on_nav(Page.BACKUP)

    def _reload_backup_targets(self, conn=None):
        try:
            rows = self._with_db(lambda c: store.list_favlists(c), conn)
        except Exception as exc:  # noqa: BLE001
            self._plan_failed(flows.exc_text(exc))
            return
        combo = self.backup_target
        current = combo.currentData()
        initialized = bool(combo.count())
        self._backup_modes = {r["media_id"]: flows.MODE_LABELS[flows.folder_mode(r)] for r in rows}
        combo.blockSignals(True)
        combo.clear()
        counts = Counter(row["title"] for row in rows)
        for row in rows:
            title = row["title"] or row["media_id"]
            if counts[title] > 1:
                title = f"{title}（{row['media_id']}）"
            combo.addItem(theme.nav_icon("folder"), title, row["media_id"])
        combo.addItem("所有已开启备份的收藏夹", None)
        index = combo.findData(current) if initialized else 0
        combo.setCurrentIndex(max(0, index))
        combo.blockSignals(False)
        self._sync_backup_mode()
        if current != combo.currentData():
            self._invalidate_plan()

    def _sync_backup_mode(self):
        mid = self.backup_target.currentData()
        self.backup_mode.setText(self._backup_modes.get(mid, ""))
        self.backup_change.setVisible(bool(mid) and not self._backup_running)
        self.backup_target.setEnabled(not self._backup_running and bool(self._backup_modes))
        self.source_claim_btn.setEnabled(bool(mid) and not self._backup_running)

    def _on_backup_target_changed(self):
        self._invalidate_plan()
        self._sync_backup_mode()
        self._refresh_sources()
        self._reload_download_log()
        if self.stack.currentIndex() == Page.BACKUP:
            self._ensure_plan()

    def _empty_plan(self, title, hint="", *, fix="", retry=False):
        self.plan_stack.setCurrentWidget(self.plan_empty)
        self.plan_empty_title.setText(title)
        self.plan_hint.setText(hint)
        self.plan_fix.setText(fix)
        self.plan_fix.setVisible(bool(fix))
        self.plan_retry.setVisible(retry)
        self.plan_refresh.setVisible(not retry and not self._backup_running)
        self.backup_start_btn.setEnabled(False)

    def _repair_plan(self):
        if self.plan_fix.text() == "检查备份来源":
            self._backup_tabs.setCurrentIndex(1)
        elif self.plan_fix.text() == "选择备份目录":
            self._ensure_backup_root(lambda: self._ensure_plan(force=True))
        else:
            self._show_settings(0)

    def _invalidate_plan(self):
        self._plan_data = None
        self._plan_loaded = False
        self.plan_table.setRowCount(0)
        self._checked.clear()
        self._sync_selection()
        if not self._backup_running:
            self.plan_path.clear()
            self._empty_plan("正在检查本地备份…")

    def _refresh_visible_plan(self):
        if not self._shutdown_done and self.stack.currentIndex() == Page.BACKUP:
            self._ensure_plan(force=True)

    def _ensure_plan(self, force=False):
        if getattr(self, "_external_round", "") or self._backup_running:
            return
        if not force and self._plan_loaded and self._plan_data is not None:
            return
        self._invalidate_plan()
        if self._worker is not None:
            self._pending_plan = True
            return
        media_id = self.backup_target.currentData()

        def failed(message):
            if media_id == self.backup_target.currentData():
                self._plan_failed(message)

        self._start_task(
            "plan", lambda worker, stop: flows.plan(media_id), "正在检查本地备份…",
            with_lock=True, block_ui=False, on_ok=self._on_plan_ok, on_error=failed,
        )

    def _plan_failed(self, message):
        self._invalidate_plan()
        self.plan_path.setText(self.source_own_label.text() or str(config.backup_root(self.cfg) or ""))
        self._empty_plan("无法读取备份目录", message, fix="更改目录", retry=True)
        self._status(f"检查备份失败：{message}")

    def _on_plan_ok(self, data):
        if str(data.get("media_id") or "") != str(self.backup_target.currentData() or ""):
            self._pending_plan = True
            return
        self._plan_data = data
        self._plan_loaded = True
        self._refresh_sources()
        self._render_plan(data)
        if self.stack.currentIndex() == Page.VIDEOS:
            self._reload_videos()

    def _render_plan(self, data):
        folders = data.get("favlists") or []
        root = data.get("backup_root") or ""
        path = next((src["path"] for f in folders for src in f.get("sources", [])
                     if src["source"] == "own"), root) if len(folders) == 1 else root
        self.plan_path.setText(path or "未设置")
        self.plan_path.setToolTip(path)
        errors = [w for f in folders for w in f.get("warnings", []) if w.get("kind") == "source_unreadable"]
        if errors:
            own = any(w.get("source") == "own" for w in errors)
            text = errors[0]["message"] + "\n请检查磁盘连接和访问权限，恢复前暂不下载。"
            if self._last_inventory:
                text += f"\n上次检查成功　{self._last_inventory}"
            self._empty_plan("无法读取备份目录", text, fix="更改目录" if own else "检查备份来源", retry=True)
            self._status("备份来源不可用，已暂停下载")
            return
        self._status("本地备份检查完成")
        if not folders:
            self._empty_plan("暂无备份任务", "请选择一个收藏夹，或先刷新收藏夹列表。")
            return
        if not root:
            self._empty_plan("尚未设置下载位置", "请选择保存新文件的目录。", fix="选择备份目录")
            return
        rows = []
        for fav in folders:
            for video in fav["to_download"]:
                item = dict(video, media_id=fav["media_id"], folder=fav["title"])
                if len(folders) > 1:
                    item["subtitle"] = f"{fav['title']}　·　{item.get('up_name') or item['bvid']}"
                rows.append(item)
        if not rows:
            verify = sum(f["counts"].get("verify", 0) for f in folders)
            hint = f"{verify} 条只有下载记录，请先核对本地文件。" if verify else "没有需要下载的正常视频。"
            self._empty_plan("暂无可下载的视频", hint)
            return

        table = self.plan_table
        table.blockSignals(True)
        table.setRowCount(len(rows))
        table.horizontalHeaderItem(1).setText(f"可下载 {len(rows)}")
        for row, item in enumerate(rows):
            check = QTableWidgetItem()
            check.setCheckState(Qt.CheckState.Unchecked)
            check.setData(Qt.ItemDataRole.AccessibleTextRole, item.get("title") or item["bvid"])
            table.setItem(row, 0, check)
            _set_video(table, row, 1, item)
            partial = item.get("partial")
            status = "不完整" if partial else "待核对" if item.get("recover") else "未备份"
            _set_text(table, row, 2, status, theme.ORANGE if partial or item.get("recover") else theme.TEXT_2)
            _set_text(table, row, 3, "补全" if partial else "下载", theme.ACCENT)
        table.blockSignals(False)
        self._checked.clear()
        self._sync_selection()
        self.plan_stack.setCurrentWidget(self.plan_list)

    def _click_plan_row(self, row, column):
        box = self.plan_table.item(row, 0)
        box.setCheckState(Qt.CheckState.Unchecked if box.checkState() == Qt.CheckState.Checked
                          else Qt.CheckState.Checked)

    def _check_changed(self, cell):
        if cell.column() != 0:
            return
        self.plan_table.blockSignals(True)
        self._mark_plan_row(cell.row(), cell.checkState() == Qt.CheckState.Checked)
        self.plan_table.blockSignals(False)
        self._sync_selection()

    def _mark_plan_row(self, row, checked):
        table = self.plan_table
        key = _key(table.item(row, 1).data(Qt.ItemDataRole.UserRole))
        if checked:
            self._checked.add(key)
        else:
            self._checked.discard(key)
        table.item(row, 0).setCheckState(Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked)
        for col in range(table.columnCount()):
            table.item(row, col).setBackground(QColor(theme.ACCENT_SOFT if checked else theme.BG))

    def _toggle_plan_selection(self):
        check = not self._checked
        self.plan_table.blockSignals(True)
        for row in range(self.plan_table.rowCount()):
            self._mark_plan_row(row, check)
        self.plan_table.blockSignals(False)
        self._sync_selection()

    def _sync_selection(self):
        count = len(self._checked)
        self.plan_summary.setText(f"已选 {count} 条")
        self.select_plan.setText("取消选择" if count else f"选择全部 {self.plan_table.rowCount()} 条")
        self.backup_start_btn.setText(f"备份选中的 {count} 条")
        self.backup_start_btn.setEnabled(bool(count and self._plan_loaded and not self._backup_running))

    def _start_backup_from_ui(self):
        if not self._plan_loaded or not self._checked:
            return
        if str(config.backup_root(config.load_config()) or "") != self._plan_data["backup_root"]:
            self._ensure_plan(force=True)
            self._status("保存位置已变化，请重新选择要下载的视频。")
            return
        mid = self.backup_target.currentData()
        self._start_backup([mid] if mid else None, selected=set(self._checked))

    # 手动与定时任务共用这份进度，以执行前重新检查后的实际队列为准。
    def _begin_backup_progress(self, mid=None):
        self._backup_running = True
        self._invalidate_plan()
        self._reload_backup_targets()
        combo = self.backup_target
        combo.blockSignals(True)
        combo.setCurrentIndex(combo.findData(mid))
        combo.blockSignals(False)
        self._sync_backup_mode()
        self.plan_stack.setCurrentWidget(self.progress_page)
        self._backup_tabs.setCurrentIndex(0)
        self.plan_path.setText(str(config.backup_root(self.cfg) or ""))
        self.plan_refresh.hide()
        self.backup_progress.setRange(0, 100)
        self.backup_progress.setValue(0)
        self.backup_phase.setText("正在核对下载范围…")
        self.backup_current.clear()
        self._queue_rows.clear()
        self.queue_table.setRowCount(0)

    def _on_backup_event(self, payload):
        if not isinstance(payload, dict):
            return
        message = payload.get("message")
        if message:
            self._status(message)
        if "queue" in payload:
            rows = payload["queue"]
            if not self._backup_running:
                self._begin_backup_progress()
            self.queue_table.setRowCount(len(rows))
            for row, item in enumerate(rows):
                self._queue_rows[_key(item)] = row
                _set_video(self.queue_table, row, 0, dict(item, subtitle=item["folder"]))
                _set_text(self.queue_table, row, 1, "等待下载")
            self.plan_path.setText(payload["root"])

        done, total = payload.get("done"), payload.get("total")
        percent = payload.get("percent")
        if isinstance(done, int) and isinstance(total, int) and total:
            fraction = max(0, min(100, percent)) if isinstance(percent, (int, float)) else 0
            overall = min(100, (done * 100 + fraction) / total)
            self._show_progress(overall)
            self.backup_progress.setValue(int(overall))
        if not payload.get("bvid"):
            return
        current = payload["bvid"]
        if percent is not None:
            current += f"　{percent:.0f}%"
        self.backup_current.setText(current)
        row = self._queue_rows.get((payload.get("media_id"), payload["bvid"]))
        if row is None:
            return
        table = self.queue_table
        item = table.item(row, 0).data(Qt.ItemDataRole.UserRole)
        if payload.get("phase") == "item":
            ok = payload["ok"]
            _set_text(table, row, 1, "✓ 已完成" if ok else "！ 失败", theme.GREEN if ok else theme.RED)
            if ok:
                button = _button("打开所在目录", lambda: self._open_path(payload["path"]), "ghost")
                _set_action(table, row, 2, button)
            else:
                table.removeCellWidget(row, 2)
                _set_text(table, row, 2, payload["error"], theme.RED)
                table.item(row, 2).setToolTip(payload["error"])
            return

        self.backup_phase.setText(f"正在备份第 {row + 1} 条，共 {total} 条")
        self.backup_current.setText(f"{item['folder']}　·　{item.get('title') or current}")
        self.backup_current.setToolTip(self.backup_current.text())
        action = "正在补全" if item.get("partial") else "正在下载"
        speed = payload.get("speed")
        _set_text(table, row, 1, f"{action}\n{speed}" if speed else action, theme.ACCENT)
        if payload.get("path"):
            self.plan_path.setText(payload["path"])
            self.plan_path.setToolTip(payload["path"])
            table.scrollToItem(table.item(row, 0))
        host = table.cellWidget(row, 2)
        if host is None:
            host = QWidget()
            line = QVBoxLayout(host)
            line.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label = _label()
            label.setAlignment(Qt.AlignmentFlag.AlignCenter)
            label.setStyleSheet(f"color:{theme.ACCENT}; font-weight:700; font-size:18px")
            line.addWidget(label)
            bar = QProgressBar()
            bar.setTextVisible(False)
            bar.setFixedSize(124, 6)
            line.addWidget(bar)
            table.setCellWidget(row, 2, host)
        host.findChild(QLabel).setText(f"{percent:.0f}%" if percent is not None else "准备中")
        host.findChild(QProgressBar).setValue(int(percent or 0))

    def _end_backup_progress(self, summary):
        self._backup_running = False
        self._sync_backup_mode()
        self._plan_loaded = False
        self._pending_plan = True
        done, failed = summary.get("done", 0), summary.get("failed", 0)
        total = summary.get("total") or 0
        if summary.get("stopped"):
            value = (done + failed) * 100 // total if total else 0
            reason = summary.get("stop_reason") or "已停止"
            text = f"{reason}，完成 {done} 条，失败 {failed} 条"
        else:
            value = 100
            text = summary.get("message") or f"完成 {done} 条，失败 {failed} 条"
        self.backup_progress.setValue(min(value, 100))
        self.backup_current.clear()
        self.backup_phase.setText(text)
        self._status(text)

    def _on_backup_failed(self, message):
        self._end_backup_progress({"message": f"备份失败：{message}"})
        self.backup_progress.setValue(0)
        QMessageBox.warning(self, "备份失败", message)

    def _start_backup(self, media_ids, *, selected=None, force=False, stay=False):
        if self._worker is not None or self._external_round:
            self._status("正在执行其他任务，请稍后重试。")
            return
        if selected is not None:
            selected = frozenset(selected)
            if not selected:
                return
        self.cfg = config.load_config()
        root = str(config.backup_root(self.cfg) or "")
        if not root:
            self._ensure_backup_root(lambda: self._start_backup(media_ids, selected=selected, force=force, stay=stay))
            return
        mid = str(media_ids[0]) if media_ids and len(media_ids) == 1 else None
        self._begin_backup_progress(mid)

        def job(worker, stop):
            return flows.run_backup(
                media_ids, selected=selected, force=force, expected_root=root,
                on_event=worker.evented.emit, should_stop=stop.is_set,
            )

        def done(summary):
            self._end_backup_progress(summary)
            self._reload_all()
            if stay and self.stack.currentIndex() != Page.VIDEOS:
                self._refresh_video_detail()
            failures = summary.get("failures") or []
            if failures:
                lines = [f"{f.get('title') or f['bvid']}：{f['error']}" for f in failures[:6]]
                QMessageBox.warning(self, "部分视频未能备份", "\n".join(lines))
            elif not summary.get("total") and summary.get("message"):
                QMessageBox.information(self, APP_TITLE, summary["message"])

        self._start_task(
            "backup", job, "正在准备备份…", stoppable=True, with_lock=True,
            on_ok=done, on_error=self._on_backup_failed, on_event=self._on_backup_event,
        )
        if not stay:
            self._on_nav(Page.BACKUP)

    # 下载记录只给失败且仍可下载的条目提供重试，真正执行前还会重新检查。
    def _filter_history(self, failed):
        self._failed_only = failed
        self._reload_download_log()

    def _reload_download_log(self, conn=None):
        mid = self.backup_target.currentData()
        table = self.log_table
        table.setRowCount(0)
        try:
            rows = self._with_db(
                lambda c: flows.download_history(c, mid, self.log_search.text(), self._failed_only), conn,
            )
        except Exception as exc:  # noqa: BLE001
            self.log_hint.setText(f"读取下载记录失败：{flows.exc_text(exc)}")
            return
        for button, active in ((self.log_all, not self._failed_only), (self.log_failed, self._failed_only)):
            button.setStyleSheet(f"color:{theme.ACCENT}; font-weight:700;" if active else f"color:{theme.TEXT_2}")
        self.log_hint.setText("显示最近 100 条匹配的下载记录。" if len(rows) == 100 else "" if rows else "暂无下载记录")
        table.setRowCount(len(rows))
        for row, item in enumerate(rows):
            ok = item["ok"]
            info = fmt_bytes(item["size_bytes"]) if ok and item["size_bytes"] else item["message"]
            if not mid:
                info = f"{item['folder']}　·　{info or item['bvid']}"
            _set_video(table, row, 0, dict(item, subtitle=info, color=theme.TEXT_2 if ok else theme.RED))
            _set_text(table, row, 1, "✓ 已完成" if ok else "！ 失败", theme.GREEN if ok else theme.RED)
            _set_text(table, row, 2, fmt_ts(item["at"]))
            if ok and item["path"]:
                action = _button("打开目录", lambda p=item["path"]: self._open_path(p), "ghost")
                action.setIcon(theme.nav_icon("folder"))
            elif not ok and item["state"] == "present" and not item["archived_at"]:
                action = _button("重试此条", lambda key=_key(item): self._start_backup([key[0]], selected={key}))
                action.setEnabled(not self._backup_running)
            else:
                continue
            _set_action(table, row, 3, action)

    # 来源页只读取缓存。目录是否可用由后台盘点判断，以免主线程阻塞在外置盘上。
    def _refresh_sources(self, conn=None):
        mid = self.backup_target.currentData()
        clear_layout(self.source_box)
        self._last_inventory = ""
        self.source_open.hide()
        self.source_creation.hide()
        if not mid:
            self.source_own_label.setText("请选择一个收藏夹，查看和关联它的备份目录。")
            return

        def read(c):
            fav = c.execute("SELECT inventory_at, offline_sources FROM favlist WHERE media_id=?", (mid,)).fetchone()
            sources = flows.sources_for(c, mid)
            for src in sources:
                src["matches"] = c.execute(
                    """SELECT count(DISTINCT b.bvid) FROM backup_file b
                       JOIN favlist_video fv ON fv.bvid=b.bvid
                       WHERE fv.media_id=? AND b.scope=? AND b.kind!='archive'""",
                    (mid, src["path"]),
                ).fetchone()[0]
            return fav, sources

        try:
            fav, sources = self._with_db(read, conn)
            offline = set(json.loads(fav["offline_sources"] or "[]"))
        except Exception as exc:  # noqa: BLE001
            self.source_own_label.setText(f"读取来源失败：{flows.exc_text(exc)}")
            return
        self._last_inventory = fmt_ts(fav["inventory_at"]) if fav["inventory_at"] else ""
        own = next((s["path"] for s in sources if s["source"] == "own"), "")
        root = config.backup_root(config.load_config())
        self.source_own_label.setText(own or ("正在检查下载位置…" if root else "尚未设置下载位置"))
        checked = next((src for f in (self._plan_data or {}).get("favlists", []) for src in f.get("sources", [])
                        if src["source"] == "own" and src["path"] == own), {})
        self.source_open.setVisible(bool(own and own not in offline and checked.get("exists")))
        self.source_creation.setVisible(bool(own and own not in offline and checked.get("exists") is False))
        external = [s for s in sources if s["source"] == "external"]
        if not external:
            self.source_box.addWidget(_label("尚未关联已有备份目录。", muted=True))
        for source in external:
            path = source["path"]
            row = QHBoxLayout()
            icon = QLabel()
            icon.setPixmap(theme.nav_icon("folder", 28).pixmap(28))
            row.addWidget(icon)
            heading = QVBoxLayout()
            name = _label(path)
            name.setWordWrap(True)
            name.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            heading.addWidget(name)
            hint = f"已匹配 {source['matches']} 个视频"
            if path in offline and self._last_inventory:
                hint = f"上次检查成功　{self._last_inventory}"
            heading.addWidget(_label(hint, muted=True))
            row.addLayout(heading, 1)
            available = path not in offline
            state = _label("✓ 可用" if available else "！ 无法读取")
            state.setStyleSheet(f"color:{theme.GREEN if available else theme.ORANGE}")
            row.addWidget(state)
            if not available:
                row.addWidget(_button("重新检查", lambda: self._ensure_plan(force=True)))
            menu = QPushButton()
            menu.setIcon(theme.nav_icon("more"))
            menu.setAccessibleName("管理关联目录")
            menu.clicked.connect(lambda _=False, b=menu, p=path: self._source_menu(b, mid, p))
            row.addWidget(menu)
            self.source_box.addLayout(row)
            self.source_box.addSpacing(10)
        if offline:
            hint = _label("有目录无法读取。已保留上次检查结果，暂不重复下载。")
            hint.setStyleSheet(f"background:{theme.ORANGE_SOFT}; color:{theme.ORANGE}; padding:12px;")
            self.source_box.addWidget(hint)

    def _source_menu(self, button, mid, path):
        menu = QMenu(self)
        menu.addAction("打开目录", lambda: self._open_path(path))
        menu.addAction("解除关联", lambda: self._unclaim_source(mid, path)).setEnabled(self._worker is None)
        menu.exec(button.mapToGlobal(button.rect().bottomLeft()))

    def _browse_source_dir(self, mid):
        if not mid or self._worker is not None:
            self._status("请先选择收藏夹并等待当前任务结束。")
            return
        path = QFileDialog.getExistingDirectory(self, "选择已有备份目录", str(Path.home()))
        if path:
            self._claim_source(mid, path)

    def _claim_source(self, mid, target):
        def preview(result):
            dialog = _SourcePreview(result, self)
            dialog.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            dialog.accepted.connect(lambda: self._apply_source(mid, result["path"]))
            dialog.open()

        self._start_task("preview", lambda worker, stop: flows.preview_source(mid, target),
                         "正在匹配已有文件…", on_ok=preview)

    def _source_changed(self, message):
        self._invalidate_plan()
        self._pending_plan = True
        self._reload_all()
        if self.stack.currentIndex() != Page.VIDEOS:
            self._refresh_video_detail()
        self._status(message)

    def _apply_source(self, media_id, target):
        self._start_task("claim", lambda worker, stop: flows.claim_source(media_id, target),
                         "正在关联并检查备份目录…", with_lock=True,
                         on_ok=lambda result: self._source_changed(f"已关联只读目录：{result['path']}"))

    def _unclaim_source(self, media_id, path):
        if QMessageBox.question(
            self, "解除关联", f"不再把此目录作为当前收藏夹的备份来源？\n{path}\n\n原文件会保留。",
        ) != QMessageBox.StandardButton.Yes:
            return
        self._start_task("unclaim", lambda worker, stop: flows.unclaim_source(media_id, path),
                         "正在更新备份来源…", with_lock=True,
                         on_ok=lambda result: self._source_changed(f"已解除关联：{result['path']}"))
