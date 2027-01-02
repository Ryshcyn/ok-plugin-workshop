"""Safe sidebar folding and custom-page embedding coordinator for OK-WW.

Design invariants:
1. Never suppresses ``ImportedTabs._create()`` or ``finish_plugin_update()``, so
   OK-WW's atomic plugin staging and rollback checks remain 100% intact.
2. Never hides ``ok_plugin_workshop`` itself.
3. Folded plugins simply hide their sidebar ``NavItem`` in ``MainWindow.navigation``;
   unfolding or disposing the workshop restores every hidden ``NavItem`` cleanly.
4. Custom-tab widgets (e.g., 队伍工坊 ``CharacterCodeTab``) can be jumped to OR
   temporarily embedded inside Plugin Workshop and safely returned to
   ``MainWindow.stack`` when switched away or disposed.
"""
from __future__ import annotations

import functools
from typing import Any

from .workshop_config import (
    PLUGIN_NAMESPACE,
    SIDEBAR_MODE_ALL,
    SIDEBAR_MODE_NONE,
    SIDEBAR_MODE_TASKS_ONLY,
    WorkshopConfig,
)

_HOOK_MARKER = "_ok_plugin_workshop_sidebar_hooked"


def should_fold_plugin(
    namespace: str,
    *,
    has_tasks: bool,
    has_custom_tabs: bool,
    sidebar_mode: str,
    override: str | None = None,
) -> bool:
    """Decide whether ``namespace`` should be folded off the main sidebar."""
    if namespace == PLUGIN_NAMESPACE:
        return False
    if override == "pinned":
        return False
    if override == "folded":
        return True
    if sidebar_mode == SIDEBAR_MODE_NONE:
        return False
    if sidebar_mode == SIDEBAR_MODE_ALL:
        return True
    return has_tasks and not has_custom_tabs


def compute_embedded_splitter_sizes(total_width: int) -> list[int]:
    """Compute proportional two-pane splitter widths for an embedded custom tab."""
    usable = max(540, int(total_width or 0))
    left = max(180, min(260, int(usable * 0.28)))
    right = max(320, usable - left)
    return [left, right]


class SidebarManager:
    """Coordinates sidebar visibility and optional custom-page embedding inside OK-WW."""

    def __init__(self, config: WorkshopConfig, workshop_widget=None):
        """Initialize the sidebar manager for the given workshop config and page widget."""
        self.config = config
        self.workshop_widget = workshop_widget
        self._hidden_keys: set[str] = set()
        self._embedded_widget = None
        self._embedded_namespace: str | None = None
        self._embedded_host = None
        self._embedded_restore_ops: list[Any] = []
        self._nav_connected = False

    @staticmethod
    def _main_window():
        """Return OK-WW's active ``MainWindow`` instance if available."""
        try:
            from ok import og
            return getattr(og, "main_window", None)
        except Exception:
            return None

    @staticmethod
    def _controller(window):
        """Return the ``ImportedTabs`` controller attached to ``window``."""
        return getattr(window, "_imported_tab_controller", None) if window is not None else None

    def install_hook(self) -> None:
        """Attach a post-refresh hook to ``ImportedTabs.refresh`` so hot-loaded plugins obey folding."""
        try:
            from PySide6.QtCore import QTimer
            from ok.ui.qt.plugins.imported_tabs import ImportedTabs
        except Exception:
            return

        manager_ref = self
        if not getattr(ImportedTabs, _HOOK_MARKER, False):
            original_refresh = ImportedTabs.refresh

            @functools.wraps(original_refresh)
            def _wrapped_refresh(ctrl, *args, **kwargs):
                result = original_refresh(ctrl, *args, **kwargs)
                active_mgr = getattr(ImportedTabs, "_ok_plugin_workshop_active_manager", None)
                if active_mgr is not None:
                    try:
                        QTimer.singleShot(0, active_mgr.sync)
                    except Exception:
                        active_mgr.sync()
                return result

            ImportedTabs.refresh = _wrapped_refresh
            setattr(ImportedTabs, _HOOK_MARKER, True)

        setattr(ImportedTabs, "_ok_plugin_workshop_active_manager", manager_ref)
        window = self._main_window()
        nav = getattr(window, "navigation", None) if window is not None else None
        if nav is not None and not self._nav_connected:
            try:
                nav.current_changed.connect(self._on_nav_changed)
                self._nav_connected = True
            except Exception:
                pass

    def _on_nav_changed(self, key: str) -> None:
        """Return an embedded custom page to ``MainWindow.stack`` if clicked on the sidebar."""
        target = self._embedded_widget
        if target is None:
            return
        try:
            from shiboken6 import isValid
            if isValid(target) and target.objectName() == key:
                self.restore_embedded()
                window = self._main_window()
                if window is not None and isValid(window):
                    window.stack.setCurrentWidget(target)
                    target.show()
        except Exception:
            pass

    def plugin_widgets(self, namespace: str) -> tuple[Any, list[Any]]:
        """Return ``(task_tab_or_None, [custom_tab_widgets...])`` for an imported plugin."""
        window = self._main_window()
        if window is None:
            return None, []
        task_tab = getattr(window, "imported_tabs", {}).get(namespace)
        ctrl = self._controller(window)
        custom_widgets = list(getattr(ctrl, "custom_tabs", {}).get(namespace, [])) if ctrl is not None else []
        return task_tab, custom_widgets

    def is_folded(self, namespace: str) -> bool:
        """Return ``True`` if ``namespace`` should currently be folded off the sidebar."""
        try:
            from ok import og
            entry = og.task_manager.imported_scripts.get(namespace, {})
        except Exception:
            entry = {}
        tasks = [t for t in entry.get("tasks", ()) if getattr(t, "visible", True)]
        custom_tabs = list(entry.get("custom_tabs", ()))
        if not custom_tabs:
            custom_tabs = [t for t in tasks if callable(getattr(t, "create_import_page", None))]
        return should_fold_plugin(
            namespace,
            has_tasks=bool(tasks),
            has_custom_tabs=bool(custom_tabs),
            sidebar_mode=self.config.sidebar_mode,
            override=self.config.sidebar_override(namespace),
        )

    def sync(self) -> None:
        """Apply current sidebar folding policy to all imported plugins' navigation items."""
        window = self._main_window()
        if window is None:
            return
        nav = getattr(window, "navigation", None)
        if nav is None:
            return
        try:
            from shiboken6 import isValid
            from ok import og
            imported = dict(og.task_manager.imported_scripts)
        except Exception:
            return

        desired_hidden: set[str] = set()
        for namespace in imported:
            if namespace == PLUGIN_NAMESPACE:
                continue
            folded = self.is_folded(namespace)
            task_tab, custom_widgets = self.plugin_widgets(namespace)
            for widget in ([task_tab] if task_tab is not None else []) + custom_widgets:
                if widget is None or not isValid(widget):
                    continue
                key = widget.objectName()
                if not key or not nav.has_item(key):
                    continue
                if folded:
                    desired_hidden.add(key)

        for key in list(self._hidden_keys - desired_hidden):
            if nav.has_item(key):
                nav.item(key).setVisible(True)
            self._hidden_keys.discard(key)

        current_key = nav.current_key()
        for key in desired_hidden:
            if nav.has_item(key):
                nav.item(key).setVisible(False)
                self._hidden_keys.add(key)

        if current_key in desired_hidden and self.workshop_widget is not None and isValid(self.workshop_widget):
            if window.stack.indexOf(self.workshop_widget) >= 0:
                window.switch_to(self.workshop_widget)

        nav.update()

    def open_plugin_page(self, namespace: str) -> bool:
        """Navigate ``MainWindow`` to the plugin's custom tab (or task tab if no custom tab)."""
        window = self._main_window()
        if window is None:
            return False
        try:
            from shiboken6 import isValid
        except Exception:
            return False
        self.restore_embedded()
        task_tab, custom_widgets = self.plugin_widgets(namespace)
        target = next((w for w in custom_widgets if w is not None and isValid(w)), None) or task_tab
        if target is None or not isValid(target):
            return False
        if window.stack.indexOf(target) < 0:
            window.stack.addWidget(target)
        window.switch_to(target)
        return True

    def _adapt_embedded_widget(self, widget, host_widget=None) -> None:
        """Apply reversible compact-layout adaptations so full-page tabs fit cleanly inside Workshop."""
        self._embedded_restore_ops = []
        try:
            from PySide6.QtCore import Qt
            from PySide6.QtWidgets import QPlainTextEdit, QSplitter
        except Exception:
            return

        vbox = getattr(widget, "vBoxLayout", None)
        if vbox is not None:
            orig_margins = vbox.contentsMargins()
            orig_align = vbox.alignment()
            vbox.setContentsMargins(10, 8, 10, 8)
            vbox.setAlignment(Qt.AlignmentFlag(0))
            self._embedded_restore_ops.append(
                lambda v=vbox, m=orig_margins, a=orig_align: (v.setContentsMargins(m), v.setAlignment(a))
            )

        for editor in widget.findChildren(QPlainTextEdit):
            orig_min_h = editor.minimumHeight()
            if orig_min_h > 160:
                editor.setMinimumHeight(160)
                self._embedded_restore_ops.append(
                    lambda e=editor, h=orig_min_h: e.setMinimumHeight(h)
                )

        for attr in ("_ok_workshop_update_button", "_ok_workshop_update_label"):
            extra = getattr(widget, attr, None)
            if extra is not None and not extra.isHidden():
                extra.hide()
                self._embedded_restore_ops.append(lambda w=extra: w.show())

        try:
            host_width = host_widget.width() if host_widget is not None else 0
            target_sizes = compute_embedded_splitter_sizes(host_width or widget.width() or 720)
            for splitter in widget.findChildren(QSplitter):
                if splitter.count() == 2:
                    orig_sizes = list(splitter.sizes())
                    splitter.setSizes(target_sizes)
                    if any(orig_sizes):
                        self._embedded_restore_ops.append(
                            lambda s=splitter, sz=orig_sizes: s.setSizes(sz)
                        )
        except Exception:
            pass

    def embed_custom_page(self, namespace: str, host_layout) -> Any | None:
        """Temporarily embed a plugin's primary custom-tab widget into ``host_layout``."""
        try:
            from shiboken6 import isValid
        except Exception:
            return None
        if self._embedded_namespace == namespace and self._embedded_widget is not None and isValid(self._embedded_widget):
            return self._embedded_widget
        self.restore_embedded()
        window = self._main_window()
        if window is None:
            return None
        _task_tab, custom_widgets = self.plugin_widgets(namespace)
        widget = next((w for w in custom_widgets if w is not None and isValid(w)), None)
        if widget is None:
            return None
        if window.stack.indexOf(widget) >= 0:
            window.stack.removeWidget(widget)
        host_widget = host_layout.parentWidget()
        self._adapt_embedded_widget(widget, host_widget=host_widget)
        widget.setParent(host_widget)
        host_layout.addWidget(widget, 1)
        widget.show()
        self._embedded_widget = widget
        self._embedded_namespace = namespace
        self._embedded_host = host_layout
        return widget

    def restore_embedded(self) -> None:
        """Return any embedded custom-tab widget back to ``MainWindow.stack`` and undo adaptations."""
        widget = self._embedded_widget
        host = self._embedded_host
        restore_ops = list(self._embedded_restore_ops)
        self._embedded_widget = None
        self._embedded_namespace = None
        self._embedded_host = None
        self._embedded_restore_ops = []
        if widget is None:
            return
        try:
            from shiboken6 import isValid
            if not isValid(widget):
                return
            for fn in restore_ops:
                try:
                    fn()
                except Exception:
                    pass
            if host is not None:
                host.removeWidget(widget)
            window = self._main_window()
            if window is not None and isValid(window) and window.stack.indexOf(widget) < 0:
                widget.hide()
                window.stack.addWidget(widget)
        except Exception:
            pass

    def restore_all(self) -> None:
        """Unhide every sidebar item hidden by Plugin Workshop, disconnect hooks, and restore widgets."""
        self.restore_embedded()
        try:
            from ok.ui.qt.plugins.imported_tabs import ImportedTabs
            if getattr(ImportedTabs, "_ok_plugin_workshop_active_manager", None) is self:
                setattr(ImportedTabs, "_ok_plugin_workshop_active_manager", None)
        except Exception:
            pass
        window = self._main_window()
        nav = getattr(window, "navigation", None) if window is not None else None
        if nav is not None:
            if self._nav_connected:
                try:
                    nav.current_changed.disconnect(self._on_nav_changed)
                except Exception:
                    pass
                self._nav_connected = False
            for key in list(self._hidden_keys):
                try:
                    if nav.has_item(key):
                        nav.item(key).setVisible(True)
                except Exception:
                    pass
            nav.update()
        self._hidden_keys.clear()
