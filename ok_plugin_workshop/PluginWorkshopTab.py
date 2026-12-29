"""Unified OK-WW Plugin Workshop (插件工坊) page.

Provides a single native Fluent/Kit page imported via ``ok_import/ok_plugin_workshop``
that manages:
- Installed plugins: launch/stop/pause/trigger tasks, edit configs & live info
  (reusing OK-WW's native TaskDetail/ConfigForm), open/embed custom tab pages,
  pin/fold sidebar entries, check/apply updates, uninstall or cancel staged changes.
- Online Plugin Store: browse registry.json (with mirror & offline fallback),
  1-click install (hot-loaded without restart) or update via GitHub Releases or
  Git Branch Snapshots (no local git required), plus manual GitHub repo & ZIP import.
- Settings: sidebar folding policy, GitHub proxy prefix, registry sources,
  default update channel, and Workshop self-update.
"""
from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from PySide6.QtCore import QObject, QRunnable, QSize, Qt, QThreadPool, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QFontMetrics
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPlainTextEdit,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ok import Logger, og
from ok.core.events import communicate
from ok.core.plugin_staging import cancel_pending_plugin_change, pending_plugin_changes
from ok.core.script_packager import get_ok_import_folder, load_manifest, scan_import_folders
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.dialogs import Dialog, confirm
from ok.ui.qt.kit.feedback import Pill, show_toast
from ok.ui.qt.kit.icons import icon as kit_icon
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.layout import FlowLayout
from ok.ui.qt.kit.switch import Switch
from ok.ui.qt.kit.tabs import TabStrip
from ok.ui.qt.kit.theme import set_style_property, theme
from ok.ui.qt.tasks.tasks_page import (
    TaskDetail,
    display_name,
    monogram,
    set_trigger_enabled,
    start_task,
    stop_task,
    task_active,
)

from .git_sources import (
    check_plugin_update,
    download_branch_archive,
    download_release_archive,
    fetch_latest_release_assets,
    finalize_installed_plugin,
    is_newer_version,
    parse_github_repo,
    prepare_local_archive,
    read_local_plugin_source,
    stage_prepared_archive,
)
from .registry import (
    RegistryPlugin,
    fetch_online_registry,
    load_bundled_registry,
    merge_registry_with_custom,
)
from .sidebar_manager import SidebarManager
from .workshop_config import (
    DEFAULT_REGISTRY_URLS,
    DEFAULT_WORKSHOP_REPO,
    PLUGIN_NAMESPACE,
    PROXY_PRESETS,
    SIDEBAR_MODE_ALL,
    SIDEBAR_MODE_NONE,
    SIDEBAR_MODE_TASKS_ONLY,
    UPDATE_CHANNEL_BRANCH,
    UPDATE_CHANNEL_RELEASE,
    WorkshopConfig,
)

logger = Logger.get_logger(__name__)

LEFT_COLUMN_WIDTH = 264
PLUGIN_ROW_HEIGHT = 64


# --- background worker --------------------------------------------------------


class _JobSignals(QObject):
    finished = Signal(object, object, object)


class _Job(QRunnable):
    def __init__(self, operation):
        super().__init__()
        self.operation = operation
        self.signals = _JobSignals()

    def run(self):
        try:
            result = self.operation()
        except Exception as error:
            self.signals.finished.emit(self, None, str(error))
        else:
            self.signals.finished.emit(self, result, None)


# --- helper functions ---------------------------------------------------------


def _is_trigger_task(task) -> bool:
    try:
        from ok.task.task import TriggerTask
        return isinstance(task, TriggerTask)
    except Exception:
        return False


def _format_version(version: str) -> str:
    cleaned = str(version or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("v", "V")) or "@" in cleaned:
        return cleaned
    return f"v{cleaned}"


def _pending_change_text(change: dict[str, Any]) -> tuple[str, str]:
    phase = change.get("phase", "")
    if phase in ("failed", "recovery"):
        return f"变更失败：{change.get('error', '')}", "danger"
    if phase == "rollback":
        return "上次更新加载失败，重启 OK-WW 后自动回滚。", "danger"
    if phase == "committed":
        return "旧版本备份待清理，重启后完成。", "warning"
    if change.get("action") == "delete":
        return "已计划卸载，重启 OK-WW 后生效。", "warning"
    ver = _format_version(str(change.get("version") or ""))
    return f"更新已下载{(' ' + ver) if ver else ''}，重启 OK-WW 后生效。", "warning"


def _plugin_manifest_meta(folder: str | Path) -> dict[str, Any]:
    try:
        return load_manifest(str(folder)) or {}
    except Exception:
        return {}


# --- installed plugin row -----------------------------------------------------


class InstalledPluginRow(QFrame):
    """Compact list item for one installed plugin in the left column."""

    picked = Signal(str)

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
        parent=None,
    ):
        super().__init__(parent)
        self.namespace = namespace
        self._name = name
        self.tasks = list(tasks)
        self.has_custom_tabs = has_custom_tabs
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
            meta_parts.append(_format_version(version))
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

        # Inline quick start/stop or trigger switch for single-task plugins
        if len(self.tasks) == 1:
            sole = self.tasks[0]
            if _is_trigger_task(sole):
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
        set_style_property(self, "selected", selected)

    def resizeEvent(self, event) -> None:
        super().resizeEvent(event)
        for lbl, text in ((self.name_label, self._name), (self.sub_label, self._subtitle)):
            width = max(40, lbl.width())
            lbl.setText(QFontMetrics(lbl.font()).elidedText(text, Qt.TextElideMode.ElideRight, width))
            lbl.setToolTip(text)

    def _toggle_task(self, task) -> None:
        if task_active(task):
            stop_task(task)
        else:
            start_task(task, self)
        self.refresh_runtime()

    def refresh_runtime(self) -> None:
        any_running = False
        any_paused = False
        for task in self.tasks:
            if _is_trigger_task(task):
                if task.enabled:
                    any_running = True
            else:
                if task_active(task):
                    any_running = True
                elif task.enabled and task.paused:
                    any_paused = True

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
        if event.button() == Qt.MouseButton.LeftButton and self.rect().contains(event.position().toPoint()):
            self.picked.emit(self.namespace)
        super().mouseReleaseEvent(event)


# --- store catalog card -------------------------------------------------------


class StorePluginCard(Card):
    """One catalog entry in the Plugin Store view."""

    def __init__(
        self,
        plugin: RegistryPlugin,
        *,
        installed_version: str | None,
        pending_change: dict[str, Any] | None,
        update_info: dict[str, Any] | None,
        busy: bool,
        on_install,
        on_install_branch,
        on_open_repo,
        on_select_installed,
        parent=None,
    ):
        super().__init__(parent)
        tile = QLabel(monogram(plugin.script_name), self)
        tile.setObjectName("taskTile")
        tile.setFixedSize(42, 42)
        tile.setAlignment(Qt.AlignmentFlag.AlignCenter)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(Label(plugin.script_name, "strong", self))
        if plugin.version:
            title_row.addWidget(Pill(_format_version(plugin.version), "neutral", self))
        if plugin.author:
            title_row.addWidget(Label(f"by {plugin.author}", "caption", self))
        for tag in plugin.tags[:3]:
            title_row.addWidget(Pill(tag, "neutral", self))
        if installed_version is not None:
            title_row.addWidget(Pill(f"已安装 {_format_version(installed_version)}", "success", self))
        if pending_change is not None:
            title_row.addWidget(Pill("待重启生效", "warning", self))
        title_row.addStretch(1)

        desc = Label(plugin.description or "暂无简介", "secondary", self, word_wrap=True)
        repo_line = Label(f"GitHub: {plugin.repository} · 分支: {plugin.default_branch}", "caption", self)

        text_col = QVBoxLayout()
        text_col.setSpacing(4)
        text_col.addLayout(title_row)
        text_col.addWidget(desc)
        text_col.addWidget(repo_line)

        actions = QVBoxLayout()
        actions.setSpacing(6)
        actions.setAlignment(Qt.AlignmentFlag.AlignVCenter)

        action_row = QHBoxLayout()
        action_row.setSpacing(6)

        repo_btn = Button("", "github", "subtle", "small", parent=self)
        repo_btn.setToolTip(f"打开 GitHub 仓库：{plugin.homepage}")
        repo_btn.clicked.connect(lambda: on_open_repo(plugin.homepage))
        action_row.addWidget(repo_btn)

        if pending_change is not None:
            pending_btn = Button("等待重启", "refresh", "secondary", "small", parent=self)
            pending_btn.setEnabled(False)
            action_row.addWidget(pending_btn)
        elif installed_version is None:
            install_btn = Button("一键安装", "download", "primary", "small", parent=self)
            install_btn.setEnabled(not busy)
            install_btn.clicked.connect(lambda: on_install(plugin))
            action_row.addWidget(install_btn)
        else:
            has_newer = bool(
                (update_info and update_info.get("has_update"))
                or (plugin.version and is_newer_version(plugin.version, installed_version))
            )
            if has_newer:
                target_label = (update_info or {}).get("latest_label") or _format_version(plugin.version)
                upd_btn = Button(f"更新 {target_label}", "download", "primary", "small", parent=self)
                upd_btn.setEnabled(not busy)
                upd_btn.clicked.connect(lambda: on_install(plugin))
                action_row.addWidget(upd_btn)
            else:
                branch_btn = Button("拉取最新", "refresh", "secondary", "small", parent=self)
                branch_btn.setToolTip("从 GitHub Release 或分支拉取最新版本")
                branch_btn.setEnabled(not busy)
                branch_btn.clicked.connect(lambda: on_install_branch(plugin))
                action_row.addWidget(branch_btn)

            manage_btn = Button("管理", "gear", "subtle", "small", parent=self)
            manage_btn.setToolTip("跳转到「已安装」查看启动与配置")
            manage_btn.clicked.connect(lambda: on_select_installed(plugin.file_name))
            action_row.addWidget(manage_btn)

        actions.addLayout(action_row)

        layout = QHBoxLayout(self)
        layout.setContentsMargins(16, 14, 16, 14)
        layout.setSpacing(14)
        layout.addWidget(tile, 0, Qt.AlignmentFlag.AlignTop)
        layout.addLayout(text_col, 1)
        layout.addLayout(actions)


# --- add from github dialog ---------------------------------------------------


class AddGitHubPluginDialog(Dialog):
    """Dialog to install or update any plugin by GitHub URL / owner/repo."""

    def __init__(self, default_channel: str = UPDATE_CHANNEL_RELEASE, parent=None):
        super().__init__(parent, "从 GitHub 添加插件", ok_text="下载并安装", cancel_text="取消", width=520)
        self.repo_edit = QLineEdit(self.panel)
        self.repo_edit.setPlaceholderText("owner/repo 或 https://github.com/owner/repo")

        self.channel_combo = ComboBox(parent=self.panel)
        self.channel_combo.addItem("优先 GitHub Release（无 Release 时自动回退分支快照）", userData="auto")
        self.channel_combo.addItem("仅 GitHub Release 资产 (.zip / .okscript)", userData=UPDATE_CHANNEL_RELEASE)
        self.channel_combo.addItem("Git 分支源码快照（免装 git，直接拉取分支）", userData=UPDATE_CHANNEL_BRANCH)
        if default_channel == UPDATE_CHANNEL_BRANCH:
            self.channel_combo.setCurrentIndex(2)

        self.branch_edit = QLineEdit(self.panel)
        self.branch_edit.setPlaceholderText("可选：分支名（留空自动识别默认分支，如 main）")

        self.subdir_edit = QLineEdit(self.panel)
        self.subdir_edit.setPlaceholderText("可选：插件子目录（留空自动定位 manifest.json）")

        self.body.addWidget(Label("GitHub 仓库地址", "strong", self.panel))
        self.body.addWidget(self.repo_edit)
        self.body.addWidget(Label("下载方式", "strong", self.panel))
        self.body.addWidget(self.channel_combo)
        self.body.addWidget(Label("Git 分支（可选）", "secondary", self.panel))
        self.body.addWidget(self.branch_edit)
        self.body.addWidget(Label("仓库内子目录（可选）", "secondary", self.panel))
        self.body.addWidget(self.subdir_edit)

        self.ok_button.setEnabled(False)
        self.repo_edit.textChanged.connect(lambda text: self.ok_button.setEnabled(bool(text.strip())))
        QTimer.singleShot(0, self.repo_edit.setFocus)

    def values(self) -> dict[str, str]:
        return {
            "repository": self.repo_edit.text().strip(),
            "mode": str(self.channel_combo.currentData() or "auto"),
            "branch": self.branch_edit.text().strip(),
            "subdir": self.subdir_edit.text().strip(),
        }


# --- main page ----------------------------------------------------------------


class PluginWorkshopTab(QWidget):
    """Unified Plugin Workshop page registered via `manifest.json` `custom_tabs`."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.name = "插件工坊"
        self.icon = "grid"
        self.setObjectName("PluginWorkshopTab")

        self.config = WorkshopConfig()
        self.sidebar_manager = SidebarManager(self.config, workshop_widget=self)

        self._jobs: dict[_Job, tuple[Any, Any]] = {}
        self._busy = False
        self._disposed = False

        self._installed_rows: dict[str, InstalledPluginRow] = {}
        self._installed_entries: dict[str, dict[str, Any]] = {}
        self._selected_namespace: str | None = None
        self._selected_task = None
        self._embedded_active = False
        self._full_width_mode = False
        self._self_entry: dict[str, Any] | None = None

        self._registry_plugins: list[RegistryPlugin] = []
        self._registry_updated_at = ""
        self._registry_source = "bundled"
        self._registry_loaded_online = False

        self._update_results: dict[str, dict[str, Any]] = {}
        self._update_errors: dict[str, str] = {}
        self._pending: dict[str, dict[str, Any]] = {}

        # Load bundled catalog synchronously so Store view is never empty.
        bundled, updated_at = load_bundled_registry()
        self._registry_plugins = merge_registry_with_custom(bundled, self.config.get("custom_repos", []))
        self._registry_updated_at = updated_at

        self._build_ui()
        theme.install(self)

        # Subscribe to OK-WW runtime signals.
        communicate.task.connect(self._on_task_event)
        communicate.task_list_updated.connect(self.refresh_all)
        communicate.plugin_changes_updated.connect(self.refresh_all)

        self._tick_timer = QTimer(self)
        self._tick_timer.setInterval(1000)
        self._tick_timer.timeout.connect(self._on_tick)
        self._tick_timer.start()

        self.sidebar_manager.install_hook()
        self.refresh_all()
        QTimer.singleShot(0, self.sidebar_manager.sync)
        QTimer.singleShot(800, self._startup_fetch_registry)

    # --- UI construction ------------------------------------------------------

    def _build_ui(self) -> None:
        self._root_layout = root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        # Top bar (hidden during full-width custom-page focus mode)
        self.top_bar = QWidget(self)
        top = QHBoxLayout(self.top_bar)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(12)
        self.title_label = Label("插件工坊", "display", self.top_bar)
        self.view_tabs = TabStrip("pill", self.top_bar)
        self.view_tabs.add_tab("installed", "已安装", 0, "tasks")
        store_count = sum(1 for p in self._registry_plugins if p.file_name != PLUGIN_NAMESPACE)
        self.view_tabs.add_tab("store", "插件商店", store_count, "download")
        self.view_tabs.add_tab("settings", "工坊设置", icon="gear")
        self.view_tabs.current_changed.connect(self._on_view_changed)

        self.status_label = Label("", "caption", self.top_bar)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        self.check_all_btn = Button("检查更新", "refresh", "secondary", "small", parent=self.top_bar)
        self.check_all_btn.clicked.connect(self.check_all_updates)
        self.add_github_btn = Button("GitHub 添加", "github", "secondary", "small", parent=self.top_bar)
        self.add_github_btn.clicked.connect(self.add_from_github)
        self.add_zip_btn = Button("本地 ZIP", "plus", "primary", "small", parent=self.top_bar)
        self.add_zip_btn.clicked.connect(self.add_from_zip)

        top.addWidget(self.title_label)
        top.addWidget(self.view_tabs)
        top.addWidget(self.status_label, 1)
        top.addWidget(self.check_all_btn)
        top.addWidget(self.add_github_btn)
        top.addWidget(self.add_zip_btn)
        root.addWidget(self.top_bar)

        # Restart notice banner (matches native PluginTab)
        self.restart_banner = QFrame(self)
        self.restart_banner.setObjectName("noticeBanner")
        banner_icon = QLabel(self.restart_banner)
        banner_icon.setPixmap(kit_icon("alert").pixmap(QSize(18, 18), self.devicePixelRatioF()))
        self.restart_banner_text = Label(
            "有插件更新或卸载变更等待生效，请重启 OK-WW 后自动应用。",
            "body",
            self.restart_banner,
            word_wrap=True,
        )
        banner_layout = QHBoxLayout(self.restart_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(10)
        banner_layout.addWidget(banner_icon)
        banner_layout.addWidget(self.restart_banner_text, 1)
        self.restart_banner.hide()
        root.addWidget(self.restart_banner)

        # Main stacked views
        self.pages = QStackedWidget(self)
        self.installed_page = self._build_installed_page()
        self.store_page = self._build_store_page()
        self.settings_page = self._build_settings_page()
        self.pages.addWidget(self.installed_page)
        self.pages.addWidget(self.store_page)
        self.pages.addWidget(self.settings_page)
        root.addWidget(self.pages, 1)

    def _build_installed_page(self) -> QWidget:
        page = QWidget(self)
        layout = QHBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(16)

        # Left column: search + plugin list card
        self.left_card = Card(page)
        self.left_card.setFixedWidth(LEFT_COLUMN_WIDTH)
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        self.installed_search = QLineEdit(self.left_card)
        self.installed_search.setPlaceholderText("搜索已装插件或任务...")
        self.installed_search.setClearButtonEnabled(True)
        self.installed_search.textChanged.connect(self._filter_installed_list)
        left_layout.addWidget(self.installed_search)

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

        # Right column: plugin header card + adaptive body (TaskDetail / CustomPage / Empty)
        right_col = QWidget(page)
        right_layout = QVBoxLayout(right_col)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)

        # Header card (compact & clean, adaptive padding for custom-tab pages)
        self.plugin_header_card = Card(right_col)
        self.hdr_layout = hdr = QVBoxLayout(self.plugin_header_card)
        hdr.setContentsMargins(14, 10, 14, 10)
        hdr.setSpacing(6)

        hdr_identity = QHBoxLayout()
        hdr_identity.setSpacing(8)
        self.hdr_back_btn = Button("插件列表", "chevron-left", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_back_btn.setToolTip("恢复显示左侧插件列表")
        self.hdr_back_btn.clicked.connect(lambda: self._set_full_width_mode(False))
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
        self.hdr_open_page_btn.clicked.connect(self._on_open_custom_page)
        self.hdr_open_page_btn.hide()

        self.hdr_expand_btn = Button("展开全宽", "window-maximize", "secondary", "small", parent=self.plugin_header_card)
        self.hdr_expand_btn.setToolTip("隐藏左侧插件列表，让当前页面铺满整个工坊宽度")
        self.hdr_expand_btn.clicked.connect(lambda: self._set_full_width_mode(not self._full_width_mode))
        self.hdr_expand_btn.hide()

        self.hdr_update_btn = Button("检查更新", "refresh", "secondary", "small", parent=self.plugin_header_card)
        self.hdr_update_btn.clicked.connect(self._on_selected_update_clicked)

        self.hdr_pin_btn = Button("收纳到工坊", "panel", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_pin_btn.clicked.connect(self._on_selected_pin_toggled)

        self.hdr_more_btn = Button("更多", "chevron-down", "subtle", "small", parent=self.plugin_header_card)
        self.hdr_more_btn.setToolTip("更新通道、打开目录、卸载插件等更多操作")
        self.hdr_more_btn.clicked.connect(self._show_selected_more_menu)

        for btn in (
            self.hdr_open_page_btn,
            self.hdr_expand_btn,
            self.hdr_update_btn,
            self.hdr_pin_btn,
            self.hdr_more_btn,
        ):
            hdr_actions.addWidget(btn)
        hdr.addLayout(hdr_actions)

        right_layout.addWidget(self.plugin_header_card)

        # Adaptive detail stack
        self.detail_stack = QStackedWidget(right_col)

        # Index 0: Task management view (optional multi-task strip + native TaskDetail)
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

        # Index 1: Custom-tab plugin view (direct full-bleed host — CustomTab already scrolls internally)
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

        # Index 2: Empty / no-plugin placeholder card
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
        self.ov_go_store_btn.clicked.connect(lambda: self.view_tabs.set_current("store"))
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
        return page

    def _build_store_page(self) -> QWidget:
        page = QWidget(self)
        layout = QVBoxLayout(page)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(10)

        self.store_search = QLineEdit(page)
        self.store_search.setPlaceholderText("搜索插件名称、作者、标签或功能简介...")
        self.store_search.setClearButtonEnabled(True)
        self.store_search.textChanged.connect(self._render_store_list)

        self.store_tag_combo = ComboBox(parent=page)
        self.store_tag_combo.setMinimumWidth(130)
        self.store_tag_combo.currentIndexChanged.connect(self._render_store_list)

        self.store_mode_combo = ComboBox(parent=page)
        self.store_mode_combo.addItem("下载方式：优先 Release", userData="auto")
        self.store_mode_combo.addItem("下载方式：Git 分支快照", userData=UPDATE_CHANNEL_BRANCH)
        self.store_mode_combo.addItem("下载方式：仅 Release", userData=UPDATE_CHANNEL_RELEASE)
        if self.config.default_update_channel == UPDATE_CHANNEL_BRANCH:
            self.store_mode_combo.setCurrentIndex(1)

        self.store_refresh_btn = Button("刷新清单", "refresh", "secondary", "small", parent=page)
        self.store_refresh_btn.clicked.connect(lambda: self.refresh_registry(manual=True))

        self.store_source_label = Label("", "caption", page)

        filter_bar.addWidget(self.store_search, 1)
        filter_bar.addWidget(self.store_tag_combo)
        filter_bar.addWidget(self.store_mode_combo)
        filter_bar.addWidget(self.store_refresh_btn)
        filter_bar.addWidget(self.store_source_label)
        layout.addLayout(filter_bar)

        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        contents = QWidget()
        contents.setObjectName("scrollContents")
        self.store_list_layout = QVBoxLayout(contents)
        self.store_list_layout.setContentsMargins(0, 0, 0, 0)
        self.store_list_layout.setSpacing(10)
        self.store_list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        scroll.setWidget(contents)
        layout.addWidget(scroll, 1)
        return page

    def _build_settings_page(self) -> QWidget:
        page = QWidget(self)
        outer = QVBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(page)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

        contents = QWidget()
        contents.setObjectName("scrollContents")
        layout = QVBoxLayout(contents)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)
        layout.setAlignment(Qt.AlignmentFlag.AlignTop)

        # Card 1: Sidebar & Update behavior
        card1 = Card(contents)
        c1 = QVBoxLayout(card1)
        c1.setContentsMargins(20, 18, 20, 18)
        c1.setSpacing(12)
        c1.addWidget(Label("侧边栏与更新策略", "title", card1))

        row_sidebar = QHBoxLayout()
        row_sidebar.addWidget(Label("侧边栏收纳策略", "strong", card1))
        row_sidebar.addStretch(1)
        self.set_sidebar_combo = ComboBox(parent=card1)
        self.set_sidebar_combo.addItem("默认：收纳任务型插件，保留纯页面插件", userData=SIDEBAR_MODE_TASKS_ONLY)
        self.set_sidebar_combo.addItem("全部收纳：侧边栏只保留插件工坊", userData=SIDEBAR_MODE_ALL)
        self.set_sidebar_combo.addItem("不收纳：保留所有插件各自侧边栏入口", userData=SIDEBAR_MODE_NONE)
        row_sidebar.addWidget(self.set_sidebar_combo)
        c1.addLayout(row_sidebar)
        c1.addWidget(
            Label(
                "单个插件仍可在「已安装」顶部栏中独立切换固定/收纳状态。",
                "caption",
                card1,
                word_wrap=True,
            )
        )

        row_channel = QHBoxLayout()
        row_channel.addWidget(Label("默认 Git 更新通道", "strong", card1))
        row_channel.addStretch(1)
        self.set_channel_combo = ComboBox(parent=card1)
        self.set_channel_combo.addItem("GitHub Release（稳定版）", userData=UPDATE_CHANNEL_RELEASE)
        self.set_channel_combo.addItem("Git 分支源码快照（免装 git，跟随最新提交）", userData=UPDATE_CHANNEL_BRANCH)
        row_channel.addWidget(self.set_channel_combo)
        c1.addLayout(row_channel)

        row_auto = QHBoxLayout()
        row_auto.addWidget(Label("启动时自动同步在线插件清单", "strong", card1))
        row_auto.addStretch(1)
        self.set_auto_switch = Switch(parent=card1)
        row_auto.addWidget(self.set_auto_switch)
        c1.addLayout(row_auto)

        layout.addWidget(card1)

        # Card 2: Network & Registry sources
        card2 = Card(contents)
        c2 = QVBoxLayout(card2)
        c2.setContentsMargins(20, 18, 20, 18)
        c2.setSpacing(10)
        c2.addWidget(Label("网络加速与清单源", "title", card2))

        proxy_row = QHBoxLayout()
        proxy_row.setSpacing(8)
        proxy_row.addWidget(Label("GitHub 代理预设", "strong", card2))
        self.set_proxy_preset = ComboBox(parent=card2)
        for label_text, prefix in PROXY_PRESETS:
            self.set_proxy_preset.addItem(label_text, userData=prefix)
        self.set_proxy_preset.addItem("自定义代理前缀", userData="__custom__")
        self.set_proxy_preset.currentIndexChanged.connect(self._on_proxy_preset_changed)
        proxy_row.addWidget(self.set_proxy_preset)
        proxy_row.addStretch(1)
        c2.addLayout(proxy_row)

        self.set_proxy_edit = QLineEdit(card2)
        self.set_proxy_edit.setPlaceholderText("留空直连，或填代理前缀如 https://gh-proxy.org/")
        c2.addWidget(self.set_proxy_edit)

        c2.addWidget(Label("在线插件清单 URL（每行一个，按顺序自动回退）", "strong", card2))
        self.set_registry_urls = QPlainTextEdit(card2)
        self.set_registry_urls.setFixedHeight(96)
        c2.addWidget(self.set_registry_urls)

        btn_row = QHBoxLayout()
        btn_row.setSpacing(8)
        self.set_save_btn = Button("保存并应用设置", "check", "primary", parent=card2)
        self.set_save_btn.clicked.connect(self._save_settings)
        self.set_reset_btn = Button("恢复默认源", "reset", "secondary", parent=card2)
        self.set_reset_btn.clicked.connect(self._reset_registry_urls)
        btn_row.addWidget(self.set_save_btn)
        btn_row.addWidget(self.set_reset_btn)
        btn_row.addStretch(1)
        c2.addLayout(btn_row)

        layout.addWidget(card2)

        # Card 3: About Plugin Workshop & Self-Update
        card3 = Card(contents)
        c3 = QVBoxLayout(card3)
        c3.setContentsMargins(20, 18, 20, 18)
        c3.setSpacing(10)

        about_top = QHBoxLayout()
        about_top.setSpacing(8)
        about_top.addWidget(Label("关于插件工坊", "title", card3))
        self.self_version_pill = Pill("", "neutral", card3)
        about_top.addWidget(self.self_version_pill)
        about_top.addStretch(1)
        c3.addLayout(about_top)

        self.self_status_label = Label("", "secondary", card3, word_wrap=True)
        c3.addWidget(self.self_status_label)

        about_btns = QHBoxLayout()
        about_btns.setSpacing(8)
        self.self_update_btn = Button("检查工坊更新", "refresh", "secondary", "small", parent=card3)
        self.self_update_btn.clicked.connect(self._on_self_update_clicked)
        self.self_repo_btn = Button("GitHub 仓库", "github", "subtle", "small", parent=card3)
        self.self_repo_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl(f"https://github.com/{DEFAULT_WORKSHOP_REPO}"))
        )
        self.self_folder_btn = Button("打开 ok_import 目录", "folder", "subtle", "small", parent=card3)
        self.self_folder_btn.clicked.connect(
            lambda: QDesktopServices.openUrl(QUrl.fromLocalFile(get_ok_import_folder()))
        )
        about_btns.addWidget(self.self_update_btn)
        about_btns.addWidget(self.self_repo_btn)
        about_btns.addWidget(self.self_folder_btn)
        about_btns.addStretch(1)
        c3.addLayout(about_btns)

        layout.addWidget(card3)

        scroll.setWidget(contents)
        outer.addWidget(scroll, 1)
        self._load_settings_into_form()
        return page

    # --- job runner -----------------------------------------------------------

    def _set_busy(self, busy: bool, message: str = "") -> None:
        self._busy = busy
        for btn in (self.check_all_btn, self.add_github_btn, self.add_zip_btn, self.store_refresh_btn):
            btn.setEnabled(not busy)
        if message:
            self.status_label.setText(message)
        elif not busy and self.status_label.text().endswith("…"):
            self.status_label.clear()

    def _start_job(self, operation, on_success, *, on_error=None, busy_text: str = "处理中…") -> None:
        self._set_busy(True, busy_text)
        worker = _Job(operation)
        self._jobs[worker] = (on_success, on_error)
        worker.signals.finished.connect(self._on_job_finished)
        QThreadPool.globalInstance().start(worker)

    @Slot(object, object, object)
    def _on_job_finished(self, worker, result, error) -> None:
        if self._disposed:
            return
        callbacks = self._jobs.pop(worker, None)
        self._set_busy(bool(self._jobs))
        if callbacks is None:
            return
        on_success, on_error = callbacks
        try:
            if error:
                if on_error is not None:
                    on_error(error)
                else:
                    self._toast(str(error), error=True)
                    self.status_label.setText(f"操作失败：{error}")
                return
            if on_success is not None:
                on_success(result)
        except Exception as exc:
            logger.error("ok_plugin_workshop: job callback failed", exc)
            self._toast(str(exc), error=True)
            self.status_label.setText(f"操作失败：{exc}")

    def _toast(self, message: str, *, title: str = "插件工坊", error: bool = False) -> None:
        try:
            show_toast(self.window(), message, title=title, tone="danger" if error else "success")
        except Exception:
            pass

    # --- data & refresh -------------------------------------------------------

    def _registry_by_namespace(self) -> dict[str, RegistryPlugin]:
        return {p.file_name: p for p in self._registry_plugins}

    def _collect_installed_entries(self) -> list[dict[str, Any]]:
        entries = list(scan_import_folders())
        self._pending = pending_plugin_changes()
        known = {e["file_name"] for e in entries}
        for namespace, change in self._pending.items():
            if namespace not in known:
                entries.append({
                    "file_name": namespace,
                    "script_name": change.get("script_name", namespace),
                    "folder": str(Path(get_ok_import_folder()) / namespace),
                    "version": "",
                    "tasks": [],
                    "custom_tabs": [],
                })
        self._self_entry = next((e for e in entries if e["file_name"] == PLUGIN_NAMESPACE), None)
        others = [e for e in entries if e["file_name"] != PLUGIN_NAMESPACE]
        others.sort(key=lambda e: str(e.get("script_name", "")).casefold())
        return others

    def _store_catalog_plugins(self) -> list[RegistryPlugin]:
        return [p for p in self._registry_plugins if p.file_name != PLUGIN_NAMESPACE]

    @Slot()
    def refresh_all(self) -> None:
        if self._disposed:
            return
        entries = self._collect_installed_entries()
        self._installed_entries = {e["file_name"]: e for e in entries}

        # Update top badges & restart banner
        self.view_tabs.set_count("installed", len(entries))
        self.view_tabs.set_count("store", len(self._store_catalog_plugins()))
        has_pending_restart = any(c.get("phase") != "failed" for c in self._pending.values())
        self.restart_banner.setVisible(has_pending_restart)

        self._rebuild_installed_list(entries)
        self._rebuild_store_tags()
        self._render_store_list()
        self._refresh_self_about_card()
        self.sidebar_manager.sync()

    def _rebuild_installed_list(self, entries: list[dict[str, Any]]) -> None:
        while self.installed_list_layout.count() > 1:
            item = self.installed_list_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()
        self._installed_rows.clear()

        manager = og.task_manager
        for entry in entries:
            ns = entry["file_name"]
            loaded = manager.imported_scripts.get(ns, {})
            tasks = [t for t in loaded.get("tasks", ()) if getattr(t, "visible", True)]
            custom_tabs = list(loaded.get("custom_tabs", ())) or list(entry.get("custom_tabs") or ())
            if not custom_tabs:
                custom_tabs = [t for t in tasks if callable(getattr(t, "create_import_page", None))]
            errors = list(loaded.get("errors", ())) + list(loaded.get("tab_errors", {}).values())
            upd = self._update_results.get(ns)
            update_label = upd.get("latest_label", "") if (upd and upd.get("has_update")) else ""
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
                parent=self.installed_scroll.widget(),
            )
            row.picked.connect(self.select_installed_plugin)
            self._installed_rows[ns] = row
            self.installed_list_layout.insertWidget(self.installed_list_layout.count() - 1, row)

        self._filter_installed_list()

        # Maintain or choose initial selection
        selected = self._selected_namespace if self._selected_namespace in self._installed_entries else None
        if selected is None:
            remembered = str(self.config.get("last_selected_plugin") or "")
            if remembered in self._installed_entries:
                selected = remembered
        if selected is None and entries:
            selected = next((e["file_name"] for e in entries if e["file_name"] != PLUGIN_NAMESPACE), entries[0]["file_name"])
        self.select_installed_plugin(selected)

    def _filter_installed_list(self) -> None:
        query = self.installed_search.text().strip().casefold()
        for ns, row in self._installed_rows.items():
            if not query:
                row.setVisible(True)
                continue
            entry = self._installed_entries.get(ns, {})
            haystack = " ".join(
                [ns, str(entry.get("script_name", "")), *(display_name(t) for t in row.tasks)]
            ).casefold()
            row.setVisible(query in haystack)

    def select_installed_plugin(self, namespace: str | None) -> None:
        if self._selected_namespace != namespace:
            self.sidebar_manager.restore_embedded()
            self._embedded_active = False
            if self._selected_namespace in self._installed_rows:
                self._installed_rows[self._selected_namespace].set_selected(False)
            self._selected_namespace = namespace
            if namespace:
                self.config.set("last_selected_plugin", namespace)
        if namespace in self._installed_rows:
            self._installed_rows[namespace].set_selected(True)
        self._render_selected_detail()

    def _resolve_repo_for_namespace(self, namespace: str, folder: str) -> tuple[str, str, str]:
        """Return ``(repository, default_branch, subdir)`` from local source or registry."""
        source = read_local_plugin_source(folder)
        reg = self._registry_by_namespace().get(namespace)
        if source is not None:
            repo = source["repository"]
            branch = str(source.get("branch") or (reg.default_branch if reg else "main"))
            subdir = str(source.get("subdir") or (reg.subdir if reg else ""))
            return repo, branch, subdir
        if reg is not None:
            return reg.repository, reg.default_branch, reg.subdir
        if namespace == PLUGIN_NAMESPACE:
            return DEFAULT_WORKSHOP_REPO, "main", PLUGIN_NAMESPACE
        return "", "main", ""

    def _render_selected_detail(self) -> None:
        ns = self._selected_namespace
        if not ns or ns not in self._installed_entries:
            self.plugin_header_card.hide()
            self.detail_stack.setCurrentIndex(2)
            self.overview_title.setText("尚未安装其他插件")
            self.overview_body.setText("切换到「插件商店」即可一键下载安装插件，或点击右上角从 GitHub / 本地 ZIP 导入。")
            return

        self.plugin_header_card.show()
        entry = self._installed_entries[ns]
        folder = entry["folder"]
        manifest = _plugin_manifest_meta(folder)
        loaded = og.task_manager.imported_scripts.get(ns, {})
        tasks = [t for t in loaded.get("tasks", ()) if getattr(t, "visible", True)]
        custom_tabs = list(loaded.get("custom_tabs", ())) or list(entry.get("custom_tabs") or ())
        if not custom_tabs:
            custom_tabs = [t for t in tasks if callable(getattr(t, "create_import_page", None))]
        source = read_local_plugin_source(folder)
        reg = self._registry_by_namespace().get(ns)
        repo, _branch, _subdir = self._resolve_repo_for_namespace(ns, folder)
        pending = self._pending.get(ns)
        upd = self._update_results.get(ns)
        upd_err = self._update_errors.get(ns)

        self.hdr_title.setText(entry.get("script_name", ns))
        version = entry.get("version") or manifest.get("version") or ""
        if version:
            self.hdr_version.setText(_format_version(version))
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

        is_custom_only = bool(custom_tabs) and not tasks
        desc = str(manifest.get("description") or (reg.description if reg else "") or "").strip()
        self.hdr_title.setToolTip(desc)
        # Keep custom-tab header compact so embedded pages get maximum vertical height
        self.hdr_desc.setText(desc)
        self.hdr_desc.setVisible(bool(desc) and not is_custom_only)
        if is_custom_only:
            self.hdr_layout.setContentsMargins(12, 8, 12, 8)
            self.hdr_layout.setSpacing(6)
        else:
            self.hdr_layout.setContentsMargins(16, 12, 16, 12)
            self.hdr_layout.setSpacing(8)

        # Notices: errors > pending > update check error
        errors = list(loaded.get("errors", ())) + list(loaded.get("tab_errors", {}).values())
        if errors:
            self.hdr_notice.setText("加载错误：" + "；".join(errors))
            set_style_property(self.hdr_notice, "tone", "danger")
            self.hdr_notice.show()
        elif pending is not None:
            msg, tone = _pending_change_text(pending)
            self.hdr_notice.setText(msg)
            set_style_property(self.hdr_notice, "tone", tone)
            self.hdr_notice.show()
        elif upd_err:
            self.hdr_notice.setText(f"更新检查失败：{upd_err}")
            set_style_property(self.hdr_notice, "tone", "warning")
            self.hdr_notice.show()
        else:
            self.hdr_notice.hide()

        # Resolve effective update channel for tooltip/menu display
        channel = self._effective_channel(ns, source)

        # Update button
        if pending is not None:
            locked = pending.get("phase") not in ("pending", "failed")
            self.hdr_update_btn.setText("取消待生效变更")
            self.hdr_update_btn.set_icon("x")
            self.hdr_update_btn.set_variant("secondary")
            self.hdr_update_btn.setEnabled(not self._busy and not locked)
            self.hdr_update_btn.show()
        elif repo:
            ch_label = "Git 分支" if channel == UPDATE_CHANNEL_BRANCH else "Release"
            if upd and upd.get("has_update"):
                self.hdr_update_btn.setText(f"更新 {upd.get('latest_label', '')}")
                self.hdr_update_btn.set_icon("download")
                self.hdr_update_btn.set_variant("primary")
            else:
                self.hdr_update_btn.setText("检查更新")
                self.hdr_update_btn.set_icon("refresh")
                self.hdr_update_btn.set_variant("secondary")
            self.hdr_update_btn.setToolTip(f"当前更新通道：{ch_label}（可在「更多」菜单切换）")
            self.hdr_update_btn.setEnabled(not self._busy)
            self.hdr_update_btn.show()
        else:
            self.hdr_update_btn.hide()

        # Sidebar pin/fold toggle
        folded = self.sidebar_manager.is_folded(ns)
        self.hdr_pin_btn.setText("固定侧边栏" if folded else "收纳到工坊")
        self.hdr_pin_btn.setToolTip(
            "当前已收纳进插件工坊；点击可恢复独立的左侧边栏入口"
            if folded
            else "当前在左侧边栏独立显示；点击可收纳到插件工坊内"
        )
        # Keep bar airy on custom-tab plugins (pin toggle is also inside 更多 menu)
        self.hdr_pin_btn.setVisible(not is_custom_only)
        self.hdr_expand_btn.setVisible(is_custom_only)
        self.hdr_open_page_btn.setVisible(is_custom_only)
        self.hdr_more_btn.setEnabled(not self._busy)
        if not is_custom_only and self._full_width_mode:
            self._set_full_width_mode(False)

        # Body view
        if tasks:
            self.detail_stack.setCurrentIndex(0)
            self._show_plugin_tasks(tasks)
        elif custom_tabs:
            self.detail_stack.setCurrentIndex(1)
            self._mount_custom_page(ns)
        else:
            self.detail_stack.setCurrentIndex(2)
            self.overview_title.setText(entry.get("script_name", ns))
            self.overview_body.setText("该插件未声明可见任务或自定义页面。请检查插件日志或点击上方打开插件目录。")

    def _show_plugin_tasks(self, tasks: list[Any]) -> None:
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
        try:
            idx = int(key)
            tasks = getattr(self, "_current_plugin_tasks", [])
            if 0 <= idx < len(tasks):
                self._select_plugin_task(tasks[idx])
        except ValueError:
            pass

    def _select_plugin_task(self, task) -> None:
        self._selected_task = task
        self.task_detail.show_task(task, _is_trigger_task(task) if task is not None else False)

    def _mount_custom_page(self, namespace: str) -> None:
        """Auto-embed a custom-tab plugin directly into the right pane with zero dead space."""
        widget = self.sidebar_manager.embed_custom_page(namespace, self.embed_host_layout)
        self._embedded_active = widget is not None
        self.custom_fallback_bar.setVisible(not self._embedded_active)
        self.embed_host.setVisible(self._embedded_active)

    def _set_full_width_mode(self, enabled: bool) -> None:
        self._full_width_mode = bool(enabled)
        self.left_card.setVisible(not self._full_width_mode)
        self.top_bar.setVisible(not self._full_width_mode)
        self.hdr_back_btn.setVisible(self._full_width_mode)
        self.hdr_expand_btn.setText("恢复分栏" if self._full_width_mode else "展开全宽")
        self.hdr_expand_btn.set_icon("window-restore" if self._full_width_mode else "window-maximize")
        if self._full_width_mode:
            self._root_layout.setContentsMargins(12, 10, 12, 10)
            self._root_layout.setSpacing(8)
        else:
            self._root_layout.setContentsMargins(20, 18, 20, 16)
            self._root_layout.setSpacing(12)

    def _refresh_self_about_card(self) -> None:
        entry = self._self_entry or {}
        version = str(entry.get("version") or _plugin_manifest_meta(Path(__file__).resolve().parent).get("version") or "")
        self.self_version_pill.setText(_format_version(version) or "v1.0.0")
        pending = self._pending.get(PLUGIN_NAMESPACE)
        upd = self._update_results.get(PLUGIN_NAMESPACE)
        upd_err = self._update_errors.get(PLUGIN_NAMESPACE)
        if pending is not None:
            msg, _tone = _pending_change_text(pending)
            self.self_status_label.setText(msg)
            locked = pending.get("phase") not in ("pending", "failed")
            self.self_update_btn.setText("取消待生效更新")
            self.self_update_btn.set_icon("x")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._busy and not locked)
        elif upd and upd.get("has_update"):
            label = upd.get("latest_label", "")
            self.self_status_label.setText(f"发现插件工坊新版本：{label}（下载后重启 OK-WW 生效）")
            self.self_update_btn.setText(f"更新工坊到 {label}")
            self.self_update_btn.set_icon("download")
            self.self_update_btn.set_variant("primary")
            self.self_update_btn.setEnabled(not self._busy)
        elif upd_err:
            self.self_status_label.setText(f"工坊更新检查失败：{upd_err}")
            self.self_update_btn.setText("重试检查更新")
            self.self_update_btn.set_icon("refresh")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._busy)
        else:
            self.self_status_label.setText(
                f"当前管理 {len(self._installed_entries)} 个已安装插件 · 仓库：{DEFAULT_WORKSHOP_REPO}"
            )
            self.self_update_btn.setText("检查工坊更新")
            self.self_update_btn.set_icon("refresh")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._busy)

    def _on_self_update_clicked(self) -> None:
        if self._busy:
            return
        if PLUGIN_NAMESPACE in self._pending:
            try:
                cancel_pending_plugin_change(PLUGIN_NAMESPACE)
                self._toast("已取消待生效的工坊更新")
                self.refresh_all()
            except Exception as error:
                self._toast(f"取消失败：{error}", error=True)
            return
        folder = str((self._self_entry or {}).get("folder") or Path(__file__).resolve().parent)
        entry = self._self_entry or {
            "file_name": PLUGIN_NAMESPACE,
            "script_name": "插件工坊",
            "folder": folder,
            "version": str(_plugin_manifest_meta(folder).get("version") or ""),
        }
        repo, branch, subdir = self._resolve_repo_for_namespace(PLUGIN_NAMESPACE, folder)
        channel = self.config.plugin_channel(PLUGIN_NAMESPACE)
        upd = self._update_results.get(PLUGIN_NAMESPACE)
        if upd and upd.get("has_update") and upd.get("channel") == channel:
            self._apply_detected_update(PLUGIN_NAMESPACE, repo, branch, subdir, upd)
        else:
            self._check_single_update(PLUGIN_NAMESPACE, entry, repo, branch, channel)

    # --- installed actions ----------------------------------------------------

    def _on_view_changed(self, key: str) -> None:
        index_map = {"installed": 0, "store": 1, "settings": 2}
        if key != "installed":
            if self._embedded_active:
                self.sidebar_manager.restore_embedded()
                self._embedded_active = False
            if self._full_width_mode:
                self._set_full_width_mode(False)
        else:
            # Re-mount custom page when returning to Installed view
            ns = self._selected_namespace
            if ns and ns in self._installed_entries and self.detail_stack.currentIndex() == 1:
                self._mount_custom_page(ns)
        self.pages.setCurrentIndex(index_map.get(key, 0))
        if key == "settings":
            self._load_settings_into_form()
            self._refresh_self_about_card()

    def _on_open_custom_page(self) -> None:
        if not self._selected_namespace:
            return
        self._embedded_active = False
        if self._full_width_mode:
            self._set_full_width_mode(False)
        if not self.sidebar_manager.open_plugin_page(self._selected_namespace):
            self._toast("未找到可打开的插件页面", error=True)

    def _effective_channel(self, ns: str, source: dict[str, Any] | None = None) -> str:
        channel = self.config.plugin_channel(ns)
        if source and source.get("mode") in (UPDATE_CHANNEL_RELEASE, UPDATE_CHANNEL_BRANCH):
            if ns not in self.config.get("plugin_channels", {}):
                return str(source["mode"])
        return channel

    def _set_selected_channel(self, channel: str) -> None:
        ns = self._selected_namespace
        if not ns:
            return
        self.config.set_plugin_channel(ns, channel)
        self._update_results.pop(ns, None)
        self._update_errors.pop(ns, None)
        self._render_selected_detail()
        self._toast(f"已切换更新通道为：{'Git 分支快照' if channel == UPDATE_CHANNEL_BRANCH else 'GitHub Release'}")

    def _show_selected_more_menu(self) -> None:
        ns = self._selected_namespace
        if not ns or ns not in self._installed_entries:
            return
        entry = self._installed_entries[ns]
        folder = entry["folder"]
        source = read_local_plugin_source(folder)
        repo, _branch, _subdir = self._resolve_repo_for_namespace(ns, folder)
        pending = self._pending.get(ns)
        folded = self.sidebar_manager.is_folded(ns)

        menu = QMenu(self.hdr_more_btn)

        # Sidebar pin/fold action
        pin_action = menu.addAction("固定到左侧边栏" if folded else "收纳到插件工坊")
        pin_action.triggered.connect(self._on_selected_pin_toggled)

        # Update channel switcher
        if repo and pending is None:
            menu.addSeparator()
            current_channel = self._effective_channel(ns, source)
            rel_act = menu.addAction("更新通道：GitHub Release")
            rel_act.setCheckable(True)
            rel_act.setChecked(current_channel == UPDATE_CHANNEL_RELEASE)
            rel_act.triggered.connect(lambda: self._set_selected_channel(UPDATE_CHANNEL_RELEASE))

            br_act = menu.addAction("更新通道：Git 分支快照")
            br_act.setCheckable(True)
            br_act.setChecked(current_channel == UPDATE_CHANNEL_BRANCH)
            br_act.triggered.connect(lambda: self._set_selected_channel(UPDATE_CHANNEL_BRANCH))

        menu.addSeparator()
        folder_act = menu.addAction("打开插件目录")
        folder_act.triggered.connect(self._on_selected_open_folder)
        if repo:
            repo_act = menu.addAction(f"打开 GitHub ({repo})")
            repo_act.triggered.connect(lambda: QDesktopServices.openUrl(QUrl(f"https://github.com/{repo}")))

        if pending is None:
            menu.addSeparator()
            del_act = menu.addAction("卸载插件")
            del_act.triggered.connect(self._on_selected_delete_clicked)

        menu.exec(self.hdr_more_btn.mapToGlobal(self.hdr_more_btn.rect().bottomLeft()))

    def _on_selected_pin_toggled(self) -> None:
        ns = self._selected_namespace
        if not ns or ns == PLUGIN_NAMESPACE:
            return
        currently_folded = self.sidebar_manager.is_folded(ns)
        new_state = "pinned" if currently_folded else "folded"
        self.config.set_sidebar_override(ns, new_state)
        self.sidebar_manager.sync()
        self.refresh_all()
        self._toast("已恢复独立侧边栏入口" if new_state == "pinned" else "已收纳到插件工坊内")

    def _on_selected_open_folder(self) -> None:
        ns = self._selected_namespace
        if not ns or ns not in self._installed_entries:
            return
        folder = self._installed_entries[ns]["folder"]
        if os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _on_selected_delete_clicked(self) -> None:
        ns = self._selected_namespace
        if not ns or ns == PLUGIN_NAMESPACE or ns not in self._installed_entries or self._busy:
            return
        entry = self._installed_entries[ns]
        if not confirm(
            self,
            "卸载插件",
            f"确认卸载插件「{entry.get('script_name', ns)}」？卸载会在重启 OK-WW 后生效。",
            ok_text="确认卸载",
            danger=True,
        ):
            return
        try:
            og.task_manager.delete_imported_script(ns)
            self._toast(f"已计划卸载「{entry.get('script_name', ns)}」，重启 OK-WW 后生效")
            self.refresh_all()
        except Exception as error:
            self._toast(f"卸载失败：{error}", error=True)

    def _on_selected_update_clicked(self) -> None:
        ns = self._selected_namespace
        if not ns or ns not in self._installed_entries or self._busy:
            return
        if ns in self._pending:
            try:
                cancel_pending_plugin_change(ns)
                self._toast("已取消待生效的插件变更")
                self.refresh_all()
            except Exception as error:
                self._toast(f"取消失败：{error}", error=True)
            return

        entry = self._installed_entries[ns]
        repo, branch, subdir = self._resolve_repo_for_namespace(ns, entry["folder"])
        if not repo:
            self._toast("该插件未关联 GitHub 仓库", error=True)
            return
        channel = self._effective_channel(ns, read_local_plugin_source(entry["folder"]))
        upd = self._update_results.get(ns)
        if upd and upd.get("has_update") and upd.get("channel") == channel:
            self._apply_detected_update(ns, repo, branch, subdir, upd)
        else:
            self._check_single_update(ns, entry, repo, branch, channel)

    def _check_single_update(self, ns: str, entry: dict[str, Any], repo: str, branch: str, channel: str) -> None:
        source = read_local_plugin_source(entry["folder"])
        installed_ver = str(entry.get("version") or "")

        def op():
            return check_plugin_update(
                repository=repo,
                installed_version=installed_ver,
                installed_source=source,
                channel=channel,
                default_branch=branch,
            )

        def done(info: dict[str, Any]):
            self._update_errors.pop(ns, None)
            self._update_results[ns] = info
            if info.get("has_update"):
                self._toast(f"发现新版本：{entry.get('script_name', ns)} → {info.get('latest_label', '')}")
            else:
                self._toast(f"{entry.get('script_name', ns)} 已是最新版本")
            self.refresh_all()

        def failed(err: str):
            self._update_errors[ns] = err
            self._toast(f"检查更新失败：{err}", error=True)
            self.refresh_all()

        self._start_job(op, done, on_error=failed, busy_text=f"正在检查 {entry.get('script_name', ns)} 更新…")

    def _apply_detected_update(self, ns: str, repo: str, branch: str, subdir: str, info: dict[str, Any]) -> None:
        proxy = self.config.github_proxy

        def op():
            if info.get("channel") == UPDATE_CHANNEL_BRANCH:
                prepared = download_branch_archive(
                    repo,
                    branch=branch,
                    subdir=subdir,
                    expected_file_name=ns,
                    proxy_prefix=proxy,
                    commit_info=info.get("commit"),
                )
            else:
                asset = info.get("asset")
                if not asset:
                    raise ValueError("缺少可下载的 Release 资产")
                prepared = download_release_archive(
                    asset,
                    proxy_prefix=proxy,
                    expected_subdir=subdir,
                    expected_file_name=ns,
                )
            if prepared.manifest.get("file_name") != ns:
                prepared.close()
                raise ValueError(f"下载的压缩包插件标识不匹配：{prepared.manifest.get('file_name')}")
            return stage_prepared_archive(prepared)

        def done(result: dict[str, Any]):
            finalize_installed_plugin(result)
            self._update_results.pop(ns, None)
            self._update_errors.pop(ns, None)
            if result.get("restart_required"):
                self._toast("更新已下载并暂存，重启 OK-WW 后生效")
            else:
                self._toast("插件已安装并立即加载")
            self.refresh_all()

        self._start_job(op, done, busy_text=f"正在下载更新 {info.get('latest_label', '')}…")

    def check_all_updates(self) -> None:
        if self._busy:
            return
        targets: list[tuple[str, dict[str, Any], str, str, str]] = []
        for ns, entry in self._installed_entries.items():
            if ns in self._pending:
                continue
            repo, branch, _subdir = self._resolve_repo_for_namespace(ns, entry["folder"])
            if repo:
                channel = self.config.plugin_channel(ns)
                targets.append((ns, entry, repo, branch, channel))
        if not targets:
            self._toast("当前没有关联 GitHub 仓库的已安装插件")
            return

        def op():
            results = {}
            errors = {}
            for ns, entry, repo, branch, channel in targets:
                try:
                    source = read_local_plugin_source(entry["folder"])
                    results[ns] = check_plugin_update(
                        repository=repo,
                        installed_version=str(entry.get("version") or ""),
                        installed_source=source,
                        channel=channel,
                        default_branch=branch,
                    )
                except Exception as error:
                    errors[ns] = str(error)
            return results, errors

        def done(payload):
            results, errors = payload
            for ns, info in results.items():
                self._update_results[ns] = info
                self._update_errors.pop(ns, None)
            for ns, err in errors.items():
                self._update_errors[ns] = err
            available = sum(1 for info in results.values() if info.get("has_update"))
            if available:
                self._toast(f"检查完成：发现 {available} 个插件有可用更新")
            elif errors:
                self._toast(f"检查完成：{len(errors)} 个插件检查失败", error=True)
            else:
                self._toast("全部插件均为最新版本")
            self.refresh_all()

        self._start_job(op, done, busy_text=f"正在检查 {len(targets)} 个插件更新…")

    # --- store actions --------------------------------------------------------

    def _startup_fetch_registry(self) -> None:
        if not self._disposed and self.config.get("auto_check_updates", True):
            self.refresh_registry(manual=False)

    def refresh_registry(self, *, manual: bool = False) -> None:
        if self._busy:
            return
        urls = list(self.config.get("registry_urls") or DEFAULT_REGISTRY_URLS)
        proxy = self.config.github_proxy

        def op():
            return fetch_online_registry(urls, proxy_prefix=proxy)

        def done(payload):
            plugins, updated_at, source_label = payload
            self._registry_plugins = merge_registry_with_custom(plugins, self.config.get("custom_repos", []))
            self._registry_updated_at = updated_at
            self._registry_source = source_label
            self._registry_loaded_online = source_label != "bundled"
            catalog = self._store_catalog_plugins()
            self.view_tabs.set_count("store", len(catalog))
            self._rebuild_store_tags()
            self._render_store_list()
            if manual:
                if self._registry_loaded_online:
                    self._toast(f"已刷新在线清单（共 {len(catalog)} 个插件）")
                else:
                    self._toast("在线清单暂不可达，已使用内置离线清单", error=True)

        def failed(err: str):
            if manual:
                self._toast(f"刷新清单失败：{err}", error=True)

        self._start_job(
            op,
            done,
            on_error=failed,
            busy_text="正在拉取在线插件清单…" if manual else "",
        )

    def _rebuild_store_tags(self) -> None:
        current = self.store_tag_combo.currentData() or ""
        tags = sorted({tag for plugin in self._store_catalog_plugins() for tag in plugin.tags})
        self.store_tag_combo.blockSignals(True)
        self.store_tag_combo.clear()
        self.store_tag_combo.addItem("全部标签", userData="")
        for tag in tags:
            self.store_tag_combo.addItem(tag, userData=tag)
        idx = self.store_tag_combo.findData(current)
        self.store_tag_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.store_tag_combo.blockSignals(False)

    def _render_store_list(self) -> None:
        while self.store_list_layout.count():
            item = self.store_list_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()

        src_text = "在线清单" if self._registry_loaded_online else "内置离线清单"
        if self._registry_updated_at:
            src_text += f" · {self._registry_updated_at}"
        self.store_source_label.setText(src_text)

        query = self.store_search.text().strip().casefold()
        selected_tag = str(self.store_tag_combo.currentData() or "")

        shown = 0
        for plugin in self._store_catalog_plugins():
            if selected_tag and selected_tag not in plugin.tags:
                continue
            if query:
                haystack = " ".join([
                    plugin.file_name,
                    plugin.script_name,
                    plugin.author,
                    plugin.description,
                    plugin.repository,
                    *plugin.tags,
                ]).casefold()
                if query not in haystack:
                    continue
            installed_entry = self._installed_entries.get(plugin.file_name)
            installed_ver = installed_entry.get("version", "") if installed_entry is not None else None
            card = StorePluginCard(
                plugin,
                installed_version=installed_ver,
                pending_change=self._pending.get(plugin.file_name),
                update_info=self._update_results.get(plugin.file_name),
                busy=self._busy,
                on_install=self._install_catalog_plugin,
                on_install_branch=lambda p: self._install_catalog_plugin(p, force_mode=UPDATE_CHANNEL_BRANCH),
                on_open_repo=lambda url: QDesktopServices.openUrl(QUrl(url)),
                on_select_installed=self._jump_to_installed,
                parent=self.store_page,
            )
            self.store_list_layout.addWidget(card)
            shown += 1

        if shown == 0:
            empty = Card(self.store_page, look="inset")
            el = QVBoxLayout(empty)
            el.setContentsMargins(24, 32, 24, 32)
            lbl = Label("没有匹配的插件，可尝试清空筛选或点击右上角「GitHub 添加」。", "secondary", empty)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            el.addWidget(lbl)
            self.store_list_layout.addWidget(empty)

    def _jump_to_installed(self, namespace: str) -> None:
        self.view_tabs.set_current("installed")
        self.select_installed_plugin(namespace)

    def _install_catalog_plugin(self, plugin: RegistryPlugin, *, force_mode: str | None = None) -> None:
        if self._busy:
            return
        mode = force_mode or str(self.store_mode_combo.currentData() or "auto")
        self._install_from_github_spec(
            repository=plugin.repository,
            mode=mode,
            branch=plugin.default_branch,
            subdir=plugin.subdir,
            expected_file_name=plugin.file_name,
            display_label=plugin.script_name,
        )

    def _install_from_github_spec(
        self,
        *,
        repository: str,
        mode: str = "auto",
        branch: str = "",
        subdir: str = "",
        expected_file_name: str = "",
        display_label: str = "",
    ) -> None:
        proxy = self.config.github_proxy
        label = display_label or repository

        def op():
            owner, repo, parsed_branch = parse_github_repo(repository)
            repo_slug = f"{owner}/{repo}"
            target_branch = branch or parsed_branch or ""

            prepared = None
            if mode in ("auto", UPDATE_CHANNEL_RELEASE):
                try:
                    assets = fetch_latest_release_assets(repo_slug)
                    prepared = download_release_archive(
                        assets[0],
                        proxy_prefix=proxy,
                        expected_subdir=subdir,
                        expected_file_name=expected_file_name,
                    )
                except Exception:
                    if mode == UPDATE_CHANNEL_RELEASE:
                        raise
            if prepared is None:
                prepared = download_branch_archive(
                    repo_slug,
                    branch=target_branch or None,
                    subdir=subdir,
                    expected_file_name=expected_file_name,
                    proxy_prefix=proxy,
                )
            if expected_file_name and prepared.manifest.get("file_name") != expected_file_name:
                prepared.close()
                raise ValueError(f"下载的插件标识为 {prepared.manifest.get('file_name')}，与预期 {expected_file_name} 不符")
            return stage_prepared_archive(prepared)

        def done(result: dict[str, Any]):
            finalize_installed_plugin(result)
            ns = result.get("namespace", "")
            self._update_results.pop(ns, None)
            self._update_errors.pop(ns, None)
            if result.get("restart_required"):
                self._toast(f"「{label}」更新已下载并暂存，重启 OK-WW 后生效")
            else:
                self._toast(f"「{label}」安装成功并已立即加载")
            self.refresh_all()
            if ns and ns in self._installed_entries and not result.get("restart_required"):
                self._jump_to_installed(ns)

        self._start_job(op, done, busy_text=f"正在下载并安装 {label}…")

    def add_from_github(self) -> None:
        if self._busy:
            return
        dialog = AddGitHubPluginDialog(self.config.default_update_channel, self)
        try:
            if not dialog.exec():
                return
            vals = dialog.values()
        finally:
            dialog.deleteLater()
        if not vals["repository"]:
            return
        self._install_from_github_spec(
            repository=vals["repository"],
            mode=vals["mode"],
            branch=vals["branch"],
            subdir=vals["subdir"],
        )

    def add_from_zip(self) -> None:
        if self._busy:
            return
        path, _ = QFileDialog.getOpenFileName(
            self.window(),
            "导入本地插件压缩包",
            "",
            "OK 插件包 (*.zip *.okscript)",
        )
        if not path:
            return

        def op():
            prepared = prepare_local_archive(path)
            return stage_prepared_archive(prepared)

        def done(result: dict[str, Any]):
            finalize_installed_plugin(result)
            ns = result.get("namespace", "")
            if result.get("restart_required"):
                self._toast("本地更新包已暂存，重启 OK-WW 后生效")
            else:
                self._toast("本地插件已导入并立即加载")
            self.refresh_all()
            if ns and ns in self._installed_entries and not result.get("restart_required"):
                self._jump_to_installed(ns)

        self._start_job(op, done, busy_text="正在解析并导入本地插件包…")

    # --- settings actions -----------------------------------------------------

    def _load_settings_into_form(self) -> None:
        idx = self.set_sidebar_combo.findData(self.config.sidebar_mode)
        self.set_sidebar_combo.setCurrentIndex(idx if idx >= 0 else 0)

        c_idx = self.set_channel_combo.findData(self.config.default_update_channel)
        self.set_channel_combo.setCurrentIndex(c_idx if c_idx >= 0 else 0)

        self.set_auto_switch.setChecked(bool(self.config.get("auto_check_updates", True)))

        proxy = self.config.github_proxy
        preset_idx = self.set_proxy_preset.findData(proxy)
        self.set_proxy_preset.blockSignals(True)
        if preset_idx >= 0:
            self.set_proxy_preset.setCurrentIndex(preset_idx)
        else:
            self.set_proxy_preset.setCurrentIndex(self.set_proxy_preset.count() - 1)
        self.set_proxy_preset.blockSignals(False)
        self.set_proxy_edit.setText(proxy)

        urls = self.config.get("registry_urls") or DEFAULT_REGISTRY_URLS
        self.set_registry_urls.setPlainText("\n".join(urls))

    def _on_proxy_preset_changed(self) -> None:
        data = self.set_proxy_preset.currentData()
        if data != "__custom__":
            self.set_proxy_edit.setText(str(data or ""))

    def _reset_registry_urls(self) -> None:
        self.set_registry_urls.setPlainText("\n".join(DEFAULT_REGISTRY_URLS))

    def _save_settings(self) -> None:
        sidebar_mode = str(self.set_sidebar_combo.currentData() or SIDEBAR_MODE_TASKS_ONLY)
        channel = str(self.set_channel_combo.currentData() or UPDATE_CHANNEL_RELEASE)
        proxy = self.set_proxy_edit.text().strip()
        raw_urls = [line.strip() for line in self.set_registry_urls.toPlainText().splitlines() if line.strip()]
        if not raw_urls:
            raw_urls = list(DEFAULT_REGISTRY_URLS)

        self.config.set("sidebar_mode", sidebar_mode, save=False)
        self.config.set("default_update_channel", channel, save=False)
        self.config.set("github_proxy", proxy, save=False)
        self.config.set("registry_urls", raw_urls, save=False)
        self.config.set("auto_check_updates", bool(self.set_auto_switch.isChecked()), save=True)

        self.sidebar_manager.sync()
        self.refresh_all()
        self._toast("设置已保存并立即生效")

    # --- runtime updates & lifecycle ------------------------------------------

    def _on_task_event(self, task=None) -> None:
        if self._disposed:
            return
        for row in self._installed_rows.values():
            if task is None or task in row.tasks:
                row.refresh_runtime()
        self.task_detail.refresh()

    def _on_tick(self) -> None:
        if self._disposed or not self.isVisible():
            return
        for row in self._installed_rows.values():
            row.refresh_runtime()
        self.task_detail.refresh()

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if (
            not self._disposed
            and self.pages.currentIndex() == 0
            and self.detail_stack.currentIndex() == 1
            and self._selected_namespace
            and self.sidebar_manager._embedded_widget is None
        ):
            self._mount_custom_page(self._selected_namespace)
        self._on_tick()

    def dispose(self) -> None:
        if self._disposed:
            return
        self._disposed = True
        self._tick_timer.stop()
        for signal, slot in (
            (communicate.task, self._on_task_event),
            (communicate.task_list_updated, self.refresh_all),
            (communicate.plugin_changes_updated, self.refresh_all),
        ):
            try:
                signal.disconnect(slot)
            except Exception:
                pass
        self.sidebar_manager.restore_all()
