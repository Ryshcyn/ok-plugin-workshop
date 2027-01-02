"""Workshop settings view: sidebar folding, proxy speed test, GitHub token, custom repos, and self-update."""
from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from PySide6.QtCore import Qt, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLineEdit,
    QPlainTextEdit,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from ok.core.script_packager import get_ok_import_folder
from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label
from ok.ui.qt.kit.switch import Switch

from .. import __version__
from ..ui_helpers import format_version, pending_change_text, plugin_manifest_meta
from ..workshop_config import (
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


class SettingsView(QWidget):
    """Settings page managing sidebar folding, network/proxy tuning, custom repos, and self-update."""

    def __init__(
        self,
        *,
        config: WorkshopConfig,
        on_settings_saved: Callable[[], None],
        on_probe_proxies: Callable[[], None],
        on_self_update: Callable[[], None],
        on_remove_custom_repo: Callable[[str], None],
        parent: QWidget | None = None,
    ):
        """Construct the Workshop Settings view."""
        super().__init__(parent)
        self.config = config
        self._on_settings_saved = on_settings_saved
        self._on_probe_proxies = on_probe_proxies
        self._on_self_update = on_self_update
        self._on_remove_custom_repo = on_remove_custom_repo
        self._write_busy = False
        self._check_busy = False
        self._probe_busy = False

        self._build_ui()
        self.load_from_config()

    def _build_ui(self) -> None:
        """Build the four scrollable settings cards."""
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)

        scroll = QScrollArea(self)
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
                "单个插件仍可在「已安装」顶部栏或右键菜单中独立切换固定/收纳状态。",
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

        # Card 2: Network acceleration, GitHub token & Registry sources
        card2 = Card(contents)
        c2 = QVBoxLayout(card2)
        c2.setContentsMargins(20, 18, 20, 18)
        c2.setSpacing(10)
        c2.addWidget(Label("网络加速、API 令牌与清单源", "title", card2))

        proxy_row = QHBoxLayout()
        proxy_row.setSpacing(8)
        proxy_row.addWidget(Label("GitHub 代理预设", "strong", card2))
        self.set_proxy_preset = ComboBox(parent=card2)
        for label_text, prefix in PROXY_PRESETS:
            self.set_proxy_preset.addItem(label_text, userData=prefix)
        self.set_proxy_preset.addItem("自定义代理前缀", userData="__custom__")
        self.set_proxy_preset.currentIndexChanged.connect(self._on_proxy_preset_changed)
        proxy_row.addWidget(self.set_proxy_preset)

        self.probe_proxy_btn = Button("测速优选", "bolt", "secondary", "small", parent=card2)
        self.probe_proxy_btn.setToolTip("并发测试直连与内置代理节点延迟，并自动选择最快节点")
        self.probe_proxy_btn.clicked.connect(self._on_probe_proxies)
        proxy_row.addWidget(self.probe_proxy_btn)
        proxy_row.addStretch(1)
        c2.addLayout(proxy_row)

        self.proxy_probe_label = Label("", "caption", card2, word_wrap=True)
        self.proxy_probe_label.hide()
        c2.addWidget(self.proxy_probe_label)

        self.set_proxy_edit = QLineEdit(card2)
        self.set_proxy_edit.setPlaceholderText("留空直连，或填代理前缀如 https://gh-proxy.org/")
        c2.addWidget(self.set_proxy_edit)

        c2.addWidget(Label("GitHub Personal Access Token（可选）", "strong", card2))
        token_row = QHBoxLayout()
        token_row.setSpacing(8)
        self.set_token_edit = QLineEdit(card2)
        self.set_token_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.set_token_edit.setPlaceholderText("留空为匿名访问（60 次/时）；填写后提升至 5000 次/时")
        self.token_toggle_btn = Button("显示", variant="subtle", size="small", parent=card2)
        self.token_toggle_btn.clicked.connect(self._toggle_token_visibility)
        token_row.addWidget(self.set_token_edit, 1)
        token_row.addWidget(self.token_toggle_btn)
        c2.addLayout(token_row)
        c2.addWidget(
            Label(
                "令牌仅发送至官方 api.github.com，绝不会转发给任何第三方代理节点；未填令牌时也会通过 ETag 缓存与免 API 回退节省额度。",
                "caption",
                card2,
                word_wrap=True,
            )
        )

        c2.addWidget(Label("在线插件清单 URL（每行一个，按顺序自动回退）", "strong", card2))
        self.set_registry_urls = QPlainTextEdit(card2)
        self.set_registry_urls.setFixedHeight(90)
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

        # Card 3: Saved custom GitHub repositories
        card_custom = Card(contents)
        cc = QVBoxLayout(card_custom)
        cc.setContentsMargins(20, 18, 20, 18)
        cc.setSpacing(10)
        cc.addWidget(Label("已收藏的自定义仓库", "title", card_custom))
        cc.addWidget(
            Label(
                "通过「GitHub 添加」收藏的仓库会出现在插件商店中，方便日后一键重装或拉取更新。",
                "caption",
                card_custom,
                word_wrap=True,
            )
        )
        self.custom_repos_layout = QVBoxLayout()
        self.custom_repos_layout.setSpacing(6)
        cc.addLayout(self.custom_repos_layout)
        layout.addWidget(card_custom)

        # Card 4: About Plugin Workshop & Self-Update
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
        self.self_update_btn.clicked.connect(self._on_self_update)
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

    def load_from_config(self) -> None:
        """Populate every settings input widget from :attr:`config`."""
        idx = self.set_sidebar_combo.findData(self.config.sidebar_mode)
        self.set_sidebar_combo.setCurrentIndex(idx if idx >= 0 else 0)

        c_idx = self.set_channel_combo.findData(self.config.default_update_channel)
        self.set_channel_combo.setCurrentIndex(c_idx if c_idx >= 0 else 0)

        self.set_auto_switch.setChecked(bool(self.config.get("auto_check_updates", True)))

        self._select_proxy_value(self.config.github_proxy)
        self.set_token_edit.setText(self.config.github_token)

        urls = self.config.get("registry_urls") or DEFAULT_REGISTRY_URLS
        self.set_registry_urls.setPlainText("\n".join(urls))
        self.refresh_custom_repos()

    def _select_proxy_value(self, proxy: str) -> None:
        """Sync both proxy preset combo and free-text edit to ``proxy``."""
        preset_idx = self.set_proxy_preset.findData(proxy)
        self.set_proxy_preset.blockSignals(True)
        if preset_idx >= 0:
            self.set_proxy_preset.setCurrentIndex(preset_idx)
        else:
            self.set_proxy_preset.setCurrentIndex(self.set_proxy_preset.count() - 1)
        self.set_proxy_preset.blockSignals(False)
        self.set_proxy_edit.setText(proxy)

    def apply_probe_results(self, results: list[dict[str, Any]]) -> None:
        """Display latency probe results and auto-select the fastest reachable node."""
        if not results:
            self.proxy_probe_label.setText("未获取到测速结果。")
            self.proxy_probe_label.show()
            return
        parts = [
            f"{item['label']}: {item['latency_ms']}ms" if item["ok"] else f"{item['label']}: 不可达"
            for item in results
        ]
        best = next((item for item in results if item["ok"]), None)
        if best is not None:
            self._select_proxy_value(best["prefix"])
            self.config.set("github_proxy", best["prefix"])
            summary = f"已自动优选「{best['label']}」（{best['latency_ms']}ms） · " + " | ".join(parts)
        else:
            summary = "全部节点均暂不可达：" + " | ".join(parts)
        self.proxy_probe_label.setText(summary)
        self.proxy_probe_label.show()

    def set_busy(self, *, write_busy: bool, check_busy: bool, probe_busy: bool) -> None:
        """Update button states for write, check, and probe lanes."""
        self._write_busy = write_busy
        self._check_busy = check_busy
        self._probe_busy = probe_busy
        self.probe_proxy_btn.setEnabled(not probe_busy)
        self.probe_proxy_btn.setText("测速中…" if probe_busy else "测速优选")

    def refresh_custom_repos(self) -> None:
        """Rebuild the saved custom repositories list."""
        while self.custom_repos_layout.count():
            item = self.custom_repos_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().hide()
                item.widget().deleteLater()

        repos = self.config.custom_repos
        if not repos:
            self.custom_repos_layout.addWidget(Label("暂无已收藏的自定义仓库。", "caption", self))
            return

        for item in repos:
            row = Card(self, look="inset")
            rl = QHBoxLayout(row)
            rl.setContentsMargins(12, 8, 12, 8)
            rl.setSpacing(8)
            name = str(item.get("script_name") or item.get("file_name") or "")
            repo = str(item.get("repository") or "")
            branch = str(item.get("default_branch") or "main")
            rl.addWidget(Label(name, "strong", row))
            rl.addWidget(Label(f"{repo} ({branch})", "caption", row))
            rl.addStretch(1)
            rm_btn = Button("移除", "trash", "subtle", "small", parent=row)
            ident = str(item.get("file_name") or repo)
            rm_btn.clicked.connect(lambda _=False, key=ident: self._on_remove_custom_repo(key))
            rl.addWidget(rm_btn)
            self.custom_repos_layout.addWidget(row)

    def refresh_self_about_card(
        self,
        *,
        self_entry: dict[str, Any] | None,
        installed_count: int,
        pending: dict[str, Any] | None,
        update_info: dict[str, Any] | None,
        update_error: str | None,
    ) -> None:
        """Update the Workshop About & Self-Update card."""
        entry = self_entry or {}
        plugin_root = Path(__file__).resolve().parents[1]
        version = str(entry.get("version") or plugin_manifest_meta(plugin_root).get("version") or "")
        self.self_version_pill.setText(format_version(version) or format_version(__version__))
        if pending is not None:
            msg, _tone = pending_change_text(pending)
            self.self_status_label.setText(msg)
            locked = pending.get("phase") not in ("pending", "failed")
            self.self_update_btn.setText("取消待生效更新")
            self.self_update_btn.set_icon("x")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._write_busy and not locked)
        elif update_info and update_info.get("has_update"):
            label = update_info.get("latest_label", "")
            self.self_status_label.setText(f"发现插件工坊新版本：{label}（下载后重启 OK-WW 生效）")
            self.self_update_btn.setText(f"更新工坊到 {label}")
            self.self_update_btn.set_icon("download")
            self.self_update_btn.set_variant("primary")
            self.self_update_btn.setEnabled(not self._write_busy)
        elif update_error:
            self.self_status_label.setText(f"工坊更新检查失败：{update_error}")
            self.self_update_btn.setText("重试检查更新")
            self.self_update_btn.set_icon("refresh")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._check_busy and not self._write_busy)
        else:
            self.self_status_label.setText(
                f"当前管理 {installed_count} 个已安装插件 · 仓库：{DEFAULT_WORKSHOP_REPO}"
            )
            self.self_update_btn.setText("检查工坊更新")
            self.self_update_btn.set_icon("refresh")
            self.self_update_btn.set_variant("secondary")
            self.self_update_btn.setEnabled(not self._check_busy and not self._write_busy)

    def _toggle_token_visibility(self) -> None:
        """Toggle masked/plain display of the GitHub token input field."""
        hidden = self.set_token_edit.echoMode() == QLineEdit.EchoMode.Password
        self.set_token_edit.setEchoMode(QLineEdit.EchoMode.Normal if hidden else QLineEdit.EchoMode.Password)
        self.token_toggle_btn.setText("隐藏" if hidden else "显示")

    def _on_proxy_preset_changed(self) -> None:
        """Fill the proxy prefix input when a preset is selected."""
        data = self.set_proxy_preset.currentData()
        if data != "__custom__":
            self.set_proxy_edit.setText(str(data or ""))

    def _reset_registry_urls(self) -> None:
        """Restore the default online registry URLs in the text editor."""
        self.set_registry_urls.setPlainText("\n".join(DEFAULT_REGISTRY_URLS))

    def _save_settings(self) -> None:
        """Persist all edited settings to :attr:`config` and notify the coordinator."""
        sidebar_mode = str(self.set_sidebar_combo.currentData() or SIDEBAR_MODE_TASKS_ONLY)
        channel = str(self.set_channel_combo.currentData() or UPDATE_CHANNEL_RELEASE)
        proxy = self.set_proxy_edit.text().strip()
        token = self.set_token_edit.text().strip()
        raw_urls = [line.strip() for line in self.set_registry_urls.toPlainText().splitlines() if line.strip()]
        if not raw_urls:
            raw_urls = list(DEFAULT_REGISTRY_URLS)

        self.config.set("sidebar_mode", sidebar_mode, save=False)
        self.config.set("default_update_channel", channel, save=False)
        self.config.set("github_proxy", proxy, save=False)
        self.config.set("github_token", token, save=False)
        self.config.set("registry_urls", raw_urls, save=False)
        self.config.set("auto_check_updates", bool(self.set_auto_switch.isChecked()), save=True)
        self._on_settings_saved()
