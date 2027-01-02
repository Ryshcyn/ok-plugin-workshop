"""Unified OK-WW Plugin Workshop (插件工坊) coordinator page.

Provides a single native Fluent/Kit page imported via ``ok_import/ok_plugin_workshop``
that coordinates:
- :class:`~views.installed_view.InstalledView`: launch/stop/trigger tasks, edit configs
  and live info, switch hybrid plugins between tasks and custom pages, pin/fold sidebar
  entries, view release notes, check/apply updates, and uninstall plugins.
- :class:`~views.store_view.StoreView`: browse ``registry.json`` (online + mirror +
  bundled fallback) merged with user-bookmarked custom repositories, 1-click install or
  update via GitHub Releases or Git Branch Snapshots.
- :class:`~views.settings_view.SettingsView`: sidebar folding policy, proxy presets &
  latency benchmarking, optional GitHub API token, custom repository list, and
  Workshop self-update.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any

from PySide6.QtCore import QSize, QTimer, Slot
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from ok import Logger, og
from ok.core.events import communicate
from ok.core.plugin_staging import cancel_pending_plugin_change, pending_plugin_changes
from ok.core.script_packager import get_ok_import_folder, scan_import_folders
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.dialogs import confirm
from ok.ui.qt.kit.feedback import show_toast
from ok.ui.qt.kit.icons import icon as kit_icon
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.tabs import TabStrip
from ok.ui.qt.kit.theme import theme

from .dialogs import (
    AddGitHubPluginDialog,
    PendingChangesDialog,
    ReleaseAssetDialog,
    ReleaseNotesDialog,
)
from .git_sources import (
    check_plugin_update,
    clear_api_cache,
    create_http_session,
    download_branch_archive,
    download_release_archive,
    fetch_latest_release_assets,
    finalize_installed_plugin,
    parse_github_repo,
    prepare_local_archive,
    probe_github_proxies,
    read_local_plugin_source,
    stage_prepared_archive,
)
from .jobs import LANE_CHECK, LANE_PROBE, LANE_REGISTRY, LANE_WRITE, JobRunner
from .registry import (
    RegistryPlugin,
    fetch_online_registry,
    load_bundled_registry,
    merge_registry_with_custom,
)
from .sidebar_manager import SidebarManager
from .ui_helpers import format_download_progress, plugin_manifest_meta
from .views import InstalledView, SettingsView, StoreView
from .workshop_config import (
    DEFAULT_REGISTRY_URLS,
    DEFAULT_WORKSHOP_REPO,
    PLUGIN_NAMESPACE,
    PROXY_PRESETS,
    UPDATE_CHANNEL_BRANCH,
    UPDATE_CHANNEL_RELEASE,
    WorkshopConfig,
)

logger = Logger.get_logger(__name__)


class PluginWorkshopTab(QWidget):
    """Unified Plugin Workshop page registered via ``manifest.json`` ``custom_tabs``."""

    def __init__(self, parent: QWidget | None = None):
        """Initialize Plugin Workshop, load bundled registry, and bind OK-WW signals."""
        super().__init__(parent)
        self.name = "插件工坊"
        self.icon = "grid"
        self.setObjectName("PluginWorkshopTab")

        self.config = WorkshopConfig()
        self.sidebar_manager = SidebarManager(self.config, workshop_widget=self)
        self.jobs = JobRunner(self)
        self.jobs.lane_changed.connect(self._on_lane_changed)
        self.jobs.status_changed.connect(self._on_status_changed)

        self._disposed = False
        self._installed_entries: dict[str, dict[str, Any]] = {}
        self._self_entry: dict[str, Any] | None = None

        self._base_registry_plugins: list[RegistryPlugin] = []
        self._registry_plugins: list[RegistryPlugin] = []
        self._registry_updated_at = ""
        self._registry_source = "bundled"
        self._registry_loaded_online = False

        self._update_results: dict[str, dict[str, Any]] = {}
        self._update_errors: dict[str, str] = {}
        self._pending: dict[str, dict[str, Any]] = {}

        bundled, updated_at = load_bundled_registry()
        self._base_registry_plugins = list(bundled)
        self._registry_plugins = merge_registry_with_custom(bundled, self.config.custom_repos)
        self._registry_updated_at = updated_at

        self._build_ui()
        theme.install(self)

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
        """Build the top toolbar, restart notice banner, and three stacked views."""
        self._root_layout = root = QVBoxLayout(self)
        root.setContentsMargins(20, 18, 20, 16)
        root.setSpacing(12)

        self.top_bar = QWidget(self)
        top = QHBoxLayout(self.top_bar)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(10)

        self.title_label = Label("插件工坊", "display", self.top_bar)
        self.view_tabs = TabStrip("pill", self.top_bar)
        self.view_tabs.add_tab("installed", "已安装", 0, "tasks")
        store_count = len(self._store_catalog_plugins())
        self.view_tabs.add_tab("store", "插件商店", store_count, "download")
        self.view_tabs.add_tab("settings", "工坊设置", icon="gear")
        self.view_tabs.current_changed.connect(self._on_view_changed)

        self.status_label = Label("", "caption", self.top_bar)
        self.status_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)

        self.update_all_btn = Button("全部更新", "download", "primary", "small", parent=self.top_bar)
        self.update_all_btn.clicked.connect(self.update_all_plugins)
        self.update_all_btn.hide()

        self.check_all_btn = Button("检查更新", "refresh", "secondary", "small", parent=self.top_bar)
        self.check_all_btn.clicked.connect(self.check_all_updates)
        self.add_github_btn = Button("GitHub 添加", "github", "secondary", "small", parent=self.top_bar)
        self.add_github_btn.clicked.connect(self.add_from_github)
        self.add_zip_btn = Button("本地 ZIP", "plus", "primary", "small", parent=self.top_bar)
        self.add_zip_btn.clicked.connect(self.add_from_zip)

        top.addWidget(self.title_label)
        top.addWidget(self.view_tabs)
        top.addWidget(self.status_label, 1)
        top.addWidget(self.update_all_btn)
        top.addWidget(self.check_all_btn)
        top.addWidget(self.add_github_btn)
        top.addWidget(self.add_zip_btn)
        root.addWidget(self.top_bar)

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
        self.restart_detail_btn = Button("查看详情", "info", "subtle", "small", parent=self.restart_banner)
        self.restart_detail_btn.clicked.connect(self._open_pending_changes_dialog)
        self.restart_cancel_all_btn = Button("全部取消", "x", "subtle", "small", parent=self.restart_banner)
        self.restart_cancel_all_btn.clicked.connect(self._cancel_all_pending_changes)

        banner_layout = QHBoxLayout(self.restart_banner)
        banner_layout.setContentsMargins(14, 10, 14, 10)
        banner_layout.setSpacing(10)
        banner_layout.addWidget(banner_icon)
        banner_layout.addWidget(self.restart_banner_text, 1)
        banner_layout.addWidget(self.restart_detail_btn)
        banner_layout.addWidget(self.restart_cancel_all_btn)
        self.restart_banner.hide()
        root.addWidget(self.restart_banner)

        self.pages = QStackedWidget(self)
        self.installed_view = InstalledView(
            config=self.config,
            sidebar_manager=self.sidebar_manager,
            resolve_repo=self._resolve_repo_for_namespace,
            effective_channel=self._effective_channel,
            on_update_clicked=self._on_plugin_update_clicked,
            on_view_notes=self._open_release_notes_for_namespace,
            on_pin_toggled=self._on_plugin_pin_toggled,
            on_channel_changed=self._on_plugin_channel_changed,
            on_delete_clicked=self._on_plugin_delete_clicked,
            on_open_custom_page=self._on_open_custom_page,
            parent=self,
        )
        self.installed_view.full_width_changed.connect(self._on_full_width_changed)
        self.installed_view.go_store_requested.connect(lambda: self.view_tabs.set_current("store"))

        self.store_view = StoreView(
            default_channel=self.config.default_update_channel,
            on_refresh_registry=lambda: self.refresh_registry(manual=True),
            on_install_plugin=self._install_catalog_plugin,
            on_select_installed=self._jump_to_installed,
            on_view_notes=lambda p: self._open_release_notes_for_namespace(p.file_name),
            on_remove_custom=self._remove_custom_catalog_plugin,
            parent=self,
        )

        self.settings_view = SettingsView(
            config=self.config,
            on_settings_saved=self._on_settings_saved,
            on_probe_proxies=self._probe_proxies,
            on_self_update=self._on_self_update_clicked,
            on_remove_custom_repo=self._remove_custom_repo_by_key,
            parent=self,
        )

        self.pages.addWidget(self.installed_view)
        self.pages.addWidget(self.store_view)
        self.pages.addWidget(self.settings_view)
        root.addWidget(self.pages, 1)

    # --- lane & status coordination ------------------------------------------

    @Slot(str, bool)
    def _on_lane_changed(self, _lane: str, _busy: bool) -> None:
        """Synchronize per-lane button states without blocking unrelated actions."""
        if self._disposed:
            return
        write_busy = self.jobs.write_busy
        check_busy = self.jobs.check_busy
        registry_busy = self.jobs.registry_busy
        probe_busy = self.jobs.probe_busy

        self.add_github_btn.setEnabled(not write_busy)
        self.add_zip_btn.setEnabled(not write_busy)
        self.update_all_btn.setEnabled(not write_busy)
        self.check_all_btn.setEnabled(not check_busy and not write_busy)
        self.restart_cancel_all_btn.setEnabled(not write_busy)

        self.installed_view.set_busy(write_busy=write_busy, check_busy=check_busy)
        self.store_view.set_busy(write_busy=write_busy, registry_busy=registry_busy)
        self.settings_view.set_busy(write_busy=write_busy, check_busy=check_busy, probe_busy=probe_busy)

    @Slot(str)
    def _on_status_changed(self, message: str) -> None:
        """Display live job progress or clear status text in the top bar."""
        if self._disposed:
            return
        self.status_label.setText(message)
        self.status_label.setToolTip(message)

    def _toast(self, message: str, *, title: str = "插件工坊", error: bool = False) -> None:
        """Show a transient OK-WW toast notification."""
        try:
            show_toast(self.window(), message, title=title, tone="danger" if error else "success")
        except Exception:
            pass

    def _on_job_error(self, error: str) -> None:
        """Default error handler showing a danger toast and status message."""
        self._toast(error, error=True)
        self.status_label.setText(f"操作失败：{error}")

    # --- data & refresh -------------------------------------------------------

    def _registry_by_namespace(self) -> dict[str, RegistryPlugin]:
        """Return a mapping of ``file_name -> RegistryPlugin``."""
        return {p.file_name: p for p in self._registry_plugins}

    def _store_catalog_plugins(self) -> list[RegistryPlugin]:
        """Return store catalog entries excluding Plugin Workshop itself."""
        return [p for p in self._registry_plugins if p.file_name != PLUGIN_NAMESPACE]

    def _rebuild_merged_registry(self) -> None:
        """Re-merge base online/bundled registry with saved ``custom_repos``."""
        self._registry_plugins = merge_registry_with_custom(
            self._base_registry_plugins,
            self.config.custom_repos,
        )

    def _collect_installed_entries(self) -> list[dict[str, Any]]:
        """Scan ``ok_import`` and staged changes to collect all managed plugin entries."""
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

    def _all_updatable_namespaces(self) -> list[str]:
        """Return namespaces (including Workshop itself) that have a ready update and no pending change."""
        updatable: list[str] = []
        for ns in list(self._installed_entries.keys()) + ([PLUGIN_NAMESPACE] if self._self_entry else []):
            if ns in self._pending:
                continue
            info = self._update_results.get(ns)
            if info and info.get("has_update"):
                updatable.append(ns)
        return updatable

    def _refresh_banners_and_counters(self) -> None:
        """Update top tab badges, Update-All button, and Restart notice banner."""
        self.view_tabs.set_count("installed", len(self._installed_entries))
        self.view_tabs.set_count("store", len(self._store_catalog_plugins()))

        updatable = self._all_updatable_namespaces()
        if updatable:
            self.update_all_btn.setText(f"全部更新 ({len(updatable)})")
            self.update_all_btn.setEnabled(not self.jobs.write_busy)
            self.update_all_btn.show()
        else:
            self.update_all_btn.hide()

        active_pending = {ns: ch for ns, ch in self._pending.items() if ch.get("phase") != "failed"}
        if self._pending:
            names = [str(ch.get("script_name") or ns) for ns, ch in self._pending.items()]
            preview = "、".join(names[:3]) + (f" 等 {len(names)} 项" if len(names) > 3 else "")
            if active_pending:
                self.restart_banner_text.setText(
                    f"有 {len(self._pending)} 项插件变更等待生效（{preview}），请重启 OK-WW 后自动应用。"
                )
            else:
                self.restart_banner_text.setText(
                    f"有 {len(self._pending)} 项插件变更失败（{preview}），可查看详情或取消。"
                )
            cancellable = any(ch.get("phase") in ("pending", "failed") for ch in self._pending.values())
            self.restart_cancel_all_btn.setVisible(cancellable)
            self.restart_banner.show()
        else:
            self.restart_banner.hide()

    @Slot()
    def refresh_all(self) -> None:
        """Refresh installed plugins, store cards, settings self-update card, and sidebar state."""
        if self._disposed:
            return
        self._rebuild_merged_registry()
        entries = self._collect_installed_entries()
        self._installed_entries = {e["file_name"]: e for e in entries}
        self._refresh_banners_and_counters()

        reg_by_ns = self._registry_by_namespace()
        self.installed_view.rebuild_list(
            entries,
            pending=self._pending,
            update_results=self._update_results,
            update_errors=self._update_errors,
            registry_by_ns=reg_by_ns,
        )
        self.store_view.update_data(
            self._store_catalog_plugins(),
            installed_entries=self._installed_entries,
            pending=self._pending,
            update_results=self._update_results,
            loaded_online=self._registry_loaded_online,
            updated_at=self._registry_updated_at,
        )
        self.settings_view.refresh_custom_repos()
        self.settings_view.refresh_self_about_card(
            self_entry=self._self_entry,
            installed_count=len(self._installed_entries),
            pending=self._pending.get(PLUGIN_NAMESPACE),
            update_info=self._update_results.get(PLUGIN_NAMESPACE),
            update_error=self._update_errors.get(PLUGIN_NAMESPACE),
        )
        self.sidebar_manager.sync()

    # --- repo & channel resolution -------------------------------------------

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

    def _asset_pattern_for_namespace(self, namespace: str) -> str:
        """Return the optional glob ``asset_pattern`` declared in registry for ``namespace``."""
        reg = self._registry_by_namespace().get(namespace)
        return reg.asset_pattern if reg is not None else ""

    def _effective_channel(self, namespace: str, source: dict[str, Any] | None = None) -> str:
        """Determine the active update channel, preserving per-plugin install mode unless overridden."""
        channel = self.config.plugin_channel(namespace)
        if source and source.get("mode") in (UPDATE_CHANNEL_RELEASE, UPDATE_CHANNEL_BRANCH):
            if namespace not in self.config.get("plugin_channels", {}):
                return str(source["mode"])
        return channel

    def _entry_for_namespace(self, namespace: str) -> dict[str, Any] | None:
        """Look up the installed entry dict for ``namespace`` (including Workshop itself)."""
        if namespace == PLUGIN_NAMESPACE:
            folder = str((self._self_entry or {}).get("folder") or Path(__file__).resolve().parent)
            return self._self_entry or {
                "file_name": PLUGIN_NAMESPACE,
                "script_name": "插件工坊",
                "folder": folder,
                "version": str(plugin_manifest_meta(folder).get("version") or ""),
            }
        return self._installed_entries.get(namespace)

    # --- view switching & focus mode -----------------------------------------

    def _on_view_changed(self, key: str) -> None:
        """Switch between Installed, Store, and Settings pages cleanly."""
        index_map = {"installed": 0, "store": 1, "settings": 2}
        if key != "installed":
            self.installed_view.restore_embedded_if_needed()
        else:
            self.installed_view.remount_embedded_if_active()
        self.pages.setCurrentIndex(index_map.get(key, 0))
        if key == "settings":
            self.settings_view.load_from_config()
            self.settings_view.refresh_self_about_card(
                self_entry=self._self_entry,
                installed_count=len(self._installed_entries),
                pending=self._pending.get(PLUGIN_NAMESPACE),
                update_info=self._update_results.get(PLUGIN_NAMESPACE),
                update_error=self._update_errors.get(PLUGIN_NAMESPACE),
            )

    def _on_full_width_changed(self, enabled: bool) -> None:
        """Hide top bar and tighten page margins during custom-page focus mode."""
        self.top_bar.setVisible(not enabled)
        if enabled:
            self._root_layout.setContentsMargins(12, 10, 12, 10)
            self._root_layout.setSpacing(8)
        else:
            self._root_layout.setContentsMargins(20, 18, 20, 16)
            self._root_layout.setSpacing(12)

    def _jump_to_installed(self, namespace: str) -> None:
        """Switch to the Installed view and select ``namespace``."""
        self.view_tabs.set_current("installed")
        self.installed_view.select_plugin(namespace)

    def _on_open_custom_page(self, namespace: str) -> None:
        """Navigate OK-WW's main window to the plugin's standalone custom tab."""
        if not self.sidebar_manager.open_plugin_page(namespace):
            self._toast("未找到可打开的插件页面", error=True)

    # --- pending changes management ------------------------------------------

    def _open_pending_changes_dialog(self) -> None:
        """Open the summary dialog listing all pending plugin changes."""
        if not self._pending:
            return
        dialog = PendingChangesDialog(
            self._pending,
            on_cancel_one=self._cancel_pending_namespace,
            on_cancel_all=self._cancel_all_pending_changes,
            parent=self,
        )
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()

    def _cancel_pending_namespace(self, namespace: str) -> None:
        """Cancel a single staged plugin change."""
        try:
            cancel_pending_plugin_change(namespace)
            self._toast("已取消待生效的插件变更")
            self.refresh_all()
        except Exception as error:
            self._toast(f"取消失败：{error}", error=True)

    def _cancel_all_pending_changes(self) -> None:
        """Cancel every cancellable staged plugin change in one action."""
        if self.jobs.write_busy:
            return
        cancellable = [
            ns for ns, ch in self._pending.items() if ch.get("phase") in ("pending", "failed")
        ]
        if not cancellable:
            return
        cancelled = 0
        errors: list[str] = []
        for ns in cancellable:
            try:
                cancel_pending_plugin_change(ns)
                cancelled += 1
            except Exception as error:
                errors.append(f"{ns}: {error}")
        if cancelled:
            self._toast(f"已取消 {cancelled} 项待生效变更")
        if errors:
            self._toast("部分取消失败：" + "；".join(errors), error=True)
        self.refresh_all()

    # --- installed plugin actions --------------------------------------------

    def _on_plugin_pin_toggled(self, namespace: str) -> None:
        """Toggle sidebar pinned/folded override for ``namespace``."""
        if not namespace or namespace == PLUGIN_NAMESPACE:
            return
        currently_folded = self.sidebar_manager.is_folded(namespace)
        new_state = "pinned" if currently_folded else "folded"
        self.config.set_sidebar_override(namespace, new_state)
        self.sidebar_manager.sync()
        self.refresh_all()
        self._toast("已恢复独立侧边栏入口" if new_state == "pinned" else "已收纳到插件工坊内")

    def _on_plugin_channel_changed(self, namespace: str, channel: str) -> None:
        """Switch update channel for ``namespace`` and clear cached check state."""
        self.config.set_plugin_channel(namespace, channel)
        self._update_results.pop(namespace, None)
        self._update_errors.pop(namespace, None)
        self.installed_view.render_selected_detail()
        self._toast(f"已切换更新通道为：{'Git 分支快照' if channel == UPDATE_CHANNEL_BRANCH else 'GitHub Release'}")

    def _on_plugin_delete_clicked(self, namespace: str) -> None:
        """Prompt for confirmation and stage plugin uninstallation."""
        if not namespace or namespace == PLUGIN_NAMESPACE or namespace not in self._installed_entries:
            return
        if self.jobs.write_busy:
            return
        entry = self._installed_entries[namespace]
        if not confirm(
            self,
            "卸载插件",
            f"确认卸载插件「{entry.get('script_name', namespace)}」？卸载会在重启 OK-WW 后生效。",
            ok_text="确认卸载",
            danger=True,
        ):
            return
        try:
            og.task_manager.delete_imported_script(namespace)
            self._toast(f"已计划卸载「{entry.get('script_name', namespace)}」，重启 OK-WW 后生效")
            self.refresh_all()
        except Exception as error:
            self._toast(f"卸载失败：{error}", error=True)

    def _open_release_notes_for_namespace(self, namespace: str) -> None:
        """Display the Release Notes modal for ``namespace`` and optionally trigger update."""
        info = self._update_results.get(namespace)
        if not info:
            return
        entry = self._entry_for_namespace(namespace)
        reg = self._registry_by_namespace().get(namespace)
        name = str((entry or {}).get("script_name") or (reg.script_name if reg else namespace))
        can_update = bool(info.get("has_update") and namespace not in self._pending and not self.jobs.write_busy)
        dialog = ReleaseNotesDialog(name, info, can_update=can_update, parent=self)
        try:
            accepted = dialog.exec()
        finally:
            dialog.deleteLater()
        if accepted and can_update and entry is not None:
            repo, branch, subdir = self._resolve_repo_for_namespace(namespace, entry["folder"])
            self._apply_detected_update(namespace, name, repo, branch, subdir, info)

    def _on_plugin_update_clicked(self, namespace: str) -> None:
        """Handle clicking Check Update / Apply Update / Cancel Pending for ``namespace``."""
        if namespace in self._pending:
            if not self.jobs.write_busy:
                self._cancel_pending_namespace(namespace)
            return

        entry = self._entry_for_namespace(namespace)
        if entry is None:
            return
        repo, branch, subdir = self._resolve_repo_for_namespace(namespace, entry["folder"])
        if not repo:
            self._toast("该插件未关联 GitHub 仓库", error=True)
            return
        source = read_local_plugin_source(entry["folder"])
        channel = self._effective_channel(namespace, source)
        upd = self._update_results.get(namespace)
        if upd and upd.get("has_update") and upd.get("channel") == channel:
            if not self.jobs.write_busy:
                self._apply_detected_update(
                    namespace,
                    str(entry.get("script_name", namespace)),
                    repo,
                    branch,
                    subdir,
                    upd,
                )
        elif not self.jobs.check_busy and not self.jobs.write_busy:
            self._check_single_update(namespace, entry, repo, branch, channel, force_refresh=True)

    def _on_self_update_clicked(self) -> None:
        """Trigger self-update check, download, or cancellation for Plugin Workshop."""
        self._on_plugin_update_clicked(PLUGIN_NAMESPACE)

    def _choose_release_asset(self, plugin_name: str, assets: list[dict[str, Any]]) -> dict[str, Any] | None:
        """Pick the sole release asset or show :class:`ReleaseAssetDialog` when multiple exist."""
        if not assets:
            return None
        if len(assets) == 1:
            return assets[0]
        dialog = ReleaseAssetDialog(plugin_name, assets, parent=self)
        try:
            if not dialog.exec():
                return None
            return dialog.selected_asset()
        finally:
            dialog.deleteLater()

    # --- update checking & applying ------------------------------------------

    def _check_single_update(
        self,
        ns: str,
        entry: dict[str, Any],
        repo: str,
        branch: str,
        channel: str,
        *,
        force_refresh: bool = False,
    ) -> None:
        """Run a background update check for one installed plugin."""
        source = read_local_plugin_source(entry["folder"])
        installed_ver = str(entry.get("version") or "")
        proxy = self.config.github_proxy
        token = self.config.github_token
        asset_pattern = self._asset_pattern_for_namespace(ns)

        def op():
            return check_plugin_update(
                repository=repo,
                installed_version=installed_ver,
                installed_source=source,
                channel=channel,
                default_branch=branch,
                proxy_prefix=proxy,
                token=token,
                asset_pattern=asset_pattern,
                force_refresh=force_refresh,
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

        self.jobs.start(
            LANE_CHECK,
            op,
            done,
            on_error=failed,
            busy_text=f"正在检查 {entry.get('script_name', ns)} 更新…",
        )

    def _apply_detected_update(
        self,
        ns: str,
        display_name_text: str,
        repo: str,
        branch: str,
        subdir: str,
        info: dict[str, Any],
    ) -> None:
        """Download and atomically stage an already-detected update for ``ns``."""
        if self.jobs.write_busy:
            return
        proxy = self.config.github_proxy
        token = self.config.github_token
        selected_asset: dict[str, Any] | None = None

        if info.get("channel") != UPDATE_CHANNEL_BRANCH:
            assets = list(info.get("assets") or ([info["asset"]] if info.get("asset") else []))
            selected_asset = self._choose_release_asset(display_name_text, assets)
            if selected_asset is None:
                return

        label = f"{display_name_text} {info.get('latest_label', '')}".strip()

        def op(report_progress):
            def on_progress(downloaded: int, total: int) -> None:
                report_progress(format_download_progress(label, downloaded, total))

            if info.get("channel") == UPDATE_CHANNEL_BRANCH:
                prepared = download_branch_archive(
                    repo,
                    branch=branch,
                    subdir=subdir,
                    expected_file_name=ns,
                    proxy_prefix=proxy,
                    token=token,
                    commit_info=info.get("commit"),
                    on_progress=on_progress,
                )
            else:
                prepared = download_release_archive(
                    selected_asset,
                    proxy_prefix=proxy,
                    expected_subdir=subdir,
                    expected_file_name=ns,
                    on_progress=on_progress,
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
                self._toast(f"「{display_name_text}」更新已暂存，重启 OK-WW 后生效")
            else:
                self._toast(f"「{display_name_text}」已安装并立即加载")
            self.refresh_all()

        self.jobs.start(
            LANE_WRITE,
            op,
            done,
            on_error=self._on_job_error,
            busy_text=f"正在下载更新 {label}…",
            with_progress=True,
        )

    def check_all_updates(self) -> None:
        """Concurrently check updates for all installed plugins AND Plugin Workshop itself."""
        if self.jobs.check_busy or self.jobs.write_busy:
            return
        targets: list[tuple[str, dict[str, Any], str, str, str, str]] = []

        all_entries = list(self._installed_entries.items())
        self_entry = self._entry_for_namespace(PLUGIN_NAMESPACE)
        if self_entry is not None:
            all_entries.append((PLUGIN_NAMESPACE, self_entry))

        for ns, entry in all_entries:
            if ns in self._pending:
                continue
            repo, branch, _subdir = self._resolve_repo_for_namespace(ns, entry["folder"])
            if repo:
                source = read_local_plugin_source(entry["folder"])
                channel = self._effective_channel(ns, source)
                pattern = self._asset_pattern_for_namespace(ns)
                targets.append((ns, entry, repo, branch, channel, pattern))

        if not targets:
            self._toast("当前没有关联 GitHub 仓库的已安装插件")
            return

        proxy = self.config.github_proxy
        token = self.config.github_token

        def op(report_progress):
            results: dict[str, dict[str, Any]] = {}
            errors: dict[str, str] = {}
            completed = 0
            total = len(targets)

            def _check_one(item):
                ns, entry, repo, branch, channel, pattern = item
                session = create_http_session()
                try:
                    source = read_local_plugin_source(entry["folder"])
                    info = check_plugin_update(
                        repository=repo,
                        installed_version=str(entry.get("version") or ""),
                        installed_source=source,
                        channel=channel,
                        default_branch=branch,
                        proxy_prefix=proxy,
                        token=token,
                        asset_pattern=pattern,
                        session=session,
                    )
                    return ns, info, None
                except Exception as error:
                    return ns, None, str(error)
                finally:
                    session.close()

            with ThreadPoolExecutor(max_workers=min(4, total)) as pool:
                futures = [pool.submit(_check_one, item) for item in targets]
                for fut in as_completed(futures):
                    ns, info, err = fut.result()
                    completed += 1
                    report_progress(f"正在检查更新 ({completed}/{total})…")
                    if err:
                        errors[ns] = err
                    elif info is not None:
                        results[ns] = info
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

        self.jobs.start(
            LANE_CHECK,
            op,
            done,
            on_error=self._on_job_error,
            busy_text=f"正在并发检查 {len(targets)} 个插件更新…",
            with_progress=True,
        )

    def update_all_plugins(self) -> None:
        """Download and stage every detected plugin update sequentially in one batch."""
        if self.jobs.write_busy:
            return
        namespaces = self._all_updatable_namespaces()
        if not namespaces:
            self._toast("当前没有待更新的插件")
            return

        plan: list[tuple[str, str, str, str, str, dict[str, Any]]] = []
        for ns in namespaces:
            entry = self._entry_for_namespace(ns)
            info = self._update_results.get(ns)
            if entry is None or info is None:
                continue
            repo, branch, subdir = self._resolve_repo_for_namespace(ns, entry["folder"])
            if not repo:
                continue
            plan.append((ns, str(entry.get("script_name", ns)), repo, branch, subdir, dict(info)))

        if not plan:
            return

        proxy = self.config.github_proxy
        token = self.config.github_token

        def op(report_progress):
            succeeded: list[str] = []
            failed: list[str] = []
            total_count = len(plan)
            session = create_http_session()
            try:
                for idx, (ns, name, repo, branch, subdir, info) in enumerate(plan, start=1):
                    prefix = f"[{idx}/{total_count}] "
                    label = f"{name} {info.get('latest_label', '')}".strip()

                    def on_progress(downloaded: int, total: int, _p=prefix, _l=label) -> None:
                        report_progress(format_download_progress(_l, downloaded, total, prefix=_p))

                    try:
                        if info.get("channel") == UPDATE_CHANNEL_BRANCH:
                            prepared = download_branch_archive(
                                repo,
                                branch=branch,
                                subdir=subdir,
                                expected_file_name=ns,
                                proxy_prefix=proxy,
                                token=token,
                                commit_info=info.get("commit"),
                                session=session,
                                on_progress=on_progress,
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
                                session=session,
                                on_progress=on_progress,
                            )
                        if prepared.manifest.get("file_name") != ns:
                            prepared.close()
                            raise ValueError("压缩包插件标识不匹配")
                        stage_prepared_archive(prepared)
                        succeeded.append(ns)
                    except Exception as error:
                        failed.append(f"{name}: {error}")
            finally:
                session.close()
            return succeeded, failed

        def done(payload):
            succeeded, failed = payload
            for ns in succeeded:
                self._update_results.pop(ns, None)
                self._update_errors.pop(ns, None)
            if succeeded and not failed:
                self._toast(f"全部 {len(succeeded)} 个更新已暂存，重启 OK-WW 后统一生效")
            elif succeeded:
                self._toast(f"已暂存 {len(succeeded)} 个更新，{len(failed)} 个失败", error=True)
            elif failed:
                self._toast("批量更新失败：" + "；".join(failed[:2]), error=True)
            self.refresh_all()

        self.jobs.start(
            LANE_WRITE,
            op,
            done,
            on_error=self._on_job_error,
            busy_text=f"正在批量下载 {len(plan)} 个更新…",
            with_progress=True,
        )

    # --- store & install actions ---------------------------------------------

    def _startup_fetch_registry(self) -> None:
        """Silently refresh the online catalog shortly after startup without blocking UI."""
        if not self._disposed and self.config.get("auto_check_updates", True):
            self.refresh_registry(manual=False)

    def refresh_registry(self, *, manual: bool = False) -> None:
        """Fetch online ``registry.json`` with mirror and bundled fallback."""
        if self.jobs.registry_busy:
            return
        urls = list(self.config.get("registry_urls") or DEFAULT_REGISTRY_URLS)
        proxy = self.config.github_proxy

        def op():
            return fetch_online_registry(urls, proxy_prefix=proxy)

        def done(payload):
            plugins, updated_at, source_label = payload
            self._base_registry_plugins = list(plugins)
            self._registry_updated_at = updated_at
            self._registry_source = source_label
            self._registry_loaded_online = source_label != "bundled"
            self._rebuild_merged_registry()
            catalog = self._store_catalog_plugins()
            self.view_tabs.set_count("store", len(catalog))
            self.store_view.update_data(
                catalog,
                installed_entries=self._installed_entries,
                pending=self._pending,
                update_results=self._update_results,
                loaded_online=self._registry_loaded_online,
                updated_at=self._registry_updated_at,
            )
            if manual:
                if self._registry_loaded_online:
                    self._toast(f"已刷新在线清单（共 {len(catalog)} 个插件）")
                else:
                    self._toast("在线清单暂不可达，已使用内置离线清单", error=True)

        def failed(err: str):
            if manual:
                self._toast(f"刷新清单失败：{err}", error=True)

        self.jobs.start(
            LANE_REGISTRY,
            op,
            done,
            on_error=failed,
            busy_text="正在拉取在线插件清单…" if manual else "",
            silent=not manual,
        )

    def _install_catalog_plugin(self, plugin: RegistryPlugin) -> None:
        """Install or pull latest for a Store catalog entry using the selected download mode."""
        if self.jobs.write_busy:
            return
        mode = self.store_view.selected_download_mode
        self._install_from_github_spec(
            repository=plugin.repository,
            mode=mode,
            branch=plugin.default_branch,
            subdir=plugin.subdir,
            expected_file_name=plugin.file_name,
            asset_pattern=plugin.asset_pattern,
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
        asset_pattern: str = "",
        display_label: str = "",
        save_to_store: bool = False,
    ) -> None:
        """Resolve Release assets (prompting if multiple) or branch archive, then download & install."""
        if self.jobs.write_busy:
            return
        proxy = self.config.github_proxy
        token = self.config.github_token
        label = display_label or repository

        try:
            owner, repo, parsed_branch = parse_github_repo(repository)
        except ValueError as error:
            self._toast(str(error), error=True)
            return

        repo_slug = f"{owner}/{repo}"
        target_branch = branch or parsed_branch or ""

        if mode == UPDATE_CHANNEL_BRANCH:
            self._download_and_stage_github(
                repo_slug=repo_slug,
                asset=None,
                branch=target_branch,
                subdir=subdir,
                expected_file_name=expected_file_name,
                display_label=label,
                save_to_store=save_to_store,
            )
            return

        # Step 1: Discover Release assets first so multi-asset releases can show ReleaseAssetDialog
        def discover_op():
            try:
                assets = fetch_latest_release_assets(
                    repo_slug,
                    proxy_prefix=proxy,
                    token=token,
                    asset_pattern=asset_pattern,
                )
                return ("release", assets)
            except Exception:
                if mode == UPDATE_CHANNEL_RELEASE:
                    raise
                return ("branch", [])

        def on_discovered(payload):
            kind, assets = payload
            if kind == "release" and assets:
                selected = self._choose_release_asset(label, assets)
                if selected is None:
                    return
                self._download_and_stage_github(
                    repo_slug=repo_slug,
                    asset=selected,
                    branch=target_branch,
                    subdir=subdir,
                    expected_file_name=expected_file_name,
                    display_label=label,
                    save_to_store=save_to_store,
                )
            else:
                self._download_and_stage_github(
                    repo_slug=repo_slug,
                    asset=None,
                    branch=target_branch,
                    subdir=subdir,
                    expected_file_name=expected_file_name,
                    display_label=label,
                    save_to_store=save_to_store,
                )

        self.jobs.start(
            LANE_WRITE,
            discover_op,
            on_discovered,
            on_error=self._on_job_error,
            busy_text=f"正在获取 {label} 发布信息…",
        )

    def _download_and_stage_github(
        self,
        *,
        repo_slug: str,
        asset: dict[str, Any] | None,
        branch: str,
        subdir: str,
        expected_file_name: str,
        display_label: str,
        save_to_store: bool,
    ) -> None:
        """Download the chosen Release asset or branch archive with live progress and stage it."""
        proxy = self.config.github_proxy
        token = self.config.github_token

        def op(report_progress):
            def on_progress(downloaded: int, total: int) -> None:
                report_progress(format_download_progress(display_label, downloaded, total))

            if asset is not None:
                prepared = download_release_archive(
                    asset,
                    proxy_prefix=proxy,
                    expected_subdir=subdir,
                    expected_file_name=expected_file_name,
                    on_progress=on_progress,
                )
            else:
                prepared = download_branch_archive(
                    repo_slug,
                    branch=branch or None,
                    subdir=subdir,
                    expected_file_name=expected_file_name,
                    proxy_prefix=proxy,
                    token=token,
                    on_progress=on_progress,
                )
            if expected_file_name and prepared.manifest.get("file_name") != expected_file_name:
                prepared.close()
                raise ValueError(
                    f"下载的插件标识为 {prepared.manifest.get('file_name')}，与预期 {expected_file_name} 不符"
                )
            manifest_copy = dict(prepared.manifest)
            source_copy = dict(prepared.source or {})
            result = stage_prepared_archive(prepared)
            return result, manifest_copy, source_copy

        def done(payload):
            result, manifest_copy, source_copy = payload
            finalize_installed_plugin(result)
            ns = result.get("namespace", "")
            self._update_results.pop(ns, None)
            self._update_errors.pop(ns, None)

            if save_to_store and ns and ns not in {p.file_name for p in self._base_registry_plugins}:
                self.config.add_custom_repo({
                    "file_name": ns,
                    "script_name": manifest_copy.get("script_name") or ns,
                    "repository": repo_slug,
                    "author": manifest_copy.get("author") or repo_slug.split("/")[0],
                    "version": manifest_copy.get("version") or "",
                    "description": manifest_copy.get("description") or "",
                    "default_branch": source_copy.get("branch") or branch or "main",
                    "subdir": source_copy.get("subdir") or subdir,
                    "kind": "page" if manifest_copy.get("custom_tabs") and not manifest_copy.get("tasks") else "task",
                    "tags": ["自定义"],
                })

            if result.get("restart_required"):
                self._toast(f"「{display_label}」更新已下载并暂存，重启 OK-WW 后生效")
            else:
                self._toast(f"「{display_label}」安装成功并已立即加载")
            self.refresh_all()
            if ns and ns in self._installed_entries and not result.get("restart_required"):
                self._jump_to_installed(ns)

        self.jobs.start(
            LANE_WRITE,
            op,
            done,
            on_error=self._on_job_error,
            busy_text=f"正在下载并安装 {display_label}…",
            with_progress=True,
        )

    def add_from_github(self) -> None:
        """Open the Add-from-GitHub modal dialog and kick off installation."""
        if self.jobs.write_busy:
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
            save_to_store=bool(vals.get("save_to_store", False)),
        )

    def add_from_zip(self) -> None:
        """Prompt for a local `.zip`/`.okscript` file and import or stage it."""
        if self.jobs.write_busy:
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

        self.jobs.start(
            LANE_WRITE,
            op,
            done,
            on_error=self._on_job_error,
            busy_text="正在解析并导入本地插件包…",
        )

    def _remove_custom_catalog_plugin(self, plugin: RegistryPlugin) -> None:
        """Remove a bookmarked custom repository from the Store card action."""
        self._remove_custom_repo_by_key(plugin.file_name)

    def _remove_custom_repo_by_key(self, identifier: str) -> None:
        """Remove a saved custom repository by ``file_name`` or ``repository`` slug."""
        if self.config.remove_custom_repo(identifier):
            self._toast("已从自定义仓库列表中移除")
            self.refresh_all()

    # --- settings actions -----------------------------------------------------

    def _on_settings_saved(self) -> None:
        """Apply updated settings immediately and clear stale API cache."""
        clear_api_cache()
        self.sidebar_manager.sync()
        self.refresh_all()
        self._toast("设置已保存并立即生效")

    def _probe_proxies(self) -> None:
        """Concurrently benchmark direct GitHub and all built-in proxy presets."""
        if self.jobs.probe_busy:
            return
        test_url = DEFAULT_REGISTRY_URLS[0]

        def op():
            return probe_github_proxies(PROXY_PRESETS, test_url, timeout=5.0)

        def done(results: list[dict[str, Any]]):
            self.settings_view.apply_probe_results(results)
            best = next((item for item in results if item["ok"]), None)
            if best is not None:
                self._toast(f"测速完成：已自动优选 {best['label']} ({best['latency_ms']}ms)")
            else:
                self._toast("测速完成：所有节点暂不可达，请检查网络或手动填写代理", error=True)

        self.jobs.start(
            LANE_PROBE,
            op,
            done,
            on_error=self._on_job_error,
            busy_text="正在测速 GitHub 直连与代理节点…",
        )

    # --- runtime updates & lifecycle ------------------------------------------

    def _on_task_event(self, task=None) -> None:
        """Refresh task status badges immediately when OK-WW emits task events."""
        if self._disposed:
            return
        self.installed_view.refresh_runtime(task)

    def _on_tick(self) -> None:
        """Periodic 1-second refresh while the Workshop page is visible."""
        if self._disposed or not self.isVisible():
            return
        self.installed_view.refresh_runtime()

    def showEvent(self, event) -> None:
        """Re-mount embedded custom page and refresh runtime badges when shown."""
        super().showEvent(event)
        if not self._disposed and self.pages.currentIndex() == 0:
            self.installed_view.remount_embedded_if_active()
        self._on_tick()

    def dispose(self) -> None:
        """Disconnect signals, stop timers, dispose job runner, and restore sidebar items."""
        if self._disposed:
            return
        self._disposed = True
        self._tick_timer.stop()
        self.jobs.dispose()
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
