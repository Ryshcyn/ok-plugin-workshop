"""Plugin catalog/registry loader with online fetch, mirror fallback, and local bundled fallback."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .git_sources import USER_AGENT, apply_github_proxy, parse_github_repo
from .workshop_config import DEFAULT_REGISTRY_URLS, PLUGIN_DIR

BUNDLED_REGISTRY_PATH = PLUGIN_DIR / "bundled_registry.json"


def _requests():
    """Import ``requests`` lazily to avoid startup overhead."""
    import requests
    return requests


@dataclass
class RegistryPlugin:
    """Single plugin entry from the online/bundled registry or user custom list."""

    file_name: str
    script_name: str
    repository: str
    author: str = ""
    version: str = ""
    description: str = ""
    default_branch: str = "main"
    subdir: str = ""
    kind: str = "task"  # "task" | "page" | "hybrid"
    tags: list[str] = field(default_factory=list)
    homepage: str = ""
    asset_pattern: str = ""
    is_custom: bool = False

    @classmethod
    def from_dict(cls, raw: dict[str, Any], *, is_custom: bool = False) -> RegistryPlugin | None:
        """Parse and validate a raw catalog dictionary into a :class:`RegistryPlugin`."""
        if not isinstance(raw, dict):
            return None
        file_name = str(raw.get("file_name") or "").strip()
        repository = str(raw.get("repository") or "").strip()
        if not file_name or not repository:
            return None
        try:
            owner, repo, parsed_branch = parse_github_repo(repository)
        except ValueError:
            return None
        repo_slug = f"{owner}/{repo}"
        tags_raw = raw.get("tags") or []
        tags = [str(t).strip() for t in tags_raw if str(t).strip()] if isinstance(tags_raw, list) else []
        kind = str(raw.get("kind") or "task").strip().lower()
        if kind not in ("task", "page", "hybrid"):
            kind = "task"
        return cls(
            file_name=file_name,
            script_name=str(raw.get("script_name") or file_name).strip(),
            repository=repo_slug,
            author=str(raw.get("author") or owner).strip(),
            version=str(raw.get("version") or "").strip(),
            description=str(raw.get("description") or "").strip(),
            default_branch=str(raw.get("default_branch") or parsed_branch or "main").strip(),
            subdir=str(raw.get("subdir") or "").strip("/\\"),
            kind=kind,
            tags=tags,
            homepage=str(raw.get("homepage") or f"https://github.com/{repo_slug}").strip(),
            asset_pattern=str(raw.get("asset_pattern") or "").strip(),
            is_custom=bool(is_custom or raw.get("is_custom", False)),
        )


def parse_registry_payload(payload: Any) -> tuple[list[RegistryPlugin], str]:
    """Parse a registry JSON dict into ``(plugins, updated_at)``."""
    if not isinstance(payload, dict) or not isinstance(payload.get("plugins"), list):
        raise ValueError("插件清单格式无效：缺少 plugins 数组")
    plugins: list[RegistryPlugin] = []
    seen: set[str] = set()
    for item in payload["plugins"]:
        parsed = RegistryPlugin.from_dict(item)
        if parsed is not None and parsed.file_name not in seen:
            plugins.append(parsed)
            seen.add(parsed.file_name)
    updated_at = str(payload.get("updated_at") or "")
    return plugins, updated_at


def load_bundled_registry(path: Path | str | None = None) -> tuple[list[RegistryPlugin], str]:
    """Load the offline bundled registry JSON shipped inside the plugin directory."""
    target = Path(path) if path is not None else BUNDLED_REGISTRY_PATH
    if not target.is_file():
        return [], ""
    try:
        payload = json.loads(target.read_text(encoding="utf-8-sig"))
        return parse_registry_payload(payload)
    except Exception:
        return [], ""


def fetch_online_registry(
    urls: list[str] | tuple[str, ...] | None = None,
    *,
    proxy_prefix: str = "",
    timeout: tuple[int, int] = (4, 10),
    session=None,
) -> tuple[list[RegistryPlugin], str, str]:
    """Fetch the plugin registry from the first responsive URL.

    Returns ``(plugins, updated_at, source_label)``. Falls back to bundled registry if all fail.
    """
    client = session or _requests()
    candidate_urls: list[str] = []
    for url in (urls or DEFAULT_REGISTRY_URLS):
        cleaned = str(url or "").strip()
        if not cleaned:
            continue
        proxied = apply_github_proxy(cleaned, proxy_prefix)
        if proxied != cleaned and proxied not in candidate_urls:
            candidate_urls.append(proxied)
        if cleaned not in candidate_urls:
            candidate_urls.append(cleaned)

    errors: list[str] = []
    for url in candidate_urls:
        try:
            response = client.get(url, headers={"User-Agent": USER_AGENT}, timeout=timeout)
            response.raise_for_status()
            payload = response.json()
            plugins, updated_at = parse_registry_payload(payload)
            if plugins:
                return plugins, updated_at, url
        except Exception as error:
            errors.append(f"{url}: {error}")
            continue

    bundled, updated_at = load_bundled_registry()
    if bundled:
        return bundled, updated_at, "bundled"
    raise ValueError("无法加载插件清单：" + "; ".join(errors[-2:]))


def merge_registry_with_custom(
    plugins: list[RegistryPlugin],
    custom_repos: list[dict[str, Any]] | None = None,
) -> list[RegistryPlugin]:
    """Merge registry entries with user-added custom repositories (deduplicated by ``file_name``)."""
    by_id: dict[str, RegistryPlugin] = {p.file_name: p for p in plugins}
    result = list(plugins)
    for raw in custom_repos or []:
        parsed = RegistryPlugin.from_dict(raw, is_custom=True)
        if parsed is not None and parsed.file_name not in by_id:
            by_id[parsed.file_name] = parsed
            result.append(parsed)
    return result
