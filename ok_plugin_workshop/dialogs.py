"""Modal dialogs used by OK-WW Plugin Workshop."""
from __future__ import annotations

from typing import Any, Callable

from PySide6.QtCore import QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QCheckBox, QHBoxLayout, QLineEdit, QPlainTextEdit, QVBoxLayout, QWidget

from ok.ui.qt.kit.buttons import Button
from ok.ui.qt.kit.cards import Card
from ok.ui.qt.kit.dialogs import Dialog
from ok.ui.qt.kit.feedback import Pill
from ok.ui.qt.kit.inputs import ComboBox
from ok.ui.qt.kit.labels import Label

from .ui_helpers import format_bytes, pending_change_text
from .workshop_config import UPDATE_CHANNEL_BRANCH, UPDATE_CHANNEL_RELEASE


class AddGitHubPluginDialog(Dialog):
    """Dialog to install or update any plugin by GitHub URL / ``owner/repo``."""

    def __init__(self, default_channel: str = UPDATE_CHANNEL_RELEASE, parent: QWidget | None = None):
        """Construct the Add-from-GitHub modal dialog."""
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

        self.save_to_store_check = QCheckBox("安装成功后收藏到「插件商店」自定义列表", self.panel)
        self.save_to_store_check.setChecked(True)

        self.body.addWidget(Label("GitHub 仓库地址", "strong", self.panel))
        self.body.addWidget(self.repo_edit)
        self.body.addWidget(Label("下载方式", "strong", self.panel))
        self.body.addWidget(self.channel_combo)
        self.body.addWidget(Label("Git 分支（可选）", "secondary", self.panel))
        self.body.addWidget(self.branch_edit)
        self.body.addWidget(Label("仓库内子目录（可选）", "secondary", self.panel))
        self.body.addWidget(self.subdir_edit)
        self.body.addWidget(self.save_to_store_check)

        self.ok_button.setEnabled(False)
        self.repo_edit.textChanged.connect(lambda text: self.ok_button.setEnabled(bool(text.strip())))
        QTimer.singleShot(0, self.repo_edit.setFocus)

    def values(self) -> dict[str, Any]:
        """Return user-entered repository options as a dictionary."""
        return {
            "repository": self.repo_edit.text().strip(),
            "mode": str(self.channel_combo.currentData() or "auto"),
            "branch": self.branch_edit.text().strip(),
            "subdir": self.subdir_edit.text().strip(),
            "save_to_store": bool(self.save_to_store_check.isChecked()),
        }


class ReleaseAssetDialog(Dialog):
    """Dialog allowing the user to pick one archive asset when a Release ships multiple files."""

    def __init__(self, plugin_name: str, assets: list[dict[str, Any]], parent: QWidget | None = None):
        """Construct the Release asset picker dialog."""
        super().__init__(
            parent,
            f"选择安装包 · {plugin_name}",
            message="该 Release 包含多个压缩包资产，请选择要下载安装的文件：",
            ok_text="下载所选文件",
            cancel_text="取消",
            width=500,
        )
        self._assets = list(assets)
        self.asset_combo = ComboBox(parent=self.panel)
        for asset in self._assets:
            size_str = f"  ({format_bytes(asset.get('size', 0))})" if asset.get("size") else ""
            self.asset_combo.addItem(f"{asset.get('name', '')}{size_str}", userData=asset)
        self.body.addWidget(self.asset_combo)

    def selected_asset(self) -> dict[str, Any] | None:
        """Return the currently selected asset dictionary."""
        idx = self.asset_combo.currentIndex()
        if 0 <= idx < len(self._assets):
            return self._assets[idx]
        return None


class ReleaseNotesDialog(Dialog):
    """Read-only modal viewer displaying GitHub Release notes or latest commit details."""

    def __init__(
        self,
        plugin_name: str,
        update_info: dict[str, Any],
        *,
        can_update: bool = False,
        parent: QWidget | None = None,
    ):
        """Construct the Release Notes dialog for ``plugin_name``."""
        tag = str(update_info.get("latest_label") or update_info.get("release_name") or "")
        published = str(update_info.get("published_at") or "")
        subtitle = f"版本：{tag}" + (f" · 发布于 {published[:10]}" if len(published) >= 10 else "")
        if update_info.get("via_fallback"):
            subtitle += " · 经代理页面探测"
        super().__init__(
            parent,
            f"更新日志 · {plugin_name}",
            message=subtitle,
            ok_text="立即更新" if can_update else "关闭",
            cancel_text="取消" if can_update else None,
            width=560,
        )
        if not can_update:
            self.set_cancel_visible(False)

        html_url = str(update_info.get("html_url") or "")
        if html_url:
            web_btn = self.add_button("open_web", "在浏览器打开", variant="subtle")
            web_btn.clicked.connect(lambda: QDesktopServices.openUrl(QUrl(html_url)))

        notes = str(update_info.get("release_notes") or "").strip()
        if not notes:
            notes = str(update_info.get("detail") or "该版本未填写更新说明。")

        self.notes_view = QPlainTextEdit(self.panel)
        self.notes_view.setReadOnly(True)
        self.notes_view.setPlainText(notes)
        self.notes_view.setMinimumHeight(200)
        self.notes_view.setMaximumHeight(340)
        self.body.addWidget(self.notes_view)


class PendingChangesDialog(Dialog):
    """Summary dialog listing all staged plugin updates/deletions awaiting OK-WW restart."""

    def __init__(
        self,
        pending_map: dict[str, dict[str, Any]],
        on_cancel_one: Callable[[str], None],
        on_cancel_all: Callable[[], None],
        parent: QWidget | None = None,
    ):
        """Construct the pending-changes overview dialog."""
        super().__init__(
            parent,
            f"待生效变更 ({len(pending_map)})",
            message="以下插件更新或卸载已原子暂存，重启 OK-WW 后会自动应用（加载异常时自动回滚）：",
            ok_text="关闭",
            width=560,
        )
        self.set_cancel_visible(False)
        self._on_cancel_one = on_cancel_one
        self._on_cancel_all = on_cancel_all

        cancellable = [
            ns for ns, ch in pending_map.items() if ch.get("phase") in ("pending", "failed")
        ]
        if cancellable:
            cancel_all_btn = self.add_button("cancel_all", f"全部取消 ({len(cancellable)})", variant="danger")
            cancel_all_btn.clicked.connect(self._handle_cancel_all)

        for ns, change in sorted(pending_map.items()):
            row_card = Card(self.panel, look="inset")
            row_layout = QHBoxLayout(row_card)
            row_layout.setContentsMargins(12, 10, 12, 10)
            row_layout.setSpacing(10)

            info_col = QVBoxLayout()
            info_col.setSpacing(2)
            title_row = QHBoxLayout()
            title_row.setSpacing(6)
            name = str(change.get("script_name") or ns)
            title_row.addWidget(Label(name, "strong", row_card))
            action_label = "计划卸载" if change.get("action") == "delete" else "待更新"
            msg, tone = pending_change_text(change)
            title_row.addWidget(Pill(action_label, tone, row_card))
            title_row.addStretch(1)
            info_col.addLayout(title_row)
            info_col.addWidget(Label(msg, "caption", row_card, word_wrap=True))
            row_layout.addLayout(info_col, 1)

            locked = change.get("phase") not in ("pending", "failed")
            cancel_btn = Button("取消", "x", "subtle", "small", parent=row_card)
            cancel_btn.setEnabled(not locked)
            cancel_btn.clicked.connect(lambda _=False, target=ns: self._handle_cancel_one(target))
            row_layout.addWidget(cancel_btn)
            self.body.addWidget(row_card)

    def _handle_cancel_one(self, namespace: str) -> None:
        """Cancel one pending change and close the dialog so state refreshes cleanly."""
        self._on_cancel_one(namespace)
        self.accept()

    def _handle_cancel_all(self) -> None:
        """Cancel all cancellable pending changes."""
        self._on_cancel_all()
