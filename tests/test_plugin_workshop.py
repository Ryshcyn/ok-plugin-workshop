"""Unit tests for OK-WW Plugin Workshop core modules (stdlib unittest, zero external deps)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from ok_plugin_workshop.git_sources import (
    apply_github_proxy,
    check_plugin_update,
    clear_api_cache,
    compare_plugin_versions,
    download_release_archive,
    fetch_github_releases,
    is_newer_version,
    make_source_metadata,
    match_release_assets,
    parse_github_repo,
    probe_github_proxies,
    read_local_plugin_source,
    repackage_plugin_archive,
)
from ok_plugin_workshop.registry import (
    fetch_online_registry,
    load_bundled_registry,
    merge_registry_with_custom,
)
from ok_plugin_workshop.sidebar_manager import compute_embedded_splitter_sizes, should_fold_plugin
from ok_plugin_workshop.ui_helpers import format_bytes, format_download_progress, format_version
from ok_plugin_workshop.workshop_config import (
    INSTALLED_SORT_NAME,
    INSTALLED_SORT_STATUS,
    PLUGIN_NAMESPACE,
    SIDEBAR_MODE_ALL,
    SIDEBAR_MODE_NONE,
    SIDEBAR_MODE_TASKS_ONLY,
    UPDATE_CHANNEL_BRANCH,
    UPDATE_CHANNEL_RELEASE,
    WorkshopConfig,
    normalize_proxy_prefix,
)
from scripts.build_plugin import check_bundled_registry_sync


class _FakeResponse:
    """Minimal ``requests.Response`` stand-in for offline unit tests."""

    def __init__(
        self,
        status_code: int,
        payload=None,
        content: bytes = b"",
        *,
        text: str = "",
        url: str = "",
        headers: dict[str, str] | None = None,
    ):
        """Initialize a fake HTTP response."""
        self.status_code = status_code
        self._payload = payload
        self._content = content
        self.text = text
        self.url = url
        self.headers = {"Content-Length": str(len(content))}
        if headers:
            self.headers.update(headers)

    def raise_for_status(self) -> None:
        """Raise ``RuntimeError`` on 4xx/5xx status codes."""
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        """Return the configured JSON payload."""
        return self._payload

    def iter_content(self, chunk_size: int = 65536):
        """Yield body bytes in chunks of ``chunk_size``."""
        for idx in range(0, len(self._content), chunk_size):
            yield self._content[idx: idx + chunk_size]

    def __enter__(self):
        """Enter context manager."""
        return self

    def __exit__(self, *args):
        """Exit context manager without suppressing exceptions."""
        return False


class _FakeSession:
    """Minimal ``requests.Session`` stand-in recording URLs and request headers."""

    def __init__(self, routes: dict[str, _FakeResponse | list[_FakeResponse]]):
        """Initialize fake route mapping (values may be single responses or queues)."""
        self.routes = routes
        self.calls: list[str] = []
        self.call_headers: list[dict[str, str]] = []

    def get(self, url: str, **kwargs):
        """Return the next configured response for ``url`` or 404."""
        self.calls.append(url)
        self.call_headers.append(dict(kwargs.get("headers") or {}))
        target = self.routes.get(url)
        if isinstance(target, list):
            if len(target) > 1:
                return target.pop(0)
            return target[0]
        if target is not None:
            return target
        return _FakeResponse(404)


class PluginWorkshopTests(unittest.TestCase):
    """Core unit test suite for Plugin Workshop."""

    def setUp(self) -> None:
        """Reset shared API cache before every test."""
        clear_api_cache()

    def test_parse_github_repo_variants(self):
        """Verify parsing of owner/repo, .git URLs, tree/branch URLs, and invalid inputs."""
        self.assertEqual(parse_github_repo("Ryshcyn/ok-cube-duel"), ("Ryshcyn", "ok-cube-duel", None))
        self.assertEqual(
            parse_github_repo("https://github.com/Ryshcyn/ok-cube-duel.git"),
            ("Ryshcyn", "ok-cube-duel", None),
        )
        self.assertEqual(
            parse_github_repo("https://github.com/Ryshcyn/ok-cube-duel/tree/dev"),
            ("Ryshcyn", "ok-cube-duel", "dev"),
        )
        with self.assertRaises(ValueError):
            parse_github_repo("https://gitlab.com/a/b")
        with self.assertRaises(ValueError):
            parse_github_repo("not-a-repo")

    def test_proxy_rewrite_only_touches_github_downloads(self):
        """Verify proxy prefixes apply only to github.com/raw/codeload and never api.github.com."""
        self.assertEqual(normalize_proxy_prefix("gh-proxy.org"), "https://gh-proxy.org/")
        self.assertEqual(
            apply_github_proxy("https://github.com/a/b/archive/refs/heads/main.zip", "https://gh-proxy.org"),
            "https://gh-proxy.org/https://github.com/a/b/archive/refs/heads/main.zip",
        )
        self.assertEqual(
            apply_github_proxy("https://raw.githubusercontent.com/a/b/main/registry.json", "ghfast.top/"),
            "https://ghfast.top/https://raw.githubusercontent.com/a/b/main/registry.json",
        )
        self.assertEqual(
            apply_github_proxy("https://api.github.com/repos/a/b/releases", "https://gh-proxy.org/"),
            "https://api.github.com/repos/a/b/releases",
        )

    def test_version_comparison(self):
        """Verify semantic and prerelease version comparison."""
        self.assertTrue(is_newer_version("v1.2.6", "1.2.5"))
        self.assertTrue(is_newer_version("1.10.0", "1.2.9"))
        self.assertFalse(is_newer_version("1.2.5", "v1.2.5"))
        self.assertGreater(compare_plugin_versions("1.0.0", "1.0.0-beta.1"), 0)

    def test_repackage_nested_github_branch_zip(self):
        """Verify nested plugin folders are extracted cleanly while skipping tests and __pycache__."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            raw_zip = tmp_path / "repo-main.zip"
            manifest = {
                "file_name": "ok_demo",
                "script_name": "演示插件",
                "version": "1.2.0",
                "tasks": [["DemoTask", "DemoTask"]],
            }
            with zipfile.ZipFile(raw_zip, "w") as zf:
                zf.writestr("ok-demo-main/README.md", "# Repo README")
                zf.writestr("ok-demo-main/tests/manifest.json", '{"file_name": "fake"}')
                zf.writestr("ok-demo-main/ok_demo/manifest.json", json.dumps(manifest))
                zf.writestr("ok-demo-main/ok_demo/DemoTask.py", "class DemoTask: pass\n")
                zf.writestr("ok-demo-main/ok_demo/__pycache__/DemoTask.cpython-312.pyc", b"junk")

            out_zip = tmp_path / "clean.zip"
            extracted_manifest = repackage_plugin_archive(raw_zip, out_zip, expected_subdir="ok_demo")
            self.assertEqual(extracted_manifest["file_name"], "ok_demo")
            with zipfile.ZipFile(out_zip, "r") as zf:
                names = sorted(zf.namelist())
            self.assertEqual(names, ["DemoTask.py", "manifest.json"])

    def test_repackage_rejects_traversal(self):
        """Verify path traversal entries inside a zip are rejected."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                repackage_plugin_archive(bad_zip, tmp_path / "out.zip")

    def test_source_metadata_roundtrip(self):
        """Verify `.ok-plugin-source.json` serialization and reading."""
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            meta = make_source_metadata(
                "Ryshcyn/ok-darts",
                tag="main@abcdef1",
                asset_name="main.zip",
                mode="branch",
                branch="main",
                commit="abcdef1234567890",
                subdir="ok_darts",
            )
            (tmp_path / ".ok-plugin-source.json").write_text(json.dumps(meta), encoding="utf-8")
            loaded = read_local_plugin_source(tmp_path)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["repository"], "Ryshcyn/ok-darts")
            self.assertEqual(loaded["mode"], "branch")
            self.assertEqual(loaded["commit"], "abcdef1234567890")

    def test_check_plugin_update_release_and_branch(self):
        """Verify Release notes/metadata and Branch commit update checks."""
        session = _FakeSession({
            "https://api.github.com/repos/Ryshcyn/ok-cube-duel/releases": _FakeResponse(
                200,
                [
                    {
                        "tag_name": "v1.3.0",
                        "name": "Release 1.3.0",
                        "published_at": "2027-01-02T10:00:00Z",
                        "html_url": "https://github.com/Ryshcyn/ok-cube-duel/releases/tag/v1.3.0",
                        "body": "### Highlights\n- Faster DP solver",
                        "draft": False,
                        "prerelease": False,
                        "assets": [
                            {
                                "name": "ok-cube-duel-1.3.0.zip",
                                "browser_download_url": "https://github.com/Ryshcyn/ok-cube-duel/releases/download/v1.3.0/ok-cube-duel-1.3.0.zip",
                                "size": 12345,
                            }
                        ],
                    }
                ],
                headers={"ETag": 'W/"rel-130"'},
            ),
            "https://api.github.com/repos/Ryshcyn/ok-cube-duel/commits/main": _FakeResponse(
                200,
                {
                    "sha": "1122334455667788",
                    "commit": {"message": "feat: improve scoring", "committer": {"date": "2026-12-29T00:00:00Z"}},
                },
            ),
        })

        rel = check_plugin_update(
            repository="Ryshcyn/ok-cube-duel",
            installed_version="1.2.5",
            channel=UPDATE_CHANNEL_RELEASE,
            token="ghp_testtoken123",
            session=session,
        )
        self.assertTrue(rel["has_update"])
        self.assertEqual(rel["latest_label"], "v1.3.0")
        self.assertIn("Faster DP solver", rel["release_notes"])
        self.assertEqual(session.call_headers[0].get("Authorization"), "Bearer ghp_testtoken123")

        br_new = check_plugin_update(
            repository="Ryshcyn/ok-cube-duel",
            installed_source={"commit": "oldsha"},
            channel=UPDATE_CHANNEL_BRANCH,
            default_branch="main",
            session=session,
        )
        self.assertTrue(br_new["has_update"])
        self.assertEqual(br_new["latest_label"], "main@1122334")

        br_same = check_plugin_update(
            repository="Ryshcyn/ok-cube-duel",
            installed_source={"commit": "1122334455667788"},
            channel=UPDATE_CHANNEL_BRANCH,
            default_branch="main",
            session=session,
        )
        self.assertFalse(br_same["has_update"])

    def test_etag_304_revalidation_reuses_cached_payload(self):
        """Verify ETag ``If-None-Match`` headers are sent and HTTP 304 reuses cached data."""
        api_url = "https://api.github.com/repos/Ryshcyn/ok-darts/releases"
        session = _FakeSession({
            api_url: [
                _FakeResponse(
                    200,
                    [
                        {
                            "tag_name": "v1.0.4",
                            "name": "v1.0.4",
                            "draft": False,
                            "prerelease": False,
                            "assets": [
                                {
                                    "name": "ok-darts-1.0.4.zip",
                                    "browser_download_url": "https://github.com/Ryshcyn/ok-darts/releases/download/v1.0.4/ok-darts-1.0.4.zip",
                                    "size": 1000,
                                }
                            ],
                        }
                    ],
                    headers={"ETag": '"abc123"'},
                ),
                _FakeResponse(304, None),
            ]
        })

        first = fetch_github_releases("Ryshcyn/ok-darts", session=session)
        second = fetch_github_releases("Ryshcyn/ok-darts", force_refresh=True, session=session)
        self.assertEqual(first[0].tag, "v1.0.4")
        self.assertEqual(second[0].tag, "v1.0.4")
        self.assertEqual(session.call_headers[1].get("If-None-Match"), '"abc123"')

    def test_no_api_web_fallback_when_rate_limited(self):
        """Verify proxyable web fallback discovers Release assets when API returns 403."""
        proxy = "https://gh-proxy.org/"
        latest_proxied = f"{proxy}https://github.com/Ryshcyn/ok-demo/releases/latest"
        expanded_proxied = f"{proxy}https://github.com/Ryshcyn/ok-demo/releases/expanded_assets/v2.0.0"
        session = _FakeSession({
            "https://api.github.com/repos/Ryshcyn/ok-demo/releases": _FakeResponse(403),
            latest_proxied: _FakeResponse(
                200,
                url="https://gh-proxy.org/https://github.com/Ryshcyn/ok-demo/releases/tag/v2.0.0",
            ),
            expanded_proxied: _FakeResponse(
                200,
                text='<a href="/Ryshcyn/ok-demo/releases/download/v2.0.0/ok-demo-2.0.0.zip">zip</a>',
            ),
        })

        releases = fetch_github_releases("Ryshcyn/ok-demo", proxy_prefix=proxy, token="secret", session=session)
        self.assertEqual(len(releases), 1)
        self.assertTrue(releases[0].via_fallback)
        self.assertEqual(releases[0].tag, "v2.0.0")
        self.assertEqual(releases[0].assets[0]["name"], "ok-demo-2.0.0.zip")
        # Ensure GitHub Token was NEVER sent to proxy URLs
        self.assertNotIn("Authorization", session.call_headers[1])
        self.assertNotIn("Authorization", session.call_headers[2])

    def test_asset_pattern_and_download_progress(self):
        """Verify ``asset_pattern`` filtering and download progress callbacks."""
        assets = [
            {"name": "source-code.zip", "url": "https://github.com/a/b/releases/download/v1/source-code.zip"},
            {"name": "ok-demo-win.zip", "url": "https://github.com/a/b/releases/download/v1/ok-demo-win.zip"},
        ]
        matched = match_release_assets(assets, "ok-demo-*.zip")
        self.assertEqual([a["name"] for a in matched], ["ok-demo-win.zip"])

        with tempfile.TemporaryDirectory() as td:
            src_zip = Path(td) / "sample.zip"
            with zipfile.ZipFile(src_zip, "w") as zf:
                zf.writestr("manifest.json", json.dumps({"file_name": "ok_demo", "script_name": "Demo", "version": "1.0.0"}))
                zf.writestr("Demo.py", "x = 1\n")
            raw_bytes = src_zip.read_bytes()

            dl_url = "https://github.com/Ryshcyn/ok-demo/releases/download/v1.0.0/ok-demo.zip"
            session = _FakeSession({dl_url: _FakeResponse(200, content=raw_bytes)})
            ticks: list[tuple[int, int]] = []
            prepared = download_release_archive(
                {"name": "ok-demo.zip", "url": dl_url, "tag": "v1.0.0", "repository": "Ryshcyn/ok-demo"},
                session=session,
                on_progress=lambda d, t: ticks.append((d, t)),
            )
            try:
                self.assertEqual(prepared.manifest["file_name"], "ok_demo")
                self.assertGreaterEqual(len(ticks), 2)
                self.assertEqual(ticks[-1][0], len(raw_bytes))
            finally:
                prepared.close()

    def test_probe_github_proxies_orders_reachable_first(self):
        """Verify proxy latency probe ranks reachable presets ahead of failing ones."""
        test_url = "https://raw.githubusercontent.com/Ryshcyn/ok-plugin-workshop/main/registry.json"
        session = _FakeSession({
            f"https://gh-proxy.org/{test_url}": _FakeResponse(200, content=b"{}"),
            test_url: _FakeResponse(502),
        })
        results = probe_github_proxies(
            [("Direct", ""), ("gh-proxy.org", "https://gh-proxy.org/")],
            test_url,
            session=session,
        )
        self.assertEqual(results[0]["label"], "gh-proxy.org")
        self.assertTrue(results[0]["ok"])
        self.assertFalse(results[1]["ok"])

    def test_registry_bundled_and_online_fallback_and_custom_flag(self):
        """Verify bundled fallback, ``asset_pattern``, and ``is_custom`` tagging."""
        bundled, updated_at = load_bundled_registry()
        self.assertGreaterEqual(len(bundled), 5)
        self.assertTrue(any(p.file_name == PLUGIN_NAMESPACE for p in bundled))
        self.assertTrue(bool(updated_at))
        self.assertTrue(check_bundled_registry_sync())

        dead_session = _FakeSession({})
        plugins, _dt, source = fetch_online_registry(
            ["https://raw.githubusercontent.com/a/b/main/registry.json"],
            session=dead_session,
        )
        self.assertEqual(source, "bundled")

        merged = merge_registry_with_custom(
            plugins,
            [
                {
                    "file_name": "custom_one",
                    "script_name": "自定义",
                    "repository": "someone/custom",
                    "asset_pattern": "custom-*.zip",
                }
            ],
        )
        custom = next(p for p in merged if p.file_name == "custom_one")
        self.assertTrue(custom.is_custom)
        self.assertEqual(custom.asset_pattern, "custom-*.zip")

    def test_sidebar_folding_and_proportional_splitter(self):
        """Verify sidebar folding rules and responsive embedded splitter widths."""
        self.assertFalse(
            should_fold_plugin(
                PLUGIN_NAMESPACE, has_tasks=False, has_custom_tabs=True, sidebar_mode=SIDEBAR_MODE_ALL
            )
        )
        self.assertTrue(
            should_fold_plugin(
                "ok_cube_duel", has_tasks=True, has_custom_tabs=False, sidebar_mode=SIDEBAR_MODE_TASKS_ONLY
            )
        )
        self.assertFalse(
            should_fold_plugin(
                "ok_team_workshop", has_tasks=False, has_custom_tabs=True, sidebar_mode=SIDEBAR_MODE_TASKS_ONLY
            )
        )
        self.assertFalse(
            should_fold_plugin(
                "ok_cube_duel",
                has_tasks=True,
                has_custom_tabs=False,
                sidebar_mode=SIDEBAR_MODE_TASKS_ONLY,
                override="pinned",
            )
        )
        self.assertTrue(
            should_fold_plugin(
                "ok_team_workshop",
                has_tasks=False,
                has_custom_tabs=True,
                sidebar_mode=SIDEBAR_MODE_TASKS_ONLY,
                override="folded",
            )
        )
        self.assertTrue(
            should_fold_plugin(
                "ok_team_workshop", has_tasks=False, has_custom_tabs=True, sidebar_mode=SIDEBAR_MODE_ALL
            )
        )
        self.assertFalse(
            should_fold_plugin(
                "ok_cube_duel", has_tasks=True, has_custom_tabs=False, sidebar_mode=SIDEBAR_MODE_NONE
            )
        )

        left, right = compute_embedded_splitter_sizes(1000)
        self.assertGreaterEqual(left, 180)
        self.assertLessEqual(left, 260)
        self.assertEqual(left + right, 1000)

    def test_workshop_config_persistence_and_custom_repos(self):
        """Verify config persistence for token, sort mode, overrides, and custom repos."""
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "settings.json"
            cfg = WorkshopConfig(cfg_path)
            cfg.set("sidebar_mode", SIDEBAR_MODE_ALL)
            cfg.set("github_proxy", "gh-proxy.org")
            cfg.set("github_token", "  ghp_example  ")
            cfg.set("installed_sort", INSTALLED_SORT_NAME)
            cfg.set_sidebar_override("ok_team_workshop", "pinned")
            cfg.set_plugin_channel("ok_darts", UPDATE_CHANNEL_BRANCH)
            self.assertTrue(
                cfg.add_custom_repo({"file_name": "my_mod", "script_name": "测试", "repository": "u/my-mod"})
            )
            # Duplicate upsert updates in place rather than duplicating
            self.assertTrue(
                cfg.add_custom_repo({"file_name": "my_mod", "script_name": "测试2", "repository": "u/my-mod"})
            )
            self.assertEqual(len(cfg.custom_repos), 1)
            self.assertEqual(cfg.custom_repos[0]["script_name"], "测试2")

            reloaded = WorkshopConfig(cfg_path)
            self.assertEqual(reloaded.sidebar_mode, SIDEBAR_MODE_ALL)
            self.assertEqual(reloaded.github_proxy, "https://gh-proxy.org/")
            self.assertEqual(reloaded.github_token, "ghp_example")
            self.assertEqual(reloaded.installed_sort, INSTALLED_SORT_NAME)
            self.assertEqual(reloaded.sidebar_override("ok_team_workshop"), "pinned")
            self.assertEqual(reloaded.plugin_channel("ok_darts"), UPDATE_CHANNEL_BRANCH)
            self.assertTrue(reloaded.remove_custom_repo("my_mod"))
            self.assertEqual(reloaded.custom_repos, [])

    def test_ui_formatting_helpers(self):
        """Verify byte, version, and download progress formatting helpers."""
        self.assertEqual(format_version("1.2.3"), "v1.2.3")
        self.assertEqual(format_version("v1.2.3"), "v1.2.3")
        self.assertEqual(format_version("main@abc1234"), "main@abc1234")
        self.assertEqual(format_bytes(512), "512 B")
        self.assertEqual(format_bytes(2048), "2.0 KB")
        self.assertEqual(format_bytes(5 * 1024 * 1024), "5.0 MB")
        msg = format_download_progress("命运博弈", 2 * 1024 * 1024, 4 * 1024 * 1024, prefix="[1/2] ")
        self.assertIn("[1/2]", msg)
        self.assertIn("50%", msg)

    def test_no_imports_from_synthetic_root_package(self):
        """Ensure no plugin module imports symbols from root ``__init__.py`` (not executed by OK-WW)."""
        import ast

        plugin_dir = ROOT / "ok_plugin_workshop"
        for py_file in plugin_dir.rglob("*.py"):
            tree = ast.parse(py_file.read_text(encoding="utf-8"))
            depth = len(py_file.relative_to(plugin_dir).parts) - 1
            for node in ast.walk(tree):
                if isinstance(node, ast.ImportFrom) and node.module is None and node.level == depth + 1:
                    names = [alias.name for alias in node.names]
                    # Only submodule names (files/dirs under plugin_dir) are safe under OK-WW's synthetic package
                    for name in names:
                        is_submodule = (plugin_dir / f"{name}.py").is_file() or (plugin_dir / name).is_dir()
                        self.assertTrue(
                            is_submodule,
                            f"{py_file.relative_to(ROOT)}:{node.lineno} imports non-submodule {name!r} from root __init__.py",
                        )


if __name__ == "__main__":
    unittest.main()
