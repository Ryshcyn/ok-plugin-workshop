"""Shared formatting and metadata helpers for Plugin Workshop UI views."""
from __future__ import annotations

from pathlib import Path
from typing import Any


def is_trigger_task(task) -> bool:
    """Return ``True`` if ``task`` is an OK-WW ``TriggerTask`` instance."""
    try:
        from ok.task.task import TriggerTask
        return isinstance(task, TriggerTask)
    except Exception:
        return False


def format_version(version: str) -> str:
    """Format a plugin version string with a leading ``v`` when appropriate."""
    cleaned = str(version or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(("v", "V")) or "@" in cleaned:
        return cleaned
    return f"v{cleaned}"


def format_bytes(num_bytes: int) -> str:
    """Format a byte count into a human-readable KB/MB string."""
    size = max(0, int(num_bytes or 0))
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size / 1024:.1f} KB"
    return f"{size / (1024 * 1024):.1f} MB"


def format_download_progress(label: str, downloaded: int, total: int, prefix: str = "") -> str:
    """Format a live download status string for the top bar."""
    lead = f"{prefix}正在下载 {label}…" if prefix else f"正在下载 {label}…"
    if total > 0:
        pct = min(100, int((downloaded * 100) / total))
        return f"{lead} {format_bytes(downloaded)} / {format_bytes(total)} ({pct}%)"
    if downloaded > 0:
        return f"{lead} {format_bytes(downloaded)}"
    return lead


def pending_change_text(change: dict[str, Any]) -> tuple[str, str]:
    """Map a ``plugin_staging`` operation dict to ``(message, tone)``."""
    phase = change.get("phase", "")
    if phase in ("failed", "recovery"):
        return f"变更失败：{change.get('error', '')}", "danger"
    if phase == "rollback":
        return "上次更新加载失败，重启 OK-WW 后自动回滚。", "danger"
    if phase == "committed":
        return "旧版本备份待清理，重启后完成。", "warning"
    if change.get("action") == "delete":
        return "已计划卸载，重启 OK-WW 后生效。", "warning"
    ver = format_version(str(change.get("version") or ""))
    return f"更新已下载{(' ' + ver) if ver else ''}，重启 OK-WW 后生效。", "warning"


def plugin_manifest_meta(folder: str | Path) -> dict[str, Any]:
    """Safely load a plugin folder's ``manifest.json`` dictionary."""
    try:
        from ok.core.script_packager import load_manifest
        return load_manifest(str(folder)) or {}
    except Exception:
        return {}
