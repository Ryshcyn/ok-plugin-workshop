"""Persistent configuration for OK-WW Plugin Workshop.

Settings are stored inside OK-WW's config directory (when running inside OK-WW)
or a local JSON file next to the plugin so they survive plugin updates via
``stage_plugin_update`` without getting wiped when the plugin folder is replaced.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path
from typing import Any

PLUGIN_DIR = Path(__file__).resolve().parent
PLUGIN_NAMESPACE = "ok_plugin_workshop"

DEFAULT_WORKSHOP_REPO = "Ryshcyn/ok-plugin-workshop"
DEFAULT_REGISTRY_URLS = [
    f"https://raw.githubusercontent.com/{DEFAULT_WORKSHOP_REPO}/main/registry.json",
    f"https://cdn.jsdelivr.net/gh/{DEFAULT_WORKSHOP_REPO}@main/registry.json",
]

PROXY_PRESETS: list[tuple[str, str]] = [
    ("直连 GitHub（无代理）", ""),
    ("gh-proxy.org", "https://gh-proxy.org/"),
    ("ghfast.top", "https://ghfast.top/"),
    ("mirror.ghproxy.com", "https://mirror.ghproxy.com/"),
]

# Sidebar folding policies:
#   - "tasks_only": fold task-only plugins into Plugin Workshop; keep custom-tab plugins on sidebar (default)
#   - "all": fold all other installed plugins into Plugin Workshop
#   - "none": keep all plugins' sidebar items visible
SIDEBAR_MODE_TASKS_ONLY = "tasks_only"
SIDEBAR_MODE_ALL = "all"
SIDEBAR_MODE_NONE = "none"
VALID_SIDEBAR_MODES = (SIDEBAR_MODE_TASKS_ONLY, SIDEBAR_MODE_ALL, SIDEBAR_MODE_NONE)

UPDATE_CHANNEL_RELEASE = "release"
UPDATE_CHANNEL_BRANCH = "branch"
VALID_UPDATE_CHANNELS = (UPDATE_CHANNEL_RELEASE, UPDATE_CHANNEL_BRANCH)

DEFAULT_SETTINGS: dict[str, Any] = {
    "registry_urls": list(DEFAULT_REGISTRY_URLS),
    "github_proxy": "",
    "sidebar_mode": SIDEBAR_MODE_TASKS_ONLY,
    "default_update_channel": UPDATE_CHANNEL_RELEASE,
    "auto_check_updates": True,
    # Per-plugin sidebar override: {namespace: "pinned" | "folded"}
    "sidebar_overrides": {},
    # Per-plugin update channel override: {namespace: "release" | "branch"}
    "plugin_channels": {},
    # User-added custom repositories persisted alongside registry entries
    "custom_repos": [],
    # Last selected plugin in Installed view
    "last_selected_plugin": "",
}


def default_config_path() -> Path:
    """Return a durable path outside ``ok_import/ok_plugin_workshop`` so updates keep settings."""
    try:
        from ok.core.script_packager import get_ok_import_folder
        import_root = Path(get_ok_import_folder()).resolve()
        # Store alongside ok_import in working/configs/ if possible.
        configs_dir = import_root.parent / "configs"
        if configs_dir.exists() or import_root.parent.exists():
            return configs_dir / f"{PLUGIN_NAMESPACE}_settings.json"
    except Exception:
        pass
    return Path(os.getcwd()) / "configs" / f"{PLUGIN_NAMESPACE}_settings.json"


class WorkshopConfig:
    """Simple JSON-backed config store with atomic writes and safe defaults."""

    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else default_config_path()
        self.data: dict[str, Any] = copy.deepcopy(DEFAULT_SETTINGS)
        self.load()

    def load(self) -> dict[str, Any]:
        merged = copy.deepcopy(DEFAULT_SETTINGS)
        try:
            if self.path.is_file():
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    merged.update(raw)
        except (OSError, ValueError, TypeError):
            pass

        # Sanitize critical fields
        if merged.get("sidebar_mode") not in VALID_SIDEBAR_MODES:
            merged["sidebar_mode"] = SIDEBAR_MODE_TASKS_ONLY
        if merged.get("default_update_channel") not in VALID_UPDATE_CHANNELS:
            merged["default_update_channel"] = UPDATE_CHANNEL_RELEASE
        if not isinstance(merged.get("registry_urls"), list) or not merged["registry_urls"]:
            merged["registry_urls"] = list(DEFAULT_REGISTRY_URLS)
        if not isinstance(merged.get("sidebar_overrides"), dict):
            merged["sidebar_overrides"] = {}
        if not isinstance(merged.get("plugin_channels"), dict):
            merged["plugin_channels"] = {}
        if not isinstance(merged.get("custom_repos"), list):
            merged["custom_repos"] = []
        merged["github_proxy"] = normalize_proxy_prefix(str(merged.get("github_proxy") or ""))
        self.data = merged
        return self.data

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    def get(self, key: str, default: Any = None) -> Any:
        return self.data.get(key, default)

    def set(self, key: str, value: Any, *, save: bool = True) -> None:
        if key == "github_proxy":
            value = normalize_proxy_prefix(str(value or ""))
        elif key == "sidebar_mode" and value not in VALID_SIDEBAR_MODES:
            raise ValueError(f"Unsupported sidebar_mode: {value!r}")
        elif key == "default_update_channel" and value not in VALID_UPDATE_CHANNELS:
            raise ValueError(f"Unsupported update channel: {value!r}")
        self.data[key] = value
        if save:
            self.save()

    @property
    def github_proxy(self) -> str:
        return str(self.data.get("github_proxy") or "")

    @property
    def sidebar_mode(self) -> str:
        return str(self.data.get("sidebar_mode") or SIDEBAR_MODE_TASKS_ONLY)

    @property
    def default_update_channel(self) -> str:
        return str(self.data.get("default_update_channel") or UPDATE_CHANNEL_RELEASE)

    def sidebar_override(self, namespace: str) -> str | None:
        value = self.data.get("sidebar_overrides", {}).get(namespace)
        return value if value in ("pinned", "folded") else None

    def set_sidebar_override(self, namespace: str, state: str | None) -> None:
        overrides = dict(self.data.get("sidebar_overrides", {}))
        if state in ("pinned", "folded"):
            overrides[namespace] = state
        else:
            overrides.pop(namespace, None)
        self.data["sidebar_overrides"] = overrides
        self.save()

    def plugin_channel(self, namespace: str) -> str:
        value = self.data.get("plugin_channels", {}).get(namespace)
        if value in VALID_UPDATE_CHANNELS:
            return value
        return self.default_update_channel

    def set_plugin_channel(self, namespace: str, channel: str | None) -> None:
        channels = dict(self.data.get("plugin_channels", {}))
        if channel in VALID_UPDATE_CHANNELS:
            channels[namespace] = channel
        else:
            channels.pop(namespace, None)
        self.data["plugin_channels"] = channels
        self.save()


def normalize_proxy_prefix(prefix: str) -> str:
    """Normalize a GitHub proxy prefix so joining with ``https://...`` is predictable."""
    cleaned = (prefix or "").strip()
    if not cleaned:
        return ""
    if not cleaned.startswith(("http://", "https://")):
        cleaned = "https://" + cleaned
    if not cleaned.endswith("/"):
        cleaned += "/"
    return cleaned
