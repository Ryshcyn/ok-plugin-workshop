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
    compare_plugin_versions,
    is_newer_version,
    make_source_metadata,
    parse_github_repo,
    read_local_plugin_source,
    repackage_plugin_archive,
)
from ok_plugin_workshop.registry import (
    fetch_online_registry,
    load_bundled_registry,
    merge_registry_with_custom,
)
from ok_plugin_workshop.sidebar_manager import should_fold_plugin
from ok_plugin_workshop.workshop_config import (
    PLUGIN_NAMESPACE,
    SIDEBAR_MODE_ALL,
    SIDEBAR_MODE_NONE,
    SIDEBAR_MODE_TASKS_ONLY,
    UPDATE_CHANNEL_BRANCH,
    UPDATE_CHANNEL_RELEASE,
    WorkshopConfig,
    normalize_proxy_prefix,
)


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, content: bytes = b""):
        self.status_code = status_code
        self._payload = payload
        self._content = content
        self.headers = {"Content-Length": str(len(content))}

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload

    def iter_content(self, chunk_size: int = 65536):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class _FakeSession:
    def __init__(self, routes: dict[str, _FakeResponse]):
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, **kwargs):
        self.calls.append(url)
        if url in self.routes:
            return self.routes[url]
        return _FakeResponse(404)


class PluginWorkshopTests(unittest.TestCase):
    def test_parse_github_repo_variants(self):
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
        self.assertTrue(is_newer_version("v1.2.6", "1.2.5"))
        self.assertTrue(is_newer_version("1.10.0", "1.2.9"))
        self.assertFalse(is_newer_version("1.2.5", "v1.2.5"))
        self.assertGreater(compare_plugin_versions("1.0.0", "1.0.0-beta.1"), 0)

    def test_repackage_nested_github_branch_zip(self):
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
        with tempfile.TemporaryDirectory() as td:
            tmp_path = Path(td)
            bad_zip = tmp_path / "bad.zip"
            with zipfile.ZipFile(bad_zip, "w") as zf:
                zf.writestr("../escape.txt", "boom")
            with self.assertRaises(ValueError):
                repackage_plugin_archive(bad_zip, tmp_path / "out.zip")

    def test_source_metadata_roundtrip(self):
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
        session = _FakeSession({
            "https://api.github.com/repos/Ryshcyn/ok-cube-duel/releases": _FakeResponse(
                200,
                [
                    {
                        "tag_name": "v1.3.0",
                        "name": "v1.3.0",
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
            session=session,
        )
        self.assertTrue(rel["has_update"])
        self.assertEqual(rel["latest_label"], "v1.3.0")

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

    def test_registry_bundled_and_online_fallback(self):
        bundled, updated_at = load_bundled_registry()
        self.assertGreaterEqual(len(bundled), 5)
        self.assertTrue(any(p.file_name == PLUGIN_NAMESPACE for p in bundled))
        self.assertFalse(any(p.file_name == "second_sola_dream" for p in bundled))
        self.assertTrue(bool(updated_at))

        dead_session = _FakeSession({})
        plugins, _dt, source = fetch_online_registry(
            ["https://raw.githubusercontent.com/a/b/main/registry.json"],
            session=dead_session,
        )
        self.assertEqual(source, "bundled")
        self.assertGreaterEqual(len(plugins), 5)

        merged = merge_registry_with_custom(
            plugins,
            [{"file_name": "custom_one", "script_name": "自定义", "repository": "someone/custom"}],
        )
        self.assertTrue(any(p.file_name == "custom_one" for p in merged))

    def test_sidebar_folding_policy(self):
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

    def test_workshop_config_persistence(self):
        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "settings.json"
            cfg = WorkshopConfig(cfg_path)
            cfg.set("sidebar_mode", SIDEBAR_MODE_ALL)
            cfg.set("github_proxy", "gh-proxy.org")
            cfg.set_sidebar_override("ok_team_workshop", "pinned")
            cfg.set_plugin_channel("ok_darts", UPDATE_CHANNEL_BRANCH)

            reloaded = WorkshopConfig(cfg_path)
            self.assertEqual(reloaded.sidebar_mode, SIDEBAR_MODE_ALL)
            self.assertEqual(reloaded.github_proxy, "https://gh-proxy.org/")
            self.assertEqual(reloaded.sidebar_override("ok_team_workshop"), "pinned")
            self.assertEqual(reloaded.plugin_channel("ok_darts"), UPDATE_CHANNEL_BRANCH)


if __name__ == "__main__":
    unittest.main()
