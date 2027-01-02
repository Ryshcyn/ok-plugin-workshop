"""Online Plugin Store view: catalog search, tag filtering, custom-repo badges, and 1-click installs."""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.tasks.tasks_page import monogram

from ..git_sources import is_newer_version
from ..registry import RegistryPlugin
from ..ui_helpers import format_version
from ..workshop_config import UPDATE_CHANNEL_BRANCH, UPDATE_CHANNEL_RELEASE


class StorePluginCard(Card):
    """One catalog entry card inside the Plugin Store view."""

    def __init__(
        self,
        plugin: RegistryPlugin,
        *,
        installed_version: str | None,
        pending_change: dict[str, Any] | None,
        update_info: dict[str, Any] | None,
        write_busy: bool,
        on_install: Callable[[RegistryPlugin], None],
        on_pull_latest: Callable[[RegistryPlugin], None],
        on_open_repo: Callable[[str], None],
        on_select_installed: Callable[[str], None],
        on_view_notes: Callable[[RegistryPlugin], None] | None = None,
        on_remove_custom: Callable[[RegistryPlugin], None] | None = None,
        parent: QWidget | None = None,
    ):
        """Construct a catalog card for ``plugin``."""
        super().__init__(parent)
        tile = QLabel(monogram(plugin.script_name), self)
        tile.setObjectName("taskTile")
        tile.setFixedSize(42, 42)
        tile.setAlignment(Qt.AlignmentFlag.AlignCenter)

        title_row = QHBoxLayout()
        title_row.setSpacing(8)
        title_row.addWidget(Label(plugin.script_name, "strong", self))
        if plugin.version:
            title_row.addWidget(Pill(format_version(plugin.version), "neutral", self))
        if plugin.author:
            title_row.addWidget(Label(f"by {plugin.author}", "caption", self))
        if plugin.is_custom:
            title_row.addWidget(Pill("自定义源", "accent", self))
        for tag in plugin.tags[:3]:
            title_row.addWidget(Pill(tag, "neutral", self))
        if installed_version is not None:
            title_row.addWidget(Pill(f"已安装 {format_version(installed_version)}", "success", self))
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

        if update_info and (update_info.get("release_notes") or update_info.get("html_url")) and on_view_notes is not None:
            notes_btn = Button("", "info", "subtle", "small", parent=self)
            notes_btn.setToolTip("查看最新版本更新日志")
            notes_btn.clicked.connect(lambda: on_view_notes(plugin))
            action_row.addWidget(notes_btn)

        if plugin.is_custom and on_remove_custom is not None:
            remove_btn = Button("", "trash", "subtle", "small", parent=self)
            remove_btn.setToolTip("从商店自定义列表中移除（不会卸载已装插件）")
            remove_btn.clicked.connect(lambda: on_remove_custom(plugin))
            action_row.addWidget(remove_btn)

        if pending_change is not None:
            pending_btn = Button("等待重启", "refresh", "secondary", "small", parent=self)
            pending_btn.setEnabled(False)
            action_row.addWidget(pending_btn)
        elif installed_version is None:
            install_btn = Button("一键安装", "download", "primary", "small", parent=self)
            install_btn.setEnabled(not write_busy)
            install_btn.clicked.connect(lambda: on_install(plugin))
            action_row.addWidget(install_btn)
        else:
            has_newer = bool(
                (update_info and update_info.get("has_update"))
                or (plugin.version and is_newer_version(plugin.version, installed_version))
            )
            if has_newer:
                target_label = (update_info or {}).get("latest_label") or format_version(plugin.version)
                upd_btn = Button(f"更新 {target_label}", "download", "primary", "small", parent=self)
                upd_btn.setEnabled(not write_busy)
                upd_btn.clicked.connect(lambda: on_install(plugin))
                action_row.addWidget(upd_btn)
            else:
                pull_btn = Button("拉取最新", "refresh", "secondary", "small", parent=self)
                pull_btn.setToolTip("按上方所选下载方式重新拉取最新版本")
                pull_btn.setEnabled(not write_busy)
                pull_btn.clicked.connect(lambda: on_pull_latest(plugin))
                action_row.addWidget(pull_btn)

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


class StoreView(QWidget):
    """Plugin Store view presenting the online/bundled registry and custom repositories."""

    def __init__(
        self,
        *,
        default_channel: str,
        on_refresh_registry: Callable[[], None],
        on_install_plugin: Callable[[RegistryPlugin], None],
        on_select_installed: Callable[[str], None],
        on_view_notes: Callable[[RegistryPlugin], None],
        on_remove_custom: Callable[[RegistryPlugin], None],
        parent: QWidget | None = None,
    ):
        """Construct the Plugin Store view."""
        super().__init__(parent)
        self._on_refresh_registry = on_refresh_registry
        self._on_install_plugin = on_install_plugin
        self._on_select_installed = on_select_installed
        self._on_view_notes = on_view_notes
        self._on_remove_custom = on_remove_custom

        self._catalog: list[RegistryPlugin] = []
        self._installed_entries: dict[str, dict[str, Any]] = {}
        self._pending: dict[str, dict[str, Any]] = {}
        self._update_results: dict[str, dict[str, Any]] = {}
        self._loaded_online = False
        self._updated_at = ""
        self._write_busy = False
        self._registry_busy = False

        self._build_ui(default_channel)

    def _build_ui(self, default_channel: str) -> None:
        """Build the store search/filter bar and scrollable plugin card list."""
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        filter_bar = QHBoxLayout()
        filter_bar.setSpacing(10)

        self.store_search = QLineEdit(self)
        self.store_search.setPlaceholderText("搜索插件名称、作者、标签或功能简介...")
        self.store_search.setClearButtonEnabled(True)
        self.store_search.textChanged.connect(self.render_list)

        self.store_tag_combo = ComboBox(parent=self)
        self.store_tag_combo.setMinimumWidth(130)
        self.store_tag_combo.currentIndexChanged.connect(self.render_list)

        self.store_mode_combo = ComboBox(parent=self)
        self.store_mode_combo.addItem("下载方式：优先 Release", userData="auto")
        self.store_mode_combo.addItem("下载方式：Git 分支快照", userData=UPDATE_CHANNEL_BRANCH)
        self.store_mode_combo.addItem("下载方式：仅 Release", userData=UPDATE_CHANNEL_RELEASE)
        if default_channel == UPDATE_CHANNEL_BRANCH:
            self.store_mode_combo.setCurrentIndex(1)

        self.store_refresh_btn = Button("刷新清单", "refresh", "secondary", "small", parent=self)
        self.store_refresh_btn.clicked.connect(self._on_refresh_registry)

        self.store_source_label = Label("", "caption", self)

        filter_bar.addWidget(self.store_search, 1)
        filter_bar.addWidget(self.store_tag_combo)
        filter_bar.addWidget(self.store_mode_combo)
        filter_bar.addWidget(self.store_refresh_btn)
        filter_bar.addWidget(self.store_source_label)
        layout.addLayout(filter_bar)

        self.store_scroll = QScrollArea(self)
        self.store_scroll.setWidgetResizable(True)
        self.store_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.store_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        contents = QWidget()
        contents.setObjectName("scrollContents")
        self.store_list_layout = QVBoxLayout(contents)
        self.store_list_layout.setContentsMargins(0, 0, 0, 0)
        self.store_list_layout.setSpacing(10)
        self.store_list_layout.setAlignment(Qt.AlignmentFlag.AlignTop)
        self.store_scroll.setWidget(contents)
        layout.addWidget(self.store_scroll, 1)

    @property
    def selected_download_mode(self) -> str:
        """Return the currently selected download mode (``auto``, ``release``, or ``branch``)."""
        return str(self.store_mode_combo.currentData() or "auto")

    def set_busy(self, *, write_busy: bool, registry_busy: bool) -> None:
        """Update button enablement according to write and registry lane states."""
        changed = (self._write_busy != write_busy) or (self._registry_busy != registry_busy)
        self._write_busy = write_busy
        self._registry_busy = registry_busy
        self.store_refresh_btn.setEnabled(not registry_busy)
        if changed:
            self.render_list()

    def update_data(
        self,
        catalog: list[RegistryPlugin],
        *,
        installed_entries: dict[str, dict[str, Any]],
        pending: dict[str, dict[str, Any]],
        update_results: dict[str, dict[str, Any]],
        loaded_online: bool,
        updated_at: str,
    ) -> None:
        """Replace catalog & installation state and re-render the store cards."""
        self._catalog = list(catalog)
        self._installed_entries = dict(installed_entries)
        self._pending = dict(pending)
        self._update_results = dict(update_results)
        self._loaded_online = loaded_online
        self._updated_at = updated_at
        self._rebuild_tags()
        self.render_list()

    def _rebuild_tags(self) -> None:
        """Synchronize the tag dropdown options with the current catalog."""
        current = self.store_tag_combo.currentData() or ""
        tags = sorted({tag for plugin in self._catalog for tag in plugin.tags})
        has_custom = any(plugin.is_custom for plugin in self._catalog)
        self.store_tag_combo.blockSignals(True)
        self.store_tag_combo.clear()
        self.store_tag_combo.addItem("全部标签", userData="")
        if has_custom:
            self.store_tag_combo.addItem("自定义源", userData="__custom__")
        for tag in tags:
            self.store_tag_combo.addItem(tag, userData=tag)
        idx = self.store_tag_combo.findData(current)
        self.store_tag_combo.setCurrentIndex(idx if idx >= 0 else 0)
        self.store_tag_combo.blockSignals(False)

    def render_list(self) -> None:
        """Render filtered store cards while preserving vertical scroll position."""
        scroll_bar = self.store_scroll.verticalScrollBar()
        saved_scroll = scroll_bar.value() if scroll_bar is not None else 0

        while self.store_list_layout.count():
            item = self.store_list_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()

        src_text = "在线清单" if self._loaded_online else "内置离线清单"
        if self._updated_at:
            src_text += f" · {self._updated_at}"
        self.store_source_label.setText(src_text)

        query = self.store_search.text().strip().casefold()
        selected_tag = str(self.store_tag_combo.currentData() or "")

        shown = 0
        for plugin in self._catalog:
            if selected_tag == "__custom__":
                if not plugin.is_custom:
                    continue
            elif selected_tag and selected_tag not in plugin.tags:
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
                write_busy=self._write_busy,
                on_install=self._on_install_plugin,
                on_pull_latest=self._on_install_plugin,
                on_open_repo=lambda url: QDesktopServices.openUrl(QUrl(url)),
                on_select_installed=self._on_select_installed,
                on_view_notes=self._on_view_notes,
                on_remove_custom=self._on_remove_custom,
                parent=self,
            )
            self.store_list_layout.addWidget(card)
            shown += 1

        if shown == 0:
            empty = Card(self, look="inset")
            el = QVBoxLayout(empty)
            el.setContentsMargins(24, 32, 24, 32)
            lbl = Label("没有匹配的插件，可尝试清空筛选或点击右上角「GitHub 添加」。", "secondary", empty)
            lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
            el.addWidget(lbl)
            self.store_list_layout.addWidget(empty)

        if scroll_bar is not None and saved_scroll > 0:
            QTimer.singleShot(0, lambda v=saved_scroll: scroll_bar.setValue(min(v, scroll_bar.maximum())))
