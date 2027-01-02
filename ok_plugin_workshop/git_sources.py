"""GitHub Release and Git Branch Snapshot download/repackage engine.

Supports:
1. GitHub Releases (`.okscript` / `.zip` release assets) with semantic version checks,
   optional `asset_pattern` matching, ETag conditional caching, optional Personal
   Access Token authentication, and proxyable web-page fallback when `api.github.com`
   is unreachable or rate-limited.
2. Git Branch Snapshots (`archive/refs/heads/<branch>.zip`) via plain HTTPS —
   no local `git` executable required — with commit SHA tracking and automatic
   repackaging when `manifest.json` lives inside a nested plugin subdirectory.
3. Optional GitHub proxy prefixes (e.g. `https://gh-proxy.org/`) with latency probing.
4. Download progress callbacks and full compatibility with OK-WW's
   `.ok-plugin-source.json` and `ok.core.plugin_staging`.
"""
from __future__ import annotations

import fnmatch
import html
import json
import re
import tempfile
import threading
import time
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable
from urllib.parse import unquote, urlparse

from .workshop_config import normalize_proxy_prefix

PLUGIN_SOURCE_FILE = ".ok-plugin-source.json"
MANIFEST_FILE = "manifest.json"
MAX_ARCHIVE_SIZE = 100 * 1024 * 1024
MAX_ARCHIVE_MEMBERS = 10_000
USER_AGENT = "ok-plugin-workshop/1.1"
API_CACHE_TTL_SECONDS = 300.0

_IGNORED_DIR_NAMES = {"__pycache__", ".git", ".github", ".pytest_cache", ".venv", "venv", "node_modules"}
_IGNORED_FILE_NAMES = {".DS_Store", "Thumbs.db"}
_IGNORED_SUFFIXES = {".pyc", ".pyo"}
_EXCLUDED_MANIFEST_ROOTS = {"tests", "test", "docs", "doc", "dist", "build", "examples", "example"}

_PROXYABLE_HOSTS = {"github.com", "raw.githubusercontent.com", "codeload.github.com"}

ProgressCallback = Callable[[int, int], None]


def _requests():
    """Import ``requests`` lazily to avoid startup overhead."""
    import requests
    return requests


def create_http_session():
    """Create a reusable ``requests.Session`` for connection pooling across calls."""
    return _requests().Session()


@dataclass
class _ApiCacheEntry:
    """In-memory cached response payload with optional ETag for 304 revalidation."""

    payload: Any
    etag: str
    fetched_at: float


class GitHubApiCache:
    """Thread-safe ETag and TTL cache for GitHub REST API GET requests."""

    def __init__(self, ttl_seconds: float = API_CACHE_TTL_SECONDS):
        """Initialize an empty API cache with the given soft TTL in seconds."""
        self.ttl_seconds = float(ttl_seconds)
        self._lock = threading.Lock()
        self._entries: dict[tuple[str, bool], _ApiCacheEntry] = {}

    def get(self, url: str, *, has_token: bool = False) -> _ApiCacheEntry | None:
        """Retrieve a cached entry regardless of expiration so ETag can be reused."""
        with self._lock:
            return self._entries.get((url, has_token))

    def get_fresh(self, url: str, *, has_token: bool = False) -> Any | None:
        """Return cached payload if present and within TTL, otherwise ``None``."""
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get((url, has_token))
            if entry is not None and (now - entry.fetched_at) < self.ttl_seconds:
                return entry.payload
        return None

    def put(self, url: str, payload: Any, *, etag: str = "", has_token: bool = False) -> None:
        """Store or refresh a cached API response."""
        with self._lock:
            self._entries[(url, has_token)] = _ApiCacheEntry(
                payload=payload,
                etag=etag,
                fetched_at=time.monotonic(),
            )

    def touch(self, url: str, *, has_token: bool = False) -> None:
        """Refresh the timestamp of an existing cache entry after a 304 response."""
        with self._lock:
            entry = self._entries.get((url, has_token))
            if entry is not None:
                entry.fetched_at = time.monotonic()

    def clear(self) -> None:
        """Remove all cached API entries."""
        with self._lock:
            self._entries.clear()


_API_CACHE = GitHubApiCache()


def clear_api_cache() -> None:
    """Clear the global GitHub API response cache."""
    _API_CACHE.clear()


def parse_github_repo(value: str) -> tuple[str, str, str | None]:
    """Parse ``owner/repo``, GitHub URL, or ``.../tree/<branch>`` into ``(owner, repo, branch)``."""
    raw = (value or "").strip().rstrip("/")
    if not raw:
        raise ValueError("请输入 GitHub 仓库地址或 owner/repo")
    if "://" not in raw:
        raw = "https://github.com/" + raw.lstrip("/")
    parsed = urlparse(raw)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError("仅支持 GitHub 仓库地址（https://github.com/owner/repo 或 owner/repo）")
    parts = [p for p in parsed.path.strip("/").split("/") if p]
    if len(parts) < 2 or any(p in {".", ".."} for p in parts):
        raise ValueError("无效的 GitHub 仓库格式，请使用 owner/repo")
    owner = parts[0]
    repo = parts[1].removesuffix(".git")
    branch: str | None = None
    if len(parts) >= 4 and parts[2] == "tree":
        branch = "/".join(parts[3:])
    elif len(parts) != 2:
        raise ValueError("无效的 GitHub 仓库路径，请使用 owner/repo 或 .../tree/<branch>")
    if not owner or not repo or any(not (c.isalnum() or c in "-_.") for c in owner + repo):
        raise ValueError("GitHub 仓库名称包含非法字符")
    return owner, repo, branch


def apply_github_proxy(url: str, proxy_prefix: str = "") -> str:
    """Apply an optional GitHub download proxy prefix to github.com / raw URLs."""
    prefix = normalize_proxy_prefix(proxy_prefix)
    if not prefix:
        return url
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() not in _PROXYABLE_HOSTS:
        return url
    if url.startswith(prefix):
        return url
    return prefix + url


def compare_plugin_versions(candidate: str, installed: str) -> int:
    """Compare two version strings. Returns >0 if candidate is newer, 0 if equal, <0 if older."""
    c_str = str(candidate or "").strip()
    i_str = str(installed or "").strip()
    if not c_str and not i_str:
        return 0
    if not i_str:
        return 1
    if not c_str:
        return -1
    try:
        from ok.util.version import compare_versions
        return int(compare_versions(c_str, i_str))
    except Exception:
        pass

    def _parts(text: str) -> tuple[tuple[int, ...], str]:
        cleaned = text.lstrip("vV")
        main, _, suffix = cleaned.partition("-")
        nums = tuple(int(piece) for piece in re.findall(r"\d+", main)) or (0,)
        return nums, suffix

    c_nums, c_suf = _parts(c_str)
    i_nums, i_suf = _parts(i_str)
    max_len = max(len(c_nums), len(i_nums))
    c_pad = c_nums + (0,) * (max_len - len(c_nums))
    i_pad = i_nums + (0,) * (max_len - len(i_nums))
    if c_pad != i_pad:
        return 1 if c_pad > i_pad else -1
    if bool(c_suf) != bool(i_suf):
        return -1 if c_suf else 1
    if c_suf == i_suf:
        return 0
    return 1 if c_suf > i_suf else -1


def is_newer_version(candidate: str, installed: str) -> bool:
    """Return ``True`` when ``candidate`` represents a newer version than ``installed``."""
    return compare_plugin_versions(candidate, installed) > 0


def read_local_plugin_source(folder: str | Path) -> dict[str, Any] | None:
    """Read `.ok-plugin-source.json` safely, preserving extra metadata fields."""
    path = Path(folder) / PLUGIN_SOURCE_FILE
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or not raw.get("repository"):
            return None
        owner, repo, _branch = parse_github_repo(str(raw["repository"]))
        if not isinstance(raw.get("tag", ""), str) or not isinstance(raw.get("asset_name", ""), str):
            return None
        return {**raw, "repository": f"{owner}/{repo}"}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def make_source_metadata(
    repository: str,
    *,
    tag: str = "",
    asset_name: str = "",
    mode: str = "release",
    branch: str = "",
    commit: str = "",
    subdir: str = "",
) -> dict[str, str]:
    """Construct normalized `.ok-plugin-source.json` metadata."""
    owner, repo, parsed_branch = parse_github_repo(repository)
    meta = {
        "repository": f"{owner}/{repo}",
        "tag": str(tag or ""),
        "asset_name": str(asset_name or ""),
        "mode": mode if mode in ("release", "branch") else "release",
    }
    effective_branch = branch or parsed_branch or ""
    if effective_branch:
        meta["branch"] = effective_branch
    if commit:
        meta["commit"] = str(commit)
    if subdir:
        meta["subdir"] = str(subdir).strip("/\\")
    return meta


@dataclass
class ReleaseInfo:
    """Normalized metadata for one GitHub Release and its plugin archive assets."""

    repository: str
    tag: str
    name: str
    published_at: str
    prerelease: bool
    assets: list[dict[str, Any]]
    html_url: str = ""
    body: str = ""
    via_fallback: bool = False


@dataclass
class BranchCommitInfo:
    """Metadata describing the tip commit of a GitHub repository branch."""

    repository: str
    branch: str
    sha: str
    short_sha: str
    date: str
    message: str
    archive_url: str


@dataclass
class PreparedArchive:
    """Validated and repackaged plugin archive ready for staging/installation."""

    path: str
    manifest: dict[str, Any]
    source: dict[str, str] | None = None
    temporary: tempfile.TemporaryDirectory | None = None

    def close(self) -> None:
        """Delete the temporary working directory holding the prepared zip."""
        if self.temporary is not None:
            self.temporary.cleanup()
            self.temporary = None


def _api_headers(token: str = "", etag: str = "") -> dict[str, str]:
    """Build HTTP headers for ``api.github.com`` requests (never sent to proxies)."""
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": USER_AGENT,
    }
    cleaned_token = str(token or "").strip()
    if cleaned_token:
        headers["Authorization"] = f"Bearer {cleaned_token}"
    if etag:
        headers["If-None-Match"] = etag
    return headers


def _api_get_json(
    url: str,
    *,
    params: dict[str, Any] | None = None,
    token: str = "",
    timeout: tuple[int, int] = (8, 20),
    force_refresh: bool = False,
    session=None,
) -> tuple[int, Any]:
    """Perform a cached GET against ``api.github.com`` with ETag revalidation.

    Returns ``(status_code, json_payload_or_None)``. When the server answers
    ``304 Not Modified``, returns ``(200, cached_payload)`` without consuming
    GitHub API rate-limit quota.
    """
    cache_key_url = url
    if params:
        query_str = "&".join(f"{k}={v}" for k, v in sorted(params.items()))
        cache_key_url = f"{url}?{query_str}"
    has_token = bool(str(token or "").strip())

    # Skip cache when a custom test session is injected only if force_refresh is True,
    # otherwise reuse fresh cache within TTL.
    if not force_refresh and session is None:
        fresh = _API_CACHE.get_fresh(cache_key_url, has_token=has_token)
        if fresh is not None:
            return 200, fresh

    cached = _API_CACHE.get(cache_key_url, has_token=has_token)
    etag = cached.etag if cached is not None else ""
    client = session or _requests()
    response = client.get(
        url,
        params=params,
        headers=_api_headers(token=token, etag=etag),
        timeout=timeout,
    )
    if response.status_code == 304 and cached is not None:
        _API_CACHE.touch(cache_key_url, has_token=has_token)
        return 200, cached.payload
    if response.status_code != 200:
        return response.status_code, None
    payload = response.json()
    resp_headers = getattr(response, "headers", {}) or {}
    new_etag = str(resp_headers.get("ETag") or resp_headers.get("etag") or "")
    _API_CACHE.put(cache_key_url, payload, etag=new_etag, has_token=has_token)
    return 200, payload


def match_release_assets(assets: list[dict[str, Any]], asset_pattern: str = "") -> list[dict[str, Any]]:
    """Filter release assets by optional glob pattern, falling back to all assets if unmatched."""
    pattern = str(asset_pattern or "").strip()
    if not pattern or not assets:
        return list(assets)
    pat_lower = pattern.casefold()
    matched = [a for a in assets if fnmatch.fnmatchcase(str(a.get("name") or "").casefold(), pat_lower)]
    return matched if matched else list(assets)


def _extract_tag_from_release_url(url: str) -> str:
    """Extract a release tag from a GitHub ``/releases/tag/<tag>`` URL."""
    match = re.search(r"/releases/tag/([^/?#\"']+)", str(url or ""))
    return unquote(match.group(1)) if match else ""


def _parse_expanded_assets_html(owner: str, repo: str, tag: str, body: str) -> list[dict[str, Any]]:
    """Parse `.zip` and `.okscript` download links from GitHub's ``expanded_assets`` HTML fragment."""
    repo_prefix = f"/{owner}/{repo}/releases/download/"
    hrefs = re.findall(r'href="([^"]+)"', body or "")
    assets: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_href in hrefs:
        href = html.unescape(raw_href)
        if repo_prefix.casefold() not in href.casefold():
            continue
        if href.startswith("/"):
            full_url = "https://github.com" + href
        elif href.startswith("https://github.com/"):
            full_url = href
        else:
            continue
        filename = unquote(PurePosixPath(urlparse(full_url).path).name)
        if not filename.lower().endswith((".okscript", ".zip")):
            continue
        key = filename.casefold()
        if key in seen:
            continue
        seen.add(key)
        assets.append({
            "name": filename,
            "url": full_url,
            "tag": tag,
            "repository": f"{owner}/{repo}",
            "size": 0,
        })
    assets.sort(key=lambda a: (not a["name"].lower().endswith(".okscript"), a["name"]))
    return assets


def _get_with_proxy_fallback(
    url: str,
    *,
    proxy_prefix: str = "",
    timeout: tuple[int, int] = (8, 15),
    allow_redirects: bool = True,
    session=None,
):
    """Fetch a proxyable GitHub web URL, trying the configured proxy first then direct."""
    client = session or _requests()
    candidates: list[str] = []
    proxied = apply_github_proxy(url, proxy_prefix)
    if proxied != url:
        candidates.append(proxied)
    candidates.append(url)

    last_error: Exception | None = None
    for candidate in candidates:
        try:
            response = client.get(
                candidate,
                headers={"User-Agent": USER_AGENT},
                timeout=timeout,
                allow_redirects=allow_redirects,
            )
            if response.status_code < 400:
                return response
            last_error = ValueError(f"HTTP {response.status_code}")
        except Exception as error:
            last_error = error
    raise ValueError(f"请求失败：{last_error}")


def fetch_latest_release_via_web(
    repository: str,
    *,
    proxy_prefix: str = "",
    session=None,
) -> list[ReleaseInfo]:
    """Discover the latest GitHub Release without using ``api.github.com``.

    Uses ``https://github.com/<owner>/<repo>/releases/latest`` and
    ``/releases/expanded_assets/<tag>``, both of which can be accelerated
    through a configured GitHub proxy prefix and do not count against REST API
    rate limits.
    """
    owner, repo, _branch = parse_github_repo(repository)
    latest_url = f"https://github.com/{owner}/{repo}/releases/latest"
    resp = _get_with_proxy_fallback(latest_url, proxy_prefix=proxy_prefix, session=session)
    resp_headers = getattr(resp, "headers", {}) or {}
    tag = (
        _extract_tag_from_release_url(getattr(resp, "url", ""))
        or _extract_tag_from_release_url(resp_headers.get("Location") or resp_headers.get("location") or "")
        or _extract_tag_from_release_url(getattr(resp, "text", ""))
    )
    if not tag:
        raise ValueError("未能从 GitHub Releases 页面识别最新版本号")

    expanded_url = f"https://github.com/{owner}/{repo}/releases/expanded_assets/{tag}"
    assets: list[dict[str, Any]] = []
    try:
        assets_resp = _get_with_proxy_fallback(expanded_url, proxy_prefix=proxy_prefix, session=session)
        assets = _parse_expanded_assets_html(owner, repo, tag, getattr(assets_resp, "text", ""))
    except Exception:
        assets = _parse_expanded_assets_html(owner, repo, tag, getattr(resp, "text", ""))

    if not assets:
        raise ValueError(f"最新版本 {tag} 未找到可下载的 .zip 或 .okscript 资产")

    return [
        ReleaseInfo(
            repository=f"{owner}/{repo}",
            tag=tag,
            name=tag,
            published_at="",
            prerelease=False,
            assets=assets,
            html_url=f"https://github.com/{owner}/{repo}/releases/tag/{tag}",
            body="",
            via_fallback=True,
        )
    ]


def fetch_github_releases(
    repository: str,
    *,
    proxy_prefix: str = "",
    token: str = "",
    force_refresh: bool = False,
    session=None,
) -> list[ReleaseInfo]:
    """Return published GitHub releases that carry `.okscript` or `.zip` assets.

    Queries ``api.github.com`` with ETag caching first; if the API fails due to
    network issues or rate limits (403/429), automatically falls back to
    proxyable GitHub web release discovery.
    """
    owner, repo, _branch = parse_github_repo(repository)
    api_url = f"https://api.github.com/repos/{owner}/{repo}/releases"
    api_error: ValueError | None = None

    try:
        status, raw_releases = _api_get_json(
            api_url,
            params={"per_page": 20},
            token=token,
            timeout=(8, 20),
            force_refresh=force_refresh,
            session=session,
        )
        if status == 404:
            raise ValueError(f"仓库不存在或无权访问：{owner}/{repo}")
        if status in (403, 429):
            api_error = ValueError("GitHub API 请求受限（Rate Limit），请配置 Token 或切换为「Git 分支快照」更新")
        elif status != 200 or not isinstance(raw_releases, list):
            api_error = ValueError(f"GitHub API 返回异常状态（HTTP {status}）")
        else:
            stable: list[ReleaseInfo] = []
            prereleases: list[ReleaseInfo] = []
            for rel in raw_releases:
                if not isinstance(rel, dict) or rel.get("draft"):
                    continue
                assets: list[dict[str, Any]] = []
                for asset in rel.get("assets", []):
                    if not isinstance(asset, dict):
                        continue
                    filename = str(asset.get("name") or "")
                    if not filename.lower().endswith((".okscript", ".zip")):
                        continue
                    if int(asset.get("size") or 0) > MAX_ARCHIVE_SIZE:
                        continue
                    assets.append({
                        "name": filename,
                        "url": str(asset.get("browser_download_url") or ""),
                        "tag": str(rel.get("tag_name") or ""),
                        "repository": f"{owner}/{repo}",
                        "size": int(asset.get("size") or 0),
                    })
                if not assets:
                    continue
                assets.sort(key=lambda a: (not a["name"].lower().endswith(".okscript"), a["name"]))
                info = ReleaseInfo(
                    repository=f"{owner}/{repo}",
                    tag=str(rel.get("tag_name") or ""),
                    name=str(rel.get("name") or rel.get("tag_name") or ""),
                    published_at=str(rel.get("published_at") or ""),
                    prerelease=bool(rel.get("prerelease")),
                    assets=assets,
                    html_url=str(rel.get("html_url") or ""),
                    body=str(rel.get("body") or ""),
                )
                (prereleases if info.prerelease else stable).append(info)
            return stable + prereleases
    except ValueError:
        raise
    except Exception as error:
        api_error = ValueError(f"GitHub API 访问失败：{error}")

    # Automatic proxyable no-API fallback on network failure or rate limit
    try:
        return fetch_latest_release_via_web(f"{owner}/{repo}", proxy_prefix=proxy_prefix, session=session)
    except Exception:
        if api_error is not None:
            raise api_error
        raise


def fetch_latest_release_assets(
    repository: str,
    *,
    proxy_prefix: str = "",
    token: str = "",
    asset_pattern: str = "",
    force_refresh: bool = False,
    session=None,
) -> list[dict[str, Any]]:
    """Return matching archive assets from the latest published GitHub Release."""
    releases = fetch_github_releases(
        repository,
        proxy_prefix=proxy_prefix,
        token=token,
        force_refresh=force_refresh,
        session=session,
    )
    if not releases:
        raise ValueError("该仓库暂未发布 .zip 或 .okscript Release 资产（可改用「Git 分支快照」安装）")
    return match_release_assets(releases[0].assets, asset_pattern=asset_pattern)


def fetch_default_branch(repository: str, *, token: str = "", session=None) -> str:
    """Resolve the repository's default branch name, falling back to ``main``."""
    owner, repo, branch = parse_github_repo(repository)
    if branch:
        return branch
    try:
        status, payload = _api_get_json(
            f"https://api.github.com/repos/{owner}/{repo}",
            token=token,
            timeout=(8, 15),
            session=session,
        )
        if status == 200 and isinstance(payload, dict) and payload.get("default_branch"):
            return str(payload["default_branch"])
    except Exception:
        pass
    return "main"


def fetch_branch_commit(
    repository: str,
    branch: str | None = None,
    *,
    token: str = "",
    force_refresh: bool = False,
    session=None,
) -> BranchCommitInfo:
    """Query the latest commit metadata of a GitHub branch via REST API with ETag caching."""
    owner, repo, parsed_branch = parse_github_repo(repository)
    target_branch = (branch or parsed_branch or "").strip() or fetch_default_branch(
        f"{owner}/{repo}", token=token, session=session
    )
    status, payload = _api_get_json(
        f"https://api.github.com/repos/{owner}/{repo}/commits/{target_branch}",
        token=token,
        timeout=(8, 20),
        force_refresh=force_refresh,
        session=session,
    )
    if status == 404 and not branch and target_branch == "main":
        target_branch = "master"
        status, payload = _api_get_json(
            f"https://api.github.com/repos/{owner}/{repo}/commits/{target_branch}",
            token=token,
            timeout=(8, 20),
            force_refresh=force_refresh,
            session=session,
        )
    if status == 404:
        raise ValueError(f"未找到仓库 {owner}/{repo} 的分支 {target_branch}")
    if status in (403, 429):
        raise ValueError("GitHub API 请求受限（Rate Limit），请在设置中填写 GitHub Token 或稍后再试")
    if status != 200 or not isinstance(payload, dict):
        raise ValueError(f"查询分支最新提交失败（HTTP {status}）")

    sha = str(payload.get("sha") or "")
    commit_obj = payload.get("commit") or {}
    committer = commit_obj.get("committer") or commit_obj.get("author") or {}
    date = str(committer.get("date") or "")
    message = str(commit_obj.get("message") or "").splitlines()[0] if commit_obj.get("message") else ""
    archive_url = f"https://github.com/{owner}/{repo}/archive/refs/heads/{target_branch}.zip"
    return BranchCommitInfo(
        repository=f"{owner}/{repo}",
        branch=target_branch,
        sha=sha,
        short_sha=sha[:7] if sha else "",
        date=date,
        message=message,
        archive_url=archive_url,
    )


def _validate_zip_members(zf: zipfile.ZipFile, max_size: int = MAX_ARCHIVE_SIZE) -> list[zipfile.ZipInfo]:
    """Verify zip member paths, symlink flags, file counts, and uncompressed size."""
    members = zf.infolist()
    if len(members) > MAX_ARCHIVE_MEMBERS:
        raise ValueError("压缩包内文件数量过多")
    total_size = 0
    seen: set[str] = set()
    for member in members:
        raw_name = member.filename.replace("\\", "/")
        path = PurePosixPath(raw_name)
        if (
            not raw_name
            or "\x00" in raw_name
            or raw_name.startswith("/")
            or path.is_absolute()
            or any(":" in part for part in path.parts)
            or any(part.rstrip(" .") != part for part in path.parts)
            or any(part in {"", ".", ".."} for part in path.parts)
        ):
            raise ValueError(f"压缩包包含不安全路径：{raw_name}")
        identity = str(path).casefold()
        if identity in seen:
            raise ValueError(f"压缩包包含重复路径：{raw_name}")
        seen.add(identity)
        if (member.external_attr >> 16) & 0o170000 == 0o120000:
            raise ValueError("压缩包不允许包含符号链接")
        total_size += max(0, member.file_size)
        if total_size > max_size:
            raise ValueError("压缩包解压体积超过限制")
    return members


def _validate_manifest_dict(manifest: Any) -> dict[str, Any]:
    """Validate a parsed plugin ``manifest.json`` dict via OK-WW or standalone rules."""
    try:
        from ok.core.script_packager import validate_plugin_manifest
        return validate_plugin_manifest(manifest)
    except ImportError:
        pass
    if not isinstance(manifest, dict):
        raise ValueError("manifest.json 必须是 JSON 对象")
    file_name = manifest.get("file_name")
    if not isinstance(file_name, str) or not re.match(r"^[A-Za-z0-9_\-\.]+$", file_name) or file_name.startswith("."):
        raise ValueError("manifest.json 缺少合法的 file_name")
    out = dict(manifest)
    out.setdefault("script_name", file_name)
    out.setdefault("version", "")
    return out


def _find_manifest_prefix(
    zf: zipfile.ZipFile,
    members: list[zipfile.ZipInfo],
    *,
    expected_subdir: str = "",
    expected_file_name: str = "",
) -> tuple[str, dict[str, Any]]:
    """Locate the plugin directory prefix containing a valid ``manifest.json`` inside a zip."""
    candidates: list[tuple[str, dict[str, Any]]] = []
    norm_subdir = expected_subdir.strip("/\\")

    for member in members:
        if member.is_dir():
            continue
        name = member.filename.replace("\\", "/")
        posix = PurePosixPath(name)
        if posix.name != MANIFEST_FILE:
            continue
        parts = posix.parts
        if any(part.casefold() in _EXCLUDED_MANIFEST_ROOTS for part in parts[:-1]):
            continue
        try:
            manifest = _validate_manifest_dict(json.loads(zf.read(member).decode("utf-8-sig")))
        except Exception:
            continue
        prefix = name[: -len(MANIFEST_FILE)]
        candidates.append((prefix, manifest))

    if not candidates:
        raise ValueError("压缩包中未找到合法的插件 manifest.json")

    if expected_file_name:
        matched = [(p, m) for p, m in candidates if m.get("file_name") == expected_file_name]
        if matched:
            candidates = matched

    if norm_subdir:
        suffix = norm_subdir.strip("/") + "/"
        matched = [
            (p, m)
            for p, m in candidates
            if p == suffix or p.endswith("/" + suffix)
        ]
        if matched:
            return matched[0]

    if len(candidates) == 1:
        return candidates[0]

    candidates.sort(key=lambda item: (len(PurePosixPath(item[0]).parts) if item[0] else 0, item[0]))
    shallowest_depth = len(PurePosixPath(candidates[0][0]).parts) if candidates[0][0] else 0
    same_depth = [c for c in candidates if (len(PurePosixPath(c[0]).parts) if c[0] else 0) == shallowest_depth]
    if len(same_depth) == 1:
        return same_depth[0]
    raise ValueError(
        "压缩包内存在多个 manifest.json，请指定插件子目录（subdir）："
        + ", ".join(p or "<root>" for p, _ in same_depth)
    )


def repackage_plugin_archive(
    raw_archive_path: str | Path,
    output_zip_path: str | Path,
    *,
    expected_subdir: str = "",
    expected_file_name: str = "",
) -> dict[str, Any]:
    """Extract a plugin folder (even if nested inside a GitHub branch archive) into a clean OK-WW zip.

    Returns the validated manifest dictionary.
    """
    raw_archive_path = Path(raw_archive_path)
    output_zip_path = Path(output_zip_path)
    with zipfile.ZipFile(raw_archive_path, "r") as src:
        members = _validate_zip_members(src)
        prefix, manifest = _find_manifest_prefix(
            src,
            members,
            expected_subdir=expected_subdir,
            expected_file_name=expected_file_name,
        )
        output_zip_path.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        with zipfile.ZipFile(output_zip_path, "w", compression=zipfile.ZIP_DEFLATED) as dst:
            for member in members:
                if member.is_dir():
                    continue
                name = member.filename.replace("\\", "/")
                if prefix and not name.startswith(prefix):
                    continue
                rel = name[len(prefix):] if prefix else name
                if not rel:
                    continue
                rel_posix = PurePosixPath(rel)
                if any(part in _IGNORED_DIR_NAMES for part in rel_posix.parts):
                    continue
                if rel_posix.name in _IGNORED_FILE_NAMES or rel_posix.suffix.lower() in _IGNORED_SUFFIXES:
                    continue
                dst.writestr(rel, src.read(member))
                written += 1
        if written == 0:
            raise ValueError("未能从压缩包中提取到插件文件")

    try:
        from ok.core.script_packager import inspect_script_archive
        return inspect_script_archive(str(output_zip_path))
    except ImportError:
        return manifest


def _stream_download(
    url: str,
    dest_path: Path,
    *,
    proxy_prefix: str = "",
    session=None,
    on_progress: ProgressCallback | None = None,
) -> Path:
    """Stream-download an archive to ``dest_path`` with proxy fallback and progress reporting."""
    client = session or _requests()
    candidates = []
    proxied = apply_github_proxy(url, proxy_prefix)
    if proxied != url:
        candidates.append(proxied)
    candidates.append(url)

    last_error: Exception | None = None
    for candidate_url in candidates:
        try:
            with client.get(
                candidate_url,
                stream=True,
                headers={"User-Agent": USER_AGENT},
                timeout=(10, 45),
            ) as response:
                response.raise_for_status()
                raw_len = (getattr(response, "headers", {}) or {}).get("Content-Length")
                content_length = int(raw_len or 0)
                if content_length > MAX_ARCHIVE_SIZE:
                    raise ValueError("插件安装包体积超过 100 MB 限制")
                size = 0
                last_emit = 0.0
                if on_progress is not None:
                    on_progress(0, content_length)
                with dest_path.open("wb") as output:
                    for chunk in response.iter_content(chunk_size=64 * 1024):
                        if not chunk:
                            continue
                        size += len(chunk)
                        if size > MAX_ARCHIVE_SIZE:
                            raise ValueError("插件安装包体积超过 100 MB 限制")
                        output.write(chunk)
                        if on_progress is not None:
                            now = time.monotonic()
                            if (now - last_emit) >= 0.08 or (content_length and size >= content_length):
                                last_emit = now
                                on_progress(size, content_length)
                if on_progress is not None:
                    on_progress(size, content_length or size)
            return dest_path
        except Exception as error:
            last_error = error
            dest_path.unlink(missing_ok=True)
            continue
    raise ValueError(f"下载失败：{last_error}")


def download_release_archive(
    asset: dict[str, Any],
    *,
    proxy_prefix: str = "",
    expected_subdir: str = "",
    expected_file_name: str = "",
    session=None,
    on_progress: ProgressCallback | None = None,
) -> PreparedArchive:
    """Download a GitHub Release asset (with optional proxy fallback) and validate/normalize it."""
    url = str(asset.get("url") or "")
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc.lower() != "github.com":
        raise ValueError("无效的 GitHub Release 下载链接")
    temp = tempfile.TemporaryDirectory(prefix="ok-pw-rel-")
    try:
        suffix = Path(asset.get("name") or "plugin.zip").suffix.lower() or ".zip"
        raw_path = Path(temp.name) / f"raw{suffix}"
        _stream_download(url, raw_path, proxy_prefix=proxy_prefix, session=session, on_progress=on_progress)
        clean_path = Path(temp.name) / "plugin.zip"
        manifest = repackage_plugin_archive(
            raw_path,
            clean_path,
            expected_subdir=expected_subdir,
            expected_file_name=expected_file_name,
        )
        source = make_source_metadata(
            asset.get("repository") or "/".join(parsed.path.strip("/").split("/")[:2]),
            tag=str(asset.get("tag") or manifest.get("version") or ""),
            asset_name=str(asset.get("name") or ""),
            mode="release",
            subdir=expected_subdir,
        )
        return PreparedArchive(str(clean_path), manifest, source=source, temporary=temp)
    except Exception:
        temp.cleanup()
        raise


def download_branch_archive(
    repository: str,
    *,
    branch: str | None = None,
    subdir: str = "",
    expected_file_name: str = "",
    proxy_prefix: str = "",
    token: str = "",
    commit_info: BranchCommitInfo | None = None,
    session=None,
    on_progress: ProgressCallback | None = None,
) -> PreparedArchive:
    """Download a GitHub branch zip snapshot (no git CLI needed) and repackage it for OK-WW."""
    owner, repo, parsed_branch = parse_github_repo(repository)
    target_branch = (branch or parsed_branch or "").strip()
    if commit_info is None:
        try:
            commit_info = fetch_branch_commit(
                f"{owner}/{repo}", branch=target_branch or None, token=token, session=session
            )
            target_branch = commit_info.branch
        except Exception:
            target_branch = target_branch or "main"
    else:
        target_branch = commit_info.branch

    archive_url = f"https://github.com/{owner}/{repo}/archive/refs/heads/{target_branch}.zip"
    temp = tempfile.TemporaryDirectory(prefix="ok-pw-git-")
    try:
        raw_path = Path(temp.name) / "branch.zip"
        _stream_download(archive_url, raw_path, proxy_prefix=proxy_prefix, session=session, on_progress=on_progress)
        clean_path = Path(temp.name) / "plugin.zip"
        manifest = repackage_plugin_archive(
            raw_path,
            clean_path,
            expected_subdir=subdir,
            expected_file_name=expected_file_name,
        )
        sha = commit_info.sha if commit_info else ""
        short_sha = sha[:7] if sha else ""
        tag_label = f"{target_branch}@{short_sha}" if short_sha else target_branch
        source = make_source_metadata(
            f"{owner}/{repo}",
            tag=tag_label,
            asset_name=f"{target_branch}.zip",
            mode="branch",
            branch=target_branch,
            commit=sha,
            subdir=subdir,
        )
        return PreparedArchive(str(clean_path), manifest, source=source, temporary=temp)
    except Exception:
        temp.cleanup()
        raise


def prepare_local_archive(
    archive_path: str | Path,
    *,
    expected_subdir: str = "",
    expected_file_name: str = "",
) -> PreparedArchive:
    """Validate and (if nested) normalize a local `.zip` or `.okscript` archive."""
    temp = tempfile.TemporaryDirectory(prefix="ok-pw-local-")
    try:
        clean_path = Path(temp.name) / "plugin.zip"
        manifest = repackage_plugin_archive(
            archive_path,
            clean_path,
            expected_subdir=expected_subdir,
            expected_file_name=expected_file_name,
        )
        return PreparedArchive(str(clean_path), manifest, source=None, temporary=temp)
    except Exception:
        temp.cleanup()
        raise


def stage_prepared_archive(prepared: PreparedArchive) -> dict[str, Any]:
    """Extract a brand-new plugin or stage an atomic update (safe to run off GUI thread)."""
    from ok.core.plugin_staging import install_or_stage_plugin

    try:
        return install_or_stage_plugin(prepared.path, source=prepared.source)
    finally:
        prepared.close()


def finalize_installed_plugin(result: dict[str, Any]) -> dict[str, Any]:
    """Hot-load a freshly installed plugin on the GUI thread when no restart is required."""
    if not result.get("restart_required"):
        from ok import og
        og.task_manager.load_import_folder(result["folder"])
    return result


def check_plugin_update(
    *,
    repository: str,
    installed_version: str = "",
    installed_source: dict[str, Any] | None = None,
    channel: str = "release",
    default_branch: str = "main",
    proxy_prefix: str = "",
    token: str = "",
    asset_pattern: str = "",
    force_refresh: bool = False,
    session=None,
) -> dict[str, Any]:
    """Check whether a newer Release or Git Branch commit exists for a plugin.

    Returns a normalized dict with keys:
    ``has_update``, ``channel``, ``latest_label``, ``asset``, ``assets``,
    ``commit``, ``detail``, ``release_notes``, ``release_name``,
    ``published_at``, ``html_url``, and ``via_fallback``.
    """
    owner, repo, parsed_branch = parse_github_repo(repository)
    repo_slug = f"{owner}/{repo}"
    if channel == "branch":
        branch = (
            (installed_source or {}).get("branch")
            or parsed_branch
            or default_branch
            or "main"
        )
        commit_info = fetch_branch_commit(
            repo_slug,
            branch=branch,
            token=token,
            force_refresh=force_refresh,
            session=session,
        )
        local_commit = str((installed_source or {}).get("commit") or "")
        has_update = bool(commit_info.sha) and commit_info.sha != local_commit
        label = f"{commit_info.branch}@{commit_info.short_sha}" if commit_info.short_sha else commit_info.branch
        detail = commit_info.message or f"分支 {commit_info.branch}"
        return {
            "has_update": has_update,
            "channel": "branch",
            "latest_label": label,
            "asset": None,
            "assets": [],
            "commit": commit_info,
            "detail": detail,
            "release_notes": commit_info.message,
            "release_name": label,
            "published_at": commit_info.date,
            "html_url": f"https://github.com/{repo_slug}/commit/{commit_info.sha}" if commit_info.sha else "",
            "via_fallback": False,
        }

    releases = fetch_github_releases(
        repo_slug,
        proxy_prefix=proxy_prefix,
        token=token,
        force_refresh=force_refresh,
        session=session,
    )
    if not releases:
        raise ValueError("该仓库暂未发布 .zip 或 .okscript Release 资产（可改用「Git 分支快照」安装）")
    latest = releases[0]
    assets = match_release_assets(latest.assets, asset_pattern=asset_pattern)
    top_asset = assets[0]
    current = installed_version or str((installed_source or {}).get("tag") or "")
    has_update = not current or is_newer_version(top_asset["tag"], current)
    return {
        "has_update": has_update,
        "channel": "release",
        "latest_label": top_asset["tag"],
        "asset": top_asset,
        "assets": assets,
        "commit": None,
        "detail": f"Release {top_asset['tag']}",
        "release_notes": latest.body,
        "release_name": latest.name or latest.tag,
        "published_at": latest.published_at,
        "html_url": latest.html_url or f"https://github.com/{repo_slug}/releases/tag/{latest.tag}",
        "via_fallback": latest.via_fallback,
    }


def probe_github_proxies(
    presets: list[tuple[str, str]],
    test_url: str,
    *,
    timeout: float = 5.0,
    session=None,
) -> list[dict[str, Any]]:
    """Concurrently benchmark GitHub direct access and proxy presets against ``test_url``.

    Returns a list of result dicts sorted with reachable lowest-latency nodes first.
    """
    def _probe_one(label: str, prefix: str) -> dict[str, Any]:
        target = apply_github_proxy(test_url, prefix)
        client = session or create_http_session()
        start = time.monotonic()
        try:
            resp = client.get(target, headers={"User-Agent": USER_AGENT}, timeout=(timeout, timeout))
            resp.raise_for_status()
            latency_ms = int((time.monotonic() - start) * 1000)
            return {"label": label, "prefix": prefix, "ok": True, "latency_ms": latency_ms, "error": ""}
        except Exception as error:
            return {"label": label, "prefix": prefix, "ok": False, "latency_ms": 999_999, "error": str(error)}

    results: list[dict[str, Any]] = []
    if not presets:
        return results

    max_workers = min(6, max(1, len(presets)))
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(_probe_one, label, prefix) for label, prefix in presets]
        for fut in as_completed(futures):
            results.append(fut.result())

    results.sort(key=lambda item: (not item["ok"], item["latency_ms"], item["label"]))
    return results
