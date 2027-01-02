"""Installed plugins view: left list with filtering/sorting/context menu and adaptive detail pane."""
from __future__ import annotations

import os
from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QFontMetrics
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ok import og
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.tabs import TabStrip
from ok.ui.qt.kit.theme import set_style_property
from ok.ui.qt.tasks.tasks_page import (
    TaskDetail,
    display_name,
    monogram,
    set_trigger_enabled,
    start_task,
    stop_task,
    task_active,
)

from ..git_sources import read_local_plugin_source
from ..ui_helpers import format_version, is_trigger_task, pending_change_text, plugin_manifest_meta
from ..workshop_config import (
    INSTALLED_SORT_NAME,
    INSTALLED_SORT_STATUS,
    PLUGIN_NAMESPACE,
    UPDATE_CHANNEL_BRANCH,
    UPDATE_CHANNEL_RELEASE,
)

LEFT_COLUMN_WIDTH = 276
PLUGIN_ROW_HEIGHT = 64


class InstalledPluginRow(QFrame):
    """Compact list item for one installed plugin with inline task controls and context menu."""

    picked = Signal(str)
    context_action = Signal(str, str)

    def __init__(
        self,
        namespace: str,
        name: str,
        version: str,
        tasks: list[Any],
        has_custom_tabs: bool,
        *,
        is_self: bool = False,
        update_label: str = "",
        pending_change: dict[str, Any] | None = None,
        has_error: bool = False,
        folded: bool = False,
        has_repo: bool = False,
        parent: QWidget | None = None,
    ):
        """Construct a row representing one installed plugin."""
        super().__init__(parent)
        self.namespace = namespace
        self._name = name
        self.tasks = list(tasks)
        self.has_custom_tabs = has_custom_tabs
        self.is_self = is_self
        self.folded = folded
        self.has_repo = has_repo
        self.has_update = bool(update_label)
        self.has_pending = pending_change is not None
        self.has_error = has_error
        self.is_running = False
        self.is_paused = False

        self.setFixedHeight(PLUGIN_ROW_HEIGHT)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setProperty("selected", False)

        self.tile = QLabel(monogram(name), self)
        self.tile.setObjectName("taskTile")
        self.tile.setFixedSize(38, 38)
        self.tile.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self.name_label = Label(name, "strong", self)
        self.name_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.name_label.setMinimumWidth(1)

        meta_parts: list[str] = []
        if version:
            meta_parts.append(format_version(version))
        if tasks and has_custom_tabs:
            meta_parts.append(f"{len(tasks)} 任务 · 页面")
        elif len(tasks) > 1:
            meta_parts.append(f"{len(tasks)} 个任务")
        elif has_custom_tabs:
            meta_parts.append("扩展页面")
        if folded and not is_self:
            meta_parts.append("已收纳")
        self._subtitle = " · ".join(meta_parts)
        self.sub_label = Label(self._subtitle, "caption", self)
        self.sub_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.sub_label.setMinimumWidth(1)

        text_col = QVBoxLayout()
        text_col.setContentsMargins(0, 0, 0, 0)
        text_col.setSpacing(2)
        text_col.addStretch(1)
        text_col.addWidget(self.name_label)
        text_col.addWidget(self.sub_label)
        text_col.addStretch(1)

        self.badge = Pill("", "neutral", self)
        self.badge.hide()

        self.quick_switch = None
        self.quick_button = None

        layout = QHBoxLayout(self)
        layout.setContentsMargins(10, 0, 10, 0)
        layout.setSpacing(10)
        layout.addWidget(self.tile)
        layout.addLayout(text_col, 1)
        layout.addWidget(self.badge)

        if len(self.tasks) == 1:
            sole = self.tasks[0]
            if is_trigger_task(sole):
                self.quick_switch = Switch(parent=self)
                self.quick_switch.setToolTip(display_name(sole))
                self.quick_switch.toggled.connect(lambda on, t=sole: set_trigger_enabled(t, on))
                layout.addWidget(self.quick_switch)
            else:
                self.quick_button = Button(icon="play", variant="secondary", size="small", parent=self)
                self.quick_button.setFixedSize(30, 30)
                self.quick_button.clicked.connect(lambda _=False, t=sole: self._toggle_task(t))
                layout.addWidget(self.quick_button)

        self._static_badge: tuple[str, str] | None = None
        if has_error:
            self._static_badge = ("异常", "danger")
        elif pending_change is not None:
            tone = "danger" if pending_change.get("phase") in ("failed", "recovery", "rollback") else "warning"
            self._static_badge = ("待重启", tone)
        elif update_label:
            self._static_badge = ("可更新", "accent")

        self.refresh_runtime()

    def set_selected(self, selected: bool) -> None:
        """Toggle selected visual state on this list row."""
        set_style_property(self, "selected", selected)

    def resizeEvent(self, event) -> None:
        """Elide title and subtitle text cleanly whenever row width changes."""
        super().resizeEvent(event)
        for lbl, text in ((self.name_label, self._name), (self.sub_label, self._subtitle)):
            width = max(40, lbl.width())
            lbl.setText(QFontMetrics(lbl.font()).elidedText(text, Qt.TextElideMode.ElideRight, width))
            lbl.setToolTip(text)

    def _toggle_task(self, task) -> None:
        """Start or stop a single non-trigger task from the inline button."""
        if task_active(task):
            stop_task(task)
        else:
            start_task(task, self)
        self.refresh_runtime()

    def refresh_runtime(self) -> None:
        """Synchronize badges and inline controls with current OK-WW task state."""
        any_running = False
        any_paused = False
        for task in self.tasks:
            if is_trigger_task(task):
                if task.enabled:
                    any_running = True
            else:
                if task_active(task):
                    any_running = True
                elif task.enabled and task.paused:
                    any_paused = True

        self.is_running = any_running
        self.is_paused = any_paused

        if self.quick_switch is not None and len(self.tasks) == 1:
            checked = bool(self.tasks[0].enabled)
            if self.quick_switch.isChecked() != checked:
                self.quick_switch.blockSignals(True)
                self.quick_switch.setChecked(checked)
                self.quick_switch.blockSignals(False)
        elif self.quick_button is not None and len(self.tasks) == 1:
            running = task_active(self.tasks[0])
            self.quick_button.set_icon("stop" if running else "play")
            self.quick_button.setToolTip("停止" if running else "启动")

        if any_running:
            self.badge.setText("运行中")
            self.badge.set_tone("success")
            self.badge.show()
        elif any_paused:
            self.badge.setText("已暂停")
            self.badge.set_tone("warning")
            self.badge.show()
        elif self._static_badge is not None:
            text, tone = self._static_badge
            self.badge.setText(text)
            self.badge.set_tone(tone)
            self.badge.show()
        else:
            self.badge.hide()

    def mouseReleaseEvent(self, event) -> None:
        """Emit ``picked`` when the user left-clicks inside the row."""
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.picked.emit(self.namespace)
        super().mouseReleaseEvent(event)

    def contextMenuEvent(self, event) -> None:
        """Show a quick context menu for starting/stopping, pinning, updating, or uninstalling."""
        self.picked.emit(self.namespace)
        menu = QMenu(self)

        if len(self.tasks) == 1:
            sole = self.tasks[0]
            if is_trigger_task(sole):
                lbl = "禁用触发任务" if sole.enabled else "启用触发任务"
                act = menu.addAction(lbl)
                act.triggered.connect(lambda: set_trigger_enabled(sole, not sole.enabled))
            else:
                lbl = "停止任务" if task_active(sole) else "启动任务"
                act = menu.addAction(lbl)
                act.triggered.connect(lambda: self._toggle_task(sole))
            menu.addSeparator()

        if self.has_repo and not self.has_pending:
            upd_lbl = "立即更新" if self.has_update else "检查更新"
            upd_act = menu.addAction(upd_lbl)
            upd_act.triggered.connect(lambda: self.context_action.emit(self.namespace, "update"))

        if not self.is_self:
            pin_act = menu.addAction("固定到左侧边栏" if self.folded else "收纳到插件工坊")
            pin_act.triggered.connect(lambda: self.context_action.emit(self.namespace, "toggle_pin"))

        folder_act = menu.addAction("打开插件目录")
        folder_act.triggered.connect(lambda: self.context_action.emit(self.namespace, "open_folder"))

        if not self.is_self and not self.has_pending:
            menu.addSeparator()
            del_act = menu.addAction("卸载插件")
            del_act.triggered.connect(lambda: self.context_action.emit(self.namespace, "uninstall"))

        menu.exec(event.globalPos())


class InstalledView(QWidget):
    """Installed-plugins master-detail view supporting task, page, and hybrid plugins."""

    full_width_changed = Signal(bool)
    go_store_requested = Signal()

    def __init__(
        self,
        *,
        config,
        sidebar_manager,
        resolve_repo: Callable[[str, str], tuple[str, str, str]],
        effective_channel: Callable[[str, dict[str, Any] | None], str],
        on_update_clicked: Callable[[str], None],
        on_view_notes: Callable[[str], None],
        on_pin_toggled: Callable[[str], None],
        on_channel_changed: Callable[[str, str], None],
        on_delete_clicked: Callable[[str], None],
        on_open_custom_page: Callable[[str], None],
        parent: QWidget | None = None,
    ):
        """Construct the Installed Plugins master-detail view."""
        super().__init__(parent)
        self.config = config
        self.sidebar_manager = sidebar_manager
        self._resolve_repo = resolve_repo
        self._effective_channel = effective_channel
        self._on_update_clicked = on_update_clicked
        self._on_view_notes = on_view_notes
        self._on_pin_toggled = on_pin_toggled
        self._on_channel_changed = on_channel_changed
        self._on_delete_clicked = on_delete_clicked
        self._on_open_custom_page = on_open_custom_page

        self._rows: dict[str, InstalledPluginRow] = {}
        self._entries: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._update_results: dict[str, dict[str, Any]] = {}
        self._update_errors: dict[str, str] = {}
        self._registry_by_ns: dict[str, Any] = {}

        self._selected_namespace: str | None = None
        self._selected_task = None
        self._current_plugin_tasks: list[Any] = []
        self._hybrid_mode_by_ns: dict[str, str] = {}
        self._embedded_active = False
        self._full_width_mode = False
        self._write_busy = False
        self._check_busy = False

        self._build_ui()

    def _build_ui(self) -> None:
        """Build the left list panel and right adaptive detail workspace."""
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        self.left_card = Card(self)
        self.left_card.setFixedWidth(LEFT_COLUMN_WIDTH)
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        self.installed_search = QLineEdit(self.left_card)
        self.installed_search.setPlaceholderText("搜索已装插件或任务...")
        self.installed_search.setClearButtonEnabled(True)
        self.installed_search.textChanged.connect(self._filter_list)
        left_layout.addWidget(self.installed_search)

        filter_row = QHBoxLayout()
        filter_row.setContentsMargins(0, 0, 0, 0)
        filter_row.setSpacing(6)
        self.filter_combo = ComboBox(parent=self.left_card)
        self.filter_combo.addItem("全部状态", userData="all")
        self.filter_combo.addItem("运行中", userData="running")
        self.filter_combo.addItem("可更新", userData="updatable")
        self.filter_combo.addItem("待重启", userData="pending")
        self.filter_combo.currentIndexChanged.connect(self._filter_list)

        self.sort_combo = ComboBox(parent=self.left_card)
        self.sort_combo.addItem("状态优先", userData=INSTALLED_SORT_STATUS)
        self.sort_combo.addItem("名称排序", userData=INSTALLED_SORT_NAME)
        sort_idx = self.sort_combo.findData(self.config.installed_sort)
        self.sort_combo.setCurrentIndex(sort_idx if sort_idx >= 0 else 0)
        self.sort_combo.currentIndexChanged.connect(self._on_sort_changed)

        filter_row.addWidget(self.filter_combo, 1)
        filter_row.addWidget(self.sort_combo, 1)
        left_layout.addLayout(filter_row)

        self.installed_scroll = QScrollArea(self.left_card)
        self.installed_scroll.setWidgetResizable(True)
        self.installed_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.installed_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        list_contents = QWidget()
        list_contents.setObjectName("scrollContents")
        self.installed_list_layout = QVBoxLayout(list_contents)
        self.installed_list_layout.setContentsMargins(0, 0, 0, 0)
        self.installed_list_layout.setSpacing(4)
        self.installed_list_layout.addStretch(1)
        self.installed_scroll.setWidget(list_contents)
        left_layout.addWidget(self.installed_scroll, 1)

        layout.addWidget(self.left_card)

        right_col = QWidget(self)
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        self.plugin_header_card = Card(right_col)
        self.hdr_layout = hdr = QVBoxLayout(self.plugin_header_card)
        hdr.setContentsMargins(14, 10, 14, 10)
        hdr.setSpacing(6)

        hdr_identity = QHBoxLayout()
        hdr_identity.setSpacing(8)
        self.hdr_back_btn = Button("插件列表", "chevron-left", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_back_btn.setToolTip("恢复显示左侧插件列表")
        self.hdr_back_btn.clicked.connect(lambda: self.set_full_width_mode(False))
        self.hdr_back_btn.hide()
        self.hdr_title = Label("选择一个插件", "title", self.plugin_header_card)
        self.hdr_version = Pill("", "neutral", self.plugin_header_card)
        self.hdr_version.hide()
        self.hdr_source = Pill("", "neutral", self.plugin_header_card)
        self.hdr_source.hide()
        hdr_identity.addWidget(self.hdr_back_btn)
        hdr_identity.addWidget(self.hdr_title)
        hdr_identity.addWidget(self.hdr_version)
        hdr_identity.addWidget(self.hdr_source)
        hdr_identity.addStretch(1)
        hdr.addLayout(hdr_identity)

        self.hdr_desc = Label("", "secondary", self.plugin_header_card, word_wrap=True)
        self.hdr_desc.hide()
        hdr.addWidget(self.hdr_desc)

        self.hdr_notice = Label("", "secondary", self.plugin_header_card, word_wrap=True)
        self.hdr_notice.hide()
        hdr.addWidget(self.hdr_notice)

        hdr_actions = FlowLayout(spacing=8)

        self.hdr_open_page_btn = Button("独立页面", "link", "primary", "small", parent=self.plugin_header_card)
        self.hdr_open_page_btn.setToolTip("跳转到该插件在 OK-WW 中的独立页面")
        self.hdr_open_page_btn.clicked.connect(self._handle_open_custom_page)
        self.hdr_open_page_btn.hide()

        self.hdr_expand_btn = Button("展开全宽", "window-maximize", "secondary", "small", parent=self.plugin_header_card)
        self.hdr_expand_btn.setToolTip("隐藏左侧插件列表，让当前页面铺满整个工坊宽度")
        self.hdr_expand_btn.clicked.connect(lambda: self.set_full_width_mode(not self._full_width_mode))
        self.hdr_expand_btn.hide()

        self.hdr_update_btn = Button("检查更新", "refresh", "secondary", "small", parent=self.plugin_header_card)
        self.hdr_update_btn.clicked.connect(self._handle_update_clicked)

        self.hdr_notes_btn = Button("更新日志", "info", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_notes_btn.setToolTip("查看最新版本更新说明")
        self.hdr_notes_btn.clicked.connect(self._handle_view_notes)
        self.hdr_notes_btn.hide()

        self.hdr_pin_btn = Button("收纳到工坊", "panel", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_pin_btn.clicked.connect(self._handle_pin_toggled)

        self.hdr_more_btn = Button("更多", "chevron-down", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_more_btn.setToolTip("更新通道、打开目录、卸载插件等更多操作")
        self.hdr_more_btn.clicked.connect(self._show_more_menu)

        for btn in (
            self.hdr_open_page_btn,
            self.hdr_expand_btn,
            self.hdr_update_btn,
            self.hdr_notes_btn,
            self.hdr_pin_btn,
            self.hdr_more_btn,
        ):
            hdr_actions.addWidget(btn)
        hdr.addLayout(hdr_actions)

        right_layout.addWidget(self.plugin_header_card)

        # Mode switcher for hybrid plugins that provide both runnable tasks and custom pages
        self.hybrid_mode_tabs = TabStrip("pill", right_col)
        self.hybrid_mode_tabs.add_tab("tasks", "任务配置", icon="tasks")
        self.hybrid_mode_tabs.add_tab("page", "扩展页面", icon="grid")
        self.hybrid_mode_tabs.current_changed.connect(self._on_hybrid_mode_changed)
        self.hybrid_mode_tabs.hide()
        right_layout.addWidget(self.hybrid_mode_tabs)

        self.detail_stack = QStackedWidget(right_col)

        task_container = QWidget(self.detail_stack)
        task_layout = QVBoxLayout(task_container)
        task_layout.setContentsMargins(0, 0, 0, 0)
        task_layout.setSpacing(10)
        self.plugin_task_tabs = TabStrip("pill", task_container)
        self.plugin_task_tabs.current_changed.connect(self._on_plugin_task_tab_changed)
        self.plugin_task_tabs.hide()
        self.task_detail = TaskDetail(task_container)
        task_layout.addWidget(self.plugin_task_tabs)
        task_layout.addWidget(self.task_detail, 1)
        self.detail_stack.addWidget(task_container)

        custom_container = Card(self.detail_stack)
        custom_layout = QVBoxLayout(custom_container)
        custom_layout.setContentsMargins(2, 2, 2, 2)
        custom_layout.setSpacing(0)

        self.custom_fallback_bar = QWidget(custom_container)
        fallback_layout = QHBoxLayout(self.custom_fallback_bar)
        fallback_layout.setContentsMargins(16, 14, 16, 14)
        fallback_layout.setSpacing(10)
        self.custom_page_hint = Label(
            "该扩展页面暂无法内嵌显示，可点击上方「独立页面」打开。",
            "secondary",
            self.custom_fallback_bar,
            word_wrap=True,
        )
        fallback_layout.addWidget(self.custom_page_hint, 1)
        self.custom_fallback_bar.hide()
        custom_layout.addWidget(self.custom_fallback_bar)

        self.embed_host = QWidget(custom_container)
        self.embed_host.setObjectName("scrollContents")
        self.embed_host_layout = QVBoxLayout(self.embed_host)
        self.embed_host_layout.setContentsMargins(0, 0, 0, 0)
        self.embed_host_layout.setSpacing(0)
        custom_layout.addWidget(self.embed_host, 1)
        self.detail_stack.addWidget(custom_container)

        overview_card = Card(self.detail_stack)
        ov_layout = QVBoxLayout(overview_card)
        ov_layout.setContentsMargins(28, 32, 28, 32)
        ov_layout.setSpacing(10)
        ov_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.overview_title = Label("尚未安装其他插件", "title", overview_card)
        self.overview_body = Label("", "secondary", overview_card, word_wrap=True)
        ov_btns = QHBoxLayout()
        ov_btns.setSpacing(8)
        self.ov_go_store_btn = Button("前往插件商店", "download", "primary", parent=overview_card)
        self.ov_go_store_btn.clicked.connect(self.go_store_requested.emit)
        ov_btns.addWidget(self.ov_go_store_btn)
        ov_btns.addStretch(1)
        ov_layout.addWidget(self.overview_title)
        ov_layout.addWidget(self.overview_body)
        ov_layout.addSpacing(6)
        ov_layout.addLayout(ov_btns)
        ov_layout.addStretch(1)
        self.detail_stack.addWidget(overview_card)

        right_layout.addWidget(self.detail_stack, 1)
        layout.addWidget(right_col, 1)

    @property
    def selected_namespace(self) -> str | None:
        """Return the currently selected installed plugin namespace."""
        return self._selected_namespace

    @property
    def full_width_mode(self) -> bool:
        """Return ``True`` when the custom-page focus mode is active."""
        return self._full_width_mode

    def set_busy(self, *, write_busy: bool, check_busy: bool) -> None:
        """Update button enablement according to current write and check lane states."""
        self._write_busy = write_busy
        self._check_busy = check_busy
        self.render_selected_detail()

    def _entry_sort_key(self, entry: dict[str, Any]) -> tuple[Any, ...]:
        """Compute sort key for one installed plugin entry."""
        name_key = str(entry.get("script_name", "")).casefold()
        if self.config.installed_sort == INSTALLED_SORT_NAME:
            return (name_key,)
        ns = entry["file_name"]
        loaded = og.task_manager.imported_scripts.get(ns, {})
        tasks = [t for t in loaded.get("tasks", ()) if getattr(t, "visible", True)]
        running = any(
            (t.enabled if is_trigger_task(t) else task_active(t))
            for t in tasks
        )
        upd = self._update_results.get(ns)
        has_upd = bool(upd and upd.get("has_update"))
        has_pending = ns in self._pending
        return (0 if running else 1, 0 if has_upd else 1, 0 if has_pending else 1, name_key)

    def _on_sort_changed(self) -> None:
        """Persist sort mode change and re-order the installed list."""
        mode = str(self.sort_combo.currentData() or INSTALLED_SORT_STATUS)
        self.config.set("installed_sort", mode)
        self.rebuild_list(
            list(self._entries.values()),
            pending=self._pending,
            update_results=self._update_results,
            update_errors=self._update_errors,
            registry_by_ns=self._registry_by_ns,
        )

    def rebuild_list(
        self,
        entries: list[dict[str, Any]],
        *,
        pending: dict[str, dict[str, Any]],
        update_results: dict[str, dict[str, Any]],
        update_errors: dict[str, str],
        registry_by_ns: dict[str, Any],
    ) -> None:
        """Rebuild the left installed-plugin list while preserving scroll position."""
        self._entries = {e["file_name"]: e for e in entries}
        self._pending = dict(pending)
        self._update_results = dict(update_results)
        self._update_errors = dict(update_errors)
        self._registry_by_ns = dict(registry_by_ns)

        scroll_bar = self.installed_scroll.verticalScrollBar()
        saved_scroll = scroll_bar.value() if scroll_bar is not None else 0

        while self.installed_list_layout.count() > 1:
            item = self.installed_list_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self._rows.clear()

        ordered = sorted(entries, key=self._entry_sort_key)
        manager = og.task_manager
        for entry in ordered:
            ns = entry["file_name"]
            loaded = manager.imported_scripts.get(ns, {})
            tasks = [t for t in loaded.get("tasks", ()) if getattr(t, "visible", True)]
            custom_tabs = list(loaded.get("custom_tabs", ())) or list(entry.get("custom_tabs") or ())
            if not custom_tabs:
                custom_tabs = [t for t in tasks if callable(getattr(t, "create_import_page", None))]
            errors = list(loaded.get("errors", ())) + list(loaded.get("tab_errors", {}).values())
            upd = self._update_results.get(ns)
            update_label = upd.get("latest_label", "") if (upd and upd.get("has_update")) else ""
            repo, _branch, _subdir = self._resolve_repo(ns, entry["folder"])
            row = InstalledPluginRow(
                ns,
                entry.get("script_name", ns),
                entry.get("version", ""),
                tasks,
                bool(custom_tabs),
                is_self=(ns == PLUGIN_NAMESPACE),
                update_label=update_label,
                pending_change=self._pending.get(ns),
                has_error=bool(errors),
                folded=self.sidebar_manager.is_folded(ns),
                has_repo=bool(repo),
                parent=self.installed_scroll.widget(),
            )
            row.picked.connect(self.select_plugin)
            row.context_action.connect(self._on_row_context_action)
            self._rows[ns] = row
            self.installed_list_layout.insertWidget(self.installed_list_layout.count() - 1, row)

        self._filter_list()

        selected = self._selected_namespace if self._selected_namespace in self._entries else None
        if selected is None:
            remembered = str(self.config.get("last_selected_plugin") or "")
            if remembered in self._entries:
                selected = remembered
        if selected is None and ordered:
            selected = next((e["file_name"] for e in ordered if e["file_name"] != PLUGIN_NAMESPACE), ordered[0]["file_name"])
        self.select_plugin(selected)

        if scroll_bar is not None and saved_scroll > 0:
            QTimer.singleShot(0, lambda v=saved_scroll: scroll_bar.setValue(min(v, scroll_bar.maximum())))

    def _on_row_context_action(self, namespace: str, action: str) -> None:
        """Dispatch a right-click context menu action from a plugin row."""
        if action == "update":
            self._on_update_clicked(namespace)
        elif action == "toggle_pin":
            self._on_pin_toggled(namespace)
        elif action == "open_folder":
            self._open_folder(namespace)
        elif action == "uninstall":
            self._on_delete_clicked(namespace)

    def _filter_list(self) -> None:
        """Filter installed rows by search query and status filter dropdown."""
        query = self.installed_search.text().strip().casefold()
        mode = str(self.filter_combo.currentData() or "all")
        for ns, row in self._rows.items():
            visible = True
            if mode == "running":
                visible = row.is_running or row.is_paused
            elif mode == "updatable":
                visible = row.has_update
            elif mode == "pending":
                visible = row.has_pending
            if visible and query:
                entry = self._entries.get(ns, {})
                haystack = " ".join(
                    [ns, str(entry.get("script_name", "")), *(display_name(t) for t in row.tasks)]
                ).casefold()
                visible = query in haystack
            row.setVisible(visible)

    def select_plugin(self, namespace: str | None) -> None:
        """Select ``namespace`` in the list and render its detail pane."""
        if self._selected_namespace != namespace:
            self.sidebar_manager.restore_embedded()
            self._embedded_active = False
            if self._selected_namespace in self._rows:
                self._rows[self._selected_namespace].set_selected(False)
            self._selected_namespace = namespace
            if namespace:
                self.config.set("last_selected_plugin", namespace)
        if namespace in self._rows:
            self._rows[namespace].set_selected(True)
        self.render_selected_detail()

    def render_selected_detail(self) -> None:
        """Update the right-hand header card and detail workspace for the selected plugin."""
        ns = self._selected_namespace
        if not ns or ns not in self._entries:
            self.plugin_header_card.hide()
            self.hybrid_mode_tabs.hide()
            self.detail_stack.setCurrentIndex(2)
            self.overview_title.setText("尚未安装其他插件")
            self.overview_body.setText("切换到「插件商店」即可一键下载安装插件，或点击右上角从 GitHub / 本地 ZIP 导入。")
            return

        self.plugin_header_card.show()
        entry = self._entries[ns]
        folder = entry["folder"]
        manifest = plugin_manifest_meta(folder)
        loaded = og.task_manager.imported_scripts.get(ns, {})
        tasks = [t for t in loaded.get("tasks", ()) if getattr(t, "visible", True)]
        custom_tabs = list(loaded.get("custom_tabs", ())) or list(entry.get("custom_tabs") or ())
        if not custom_tabs:
            custom_tabs = [t for t in tasks if callable(getattr(t, "create_import_page", None))]
        has_tasks = bool(tasks)
        has_custom = bool(custom_tabs)
        is_hybrid = has_tasks and has_custom
        is_custom_only = has_custom and not has_tasks

        source = read_local_plugin_source(folder)
        reg = self._registry_by_ns.get(ns)
        repo, _branch, _subdir = self._resolve_repo(ns, folder)
        pending = self._pending.get(ns)
        upd = self._update_results.get(ns)
        upd_err = self._update_errors.get(ns)

        self.hdr_title.setText(entry.get("script_name", ns))
        version = entry.get("version") or manifest.get("version") or ""
        if version:
            self.hdr_version.setText(format_version(version))
            self.hdr_version.show()
        else:
            self.hdr_version.hide()

        if source:
            mode = source.get("mode", "release")
            tag = source.get("tag") or ""
            repo_short = source["repository"].split("/")[-1]
            label = f"Git · {tag}" if mode == "branch" else f"GitHub · {repo_short}"
            self.hdr_source.setText(label)
            self.hdr_source.setToolTip(f"{source['repository']} ({tag or mode})")
            self.hdr_source.set_tone("accent" if mode == "branch" else "neutral")
            self.hdr_source.show()
        elif repo:
            repo_short = repo.split("/")[-1]
            self.hdr_source.setText(f"GitHub · {repo_short}")
            self.hdr_source.setToolTip(repo)
            self.hdr_source.set_tone("neutral")
            self.hdr_source.show()
        else:
            self.hdr_source.setText("本地导入")
            self.hdr_source.setToolTip(folder)
            self.hdr_source.set_tone("neutral")
            self.hdr_source.show()

        # Determine whether the custom page pane will be displayed
        if is_hybrid:
            active_hybrid_mode = self._hybrid_mode_by_ns.get(ns, "tasks")
            self.hybrid_mode_tabs.blockSignals(True)
            self.hybrid_mode_tabs.set_current(active_hybrid_mode)
            self.hybrid_mode_tabs.blockSignals(False)
            self.hybrid_mode_tabs.show()
            showing_page = active_hybrid_mode == "page"
        else:
            self.hybrid_mode_tabs.hide()
            showing_page = is_custom_only

        desc = str(manifest.get("description") or (reg.description if reg else "") or "").strip()
        self.hdr_title.setToolTip(desc)
        self.hdr_desc.setText(desc)
        self.hdr_desc.setVisible(bool(desc) and not showing_page)
        if showing_page:
            self.hdr_layout.setContentsMargins(12, 8, 12, 8)
            self.hdr_layout.setSpacing(6)
        else:
            self.hdr_layout.setContentsMargins(16, 12, 16, 12)
            self.hdr_layout.setSpacing(8)

        errors = list(loaded.get("errors", ())) + list(loaded.get("tab_errors", {}).values())
        if errors:
            self.hdr_notice.setText("加载错误：" + "；".join(errors))
            set_style_property(self.hdr_notice, "tone", "danger")
            self.hdr_notice.show()
        elif pending is not None:
            msg, tone = pending_change_text(pending)
            self.hdr_notice.setText(msg)
            set_style_property(self.hdr_notice, "tone", tone)
            self.hdr_notice.show()
        elif upd_err:
            self.hdr_notice.setText(f"更新检查失败：{upd_err}")
            set_style_property(self.hdr_notice, "tone", "warning")
            self.hdr_notice.show()
        else:
            self.hdr_notice.hide()

        channel = self._effective_channel(ns, source)

        if pending is not None:
            locked = pending.get("phase") not in ("pending", "failed")
            self.hdr_update_btn.setText("取消待生效变更")
            self.hdr_update_btn.set_icon("x")
            self.hdr_update_btn.set_variant("secondary")
            self.hdr_update_btn.setEnabled(not self._write_busy and not locked)
            self.hdr_update_btn.show()
        elif repo:
            ch_label = "Git 分支" if channel == UPDATE_CHANNEL_BRANCH else "Release"
            if upd and upd.get("has_update"):
                self.hdr_update_btn.setText(f"更新 {upd.get('latest_label', '')}")
                self.hdr_update_btn.set_icon("download")
                self.hdr_update_btn.set_variant("primary")
                self.hdr_update_btn.setEnabled(not self._write_busy)
            else:
                self.hdr_update_btn.setText("检查更新")
                self.hdr_update_btn.set_icon("refresh")
                self.hdr_update_btn.set_variant("secondary")
                self.hdr_update_btn.setEnabled(not self._check_busy and not self._write_busy)
            self.hdr_update_btn.setToolTip(f"当前更新通道：{ch_label}（可在「更多」菜单切换）")
            self.hdr_update_btn.show()
        else:
            self.hdr_update_btn.hide()

        has_notes = bool(upd and (upd.get("release_notes") or upd.get("html_url")))
        self.hdr_notes_btn.setVisible(has_notes and pending is None)

        folded = self.sidebar_manager.is_folded(ns)
        self.hdr_pin_btn.setText("固定侧边栏" if folded else "收纳到工坊")
        self.hdr_pin_btn.setToolTip(
            "当前已收纳进插件工坊；点击可恢复独立的左侧边栏入口"
            if folded
            else "当前在左侧边栏独立显示；点击可收纳到插件工坊内"
        )
        self.hdr_pin_btn.setVisible(not showing_page)
        self.hdr_open_page_btn.setVisible(has_custom)
        self.hdr_expand_btn.setVisible(showing_page)
        self.hdr_more_btn.setEnabled(not self._write_busy)
        if not showing_page and self._full_width_mode:
            self.set_full_width_mode(False)

        if showing_page:
            self.detail_stack.setCurrentIndex(1)
            self._mount_custom_page(ns)
        elif has_tasks:
            if self._embedded_active:
                self.sidebar_manager.restore_embedded()
                self._embedded_active = False
            self.detail_stack.setCurrentIndex(0)
            self._show_plugin_tasks(tasks)
        else:
            self.detail_stack.setCurrentIndex(2)
            self.overview_title.setText(entry.get("script_name", ns))
            self.overview_body.setText("该插件未声明可见任务或自定义页面。请检查插件日志或点击上方打开插件目录。")

    def _on_hybrid_mode_changed(self, mode: str) -> None:
        """Switch a hybrid plugin between its TaskDetail view and embedded custom page."""
        ns = self._selected_namespace
        if not ns:
            return
        self._hybrid_mode_by_ns[ns] = mode if mode in ("tasks", "page") else "tasks"
        self.render_selected_detail()

    def _show_plugin_tasks(self, tasks: list[Any]) -> None:
        """Populate the task switcher strip and bind ``TaskDetail`` to the selected task."""
        self.plugin_task_tabs.blockSignals(True)
        self.plugin_task_tabs.clear()
        self._current_plugin_tasks = list(tasks)
        for idx, task in enumerate(tasks):
            self.plugin_task_tabs.add_tab(str(idx), display_name(task))
        self.plugin_task_tabs.setVisible(len(tasks) > 1)
        target_idx = 0
        if self._selected_task in tasks:
            target_idx = tasks.index(self._selected_task)
        if tasks:
            self.plugin_task_tabs.set_current(str(target_idx))
        self.plugin_task_tabs.blockSignals(False)
        self._select_plugin_task(tasks[target_idx] if tasks else None)

    def _on_plugin_task_tab_changed(self, key: str) -> None:
        """Switch active task when a multi-task plugin tab pill is clicked."""
        try:
            idx = int(key)
            if 0 <= idx < len(self._current_plugin_tasks):
                self._select_plugin_task(self._current_plugin_tasks[idx])
        except ValueError:
            pass

    def _select_plugin_task(self, task) -> None:
        """Bind OK-WW's native ``TaskDetail`` to ``task``."""
        self._selected_task = task
        self.task_detail.show_task(task, is_trigger_task(task) if task is not None else False)

    def _mount_custom_page(self, namespace: str) -> None:
        """Auto-embed a custom-tab plugin directly into the right pane."""
        widget = self.sidebar_manager.embed_custom_page(namespace, self.embed_host_layout)
        self._embedded_active = widget is not None
        self.custom_fallback_bar.setVisible(not self._embedded_active)
        self.embed_host.setVisible(self._embedded_active)

    def restore_embedded_if_needed(self) -> None:
        """Return any embedded custom page to ``MainWindow.stack`` when leaving this view."""
        if self._embedded_active:
            self.sidebar_manager.restore_embedded()
            self._embedded_active = False
        if self._full_width_mode:
            self.set_full_width_mode(False)

    def remount_embedded_if_active(self) -> None:
        """Re-embed the selected custom page when returning to the Installed view."""
        ns = self._selected_namespace
        if (
            ns
            and ns in self._entries
            and self.detail_stack.currentIndex() == 1
            and self.sidebar_manager._embedded_widget is None
        ):
            self._mount_custom_page(ns)

    def set_full_width_mode(self, enabled: bool) -> None:
        """Toggle full-width focus mode for embedded custom pages."""
        enabled = bool(enabled)
        if self._full_width_mode == enabled:
            return
        self._full_width_mode = enabled
        self.left_card.setVisible(not self._full_width_mode)
        self.hdr_back_btn.setVisible(self._full_width_mode)
        self.hdr_expand_btn.setText("恢复分栏" if self._full_width_mode else "展开全宽")
        self.hdr_expand_btn.set_icon("window-restore" if self._full_width_mode else "window-maximize")
        self.full_width_changed.emit(self._full_width_mode)

    def _open_folder(self, namespace: str) -> None:
        """Open the plugin folder in the OS file explorer."""
        entry = self._entries.get(namespace)
        if entry and os.path.isdir(entry["folder"]):
            QDesktopServices.openUrl(QUrl.fromLocalFile(entry["folder"]))

    def _handle_open_custom_page(self) -> None:
        """Leave embedded mode and jump to the plugin's standalone sidebar page."""
        if not self._selected_namespace:
            return
        self._embedded_active = False
        if self._full_width_mode:
            self.set_full_width_mode(False)
        self._on_open_custom_page(self._selected_namespace)

    def _handle_update_clicked(self) -> None:
        """Forward primary update/cancel button click for the selected plugin."""
        if self._selected_namespace:
            self._on_update_clicked(self._selected_namespace)

    def _handle_view_notes(self) -> None:
        """Forward release-notes preview request for the selected plugin."""
        if self._selected_namespace:
            self._on_view_notes(self._selected_namespace)

    def _handle_pin_toggled(self) -> None:
        """Forward sidebar pin/fold toggle for the selected plugin."""
        if self._selected_namespace:
            self._on_pin_toggled(self._selected_namespace)

    def _show_more_menu(self) -> None:
        """Open the overflow action menu for the currently selected plugin."""
        ns = self._selected_namespace
        if not ns or ns not in self._entries:
            return
        entry = self._entries[ns]
        folder = entry["folder"]
        source = read_local_plugin_source(folder)
        repo, _branch, _subdir = self._resolve_repo(ns, folder)
        pending = self._pending.get(ns)
        folded = self.sidebar_manager.is_folded(ns)
        upd = self._update_results.get(ns)

        menu = QMenu(self.hdr_more_btn)
        pin_action = menu.addAction("固定到左侧边栏" if folded else "收纳到插件工坊")
        pin_action.triggered.connect(lambda: self._on_pin_toggled(ns))

        if upd and (upd.get("release_notes") or upd.get("html_url")):
            notes_act = menu.addAction("查看版本更新日志")
            notes_act.triggered.connect(lambda: self._on_view_notes(ns))

        if repo and pending is None:
            menu.addSeparator()
            current_channel = self._effective_channel(ns, source)
            rel_act = menu.addAction("更新通道：GitHub Release")
            rel_act.setCheckable(True)
            rel_act.setChecked(current_channel == UPDATE_CHANNEL_RELEASE)
            rel_act.triggered.connect(lambda: self._on_channel_changed(ns, UPDATE_CHANNEL_RELEASE))

            br_act = menu.addAction("更新通道：Git 分支快照")
            br_act.setCheckable(True)
            br_act.setChecked(current_channel == UPDATE_CHANNEL_BRANCH)
            br_act.triggered.connect(lambda: self._on_channel_changed(ns, UPDATE_CHANNEL_BRANCH))

        menu.addSeparator()
        folder_act = menu.addAction("打开插件目录")
        folder_act.triggered.connect(lambda: self._open_folder(ns))
        if repo:
            repo_act = menu.addAction(f"打开 GitHub ({repo})")
            repo_act.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(f"https://github.com/{repo}")))

        if pending is None:
            menu.addSeparator()
            del_act = menu.addAction("卸载插件")
            del_act.triggered.connect(lambda: self._on_delete_clicked(ns))

        menu.exec(self.hdr_more_btn.mapToGlobal(self.hdr_more_btn.rect().bottomLeft()))

    def refresh_runtime(self, task=None) -> None:
        """Refresh live task badges across visible rows and ``TaskDetail``."""
        for row in self._rows.values():
            if task is None or task in row.tasks:
                row.refresh_runtime()
        self.task_detail.refresh()
        if str(self.filter_combo.currentData() or "all") == "running":
            self._filter_list()
