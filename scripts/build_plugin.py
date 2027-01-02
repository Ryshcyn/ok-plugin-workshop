"""Package, validate, and optionally install ``ok_plugin_workshop`` into OK-WW."""
from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import zipfile
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_SRC = ROOT / "ok_plugin_workshop"
ROOT_REGISTRY = ROOT / "registry.json"
BUNDLED_REGISTRY = PLUGIN_SRC / "bundled_registry.json"

EXCLUDE_DIRS = {"__pycache__", ".pytest_cache"}
EXCLUDE_SUFFIXES = {".pyc", ".pyo"}


def detect_ok_import_dir() -> Path:
    """Locate OK-WW's ``working/ok_import`` directory via env vars or ancestor probing.

    Resolution order:
    1. ``OK_IMPORT_DIR`` environment variable (direct path to ``ok_import``).
    2. ``OK_WW_DIR`` environment variable (root OK-WW installation directory).
    3. Walking parent directories of this repository for ``data/apps/ok-ww/working/ok_import``.
    4. Fallback relative path ``ROOT / 'dist' / 'ok_import'``.
    """
    env_import = os.environ.get("OK_IMPORT_DIR", "").strip()
    if env_import:
        return Path(env_import).expanduser().resolve()

    env_root = os.environ.get("OK_WW_DIR", "").strip()
    if env_root:
        return (Path(env_root).expanduser() / "data" / "apps" / "ok-ww" / "working" / "ok_import").resolve()

    for ancestor in ROOT.parents:
        candidate = ancestor / "data" / "apps" / "ok-ww" / "working" / "ok_import"
        if candidate.parent.is_dir():
            return candidate.resolve()

    return (ROOT / "dist" / "ok_import").resolve()


def sync_bundled_registry() -> None:
    """Synchronize ``ok_plugin_workshop/bundled_registry.json`` with root ``registry.json``."""
    if ROOT_REGISTRY.is_file():
        data = json.loads(ROOT_REGISTRY.read_text(encoding="utf-8"))
        BUNDLED_REGISTRY.write_text(
            json.dumps(data, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def check_bundled_registry_sync() -> bool:
    """Return ``True`` if ``bundled_registry.json`` has identical JSON content to ``registry.json``."""
    if not ROOT_REGISTRY.is_file() or not BUNDLED_REGISTRY.is_file():
        return False
    root_data = json.loads(ROOT_REGISTRY.read_text(encoding="utf-8-sig"))
    bundled_data = json.loads(BUNDLED_REGISTRY.read_text(encoding="utf-8-sig"))
    return root_data == bundled_data


def iter_plugin_files(src: Path):
    """Yield all distributable files under ``src``, excluding caches and bytecode."""
    for p in sorted(src.rglob("*")):
        if not p.is_file():
            continue
        if any(part in EXCLUDE_DIRS for part in p.parts):
            continue
        if p.suffix in EXCLUDE_SUFFIXES:
            continue
        yield p


def build_zip(out_dir: Path) -> Path:
    """Build a distributable ``ok-plugin-workshop-<version>.zip`` inside ``out_dir``."""
    sync_bundled_registry()
    manifest = json.loads((PLUGIN_SRC / "manifest.json").read_text(encoding="utf-8"))
    version = manifest.get("version", "1.0.0")
    out_dir.mkdir(parents=True, exist_ok=True)
    zip_path = out_dir / f"ok-plugin-workshop-{version}.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in iter_plugin_files(PLUGIN_SRC):
            arcname = file_path.relative_to(PLUGIN_SRC).as_posix()
            zf.write(file_path, arcname)
    print(f"Built archive: {zip_path} ({zip_path.stat().st_size} bytes)")
    return zip_path


def install_to_ok_import(ok_import_dir: Path, keep_backup: bool = False) -> Path:
    """Install ``ok_plugin_workshop`` directly into ``ok_import_dir``."""
    sync_bundled_registry()
    manifest = json.loads((PLUGIN_SRC / "manifest.json").read_text(encoding="utf-8"))
    plugin_id = manifest["file_name"]
    target = ok_import_dir / plugin_id
    ok_import_dir.mkdir(parents=True, exist_ok=True)
    if target.exists():
        if keep_backup:
            ts = datetime.now().strftime("%Y%m%d_%H%M%S")
            backup = ok_import_dir / f"{plugin_id}.bak-{ts}"
            shutil.move(str(target), str(backup))
            print(f"Backed up previous install to: {backup}")
        else:
            shutil.rmtree(target)
    target.mkdir(parents=True, exist_ok=True)
    for file_path in iter_plugin_files(PLUGIN_SRC):
        rel = file_path.relative_to(PLUGIN_SRC)
        dest = target / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(file_path, dest)
    print(f"Installed plugin to: {target}")
    return target


def main() -> None:
    """CLI entry point for building, checking sync, and installing Plugin Workshop."""
    parser = argparse.ArgumentParser(description="Build and install ok_plugin_workshop plugin")
    parser.add_argument("--dist", type=Path, default=ROOT / "dist")
    parser.add_argument("--install", action="store_true", help="Install directly to OK-WW ok_import")
    parser.add_argument("--backup", action="store_true", help="Keep timestamped backup folder in ok_import")
    parser.add_argument(
        "--ok-import",
        type=Path,
        default=None,
        help="Target ok_import directory (auto-detected via OK_IMPORT_DIR / OK_WW_DIR when omitted)",
    )
    parser.add_argument(
        "--check-sync",
        action="store_true",
        help="Verify registry.json and bundled_registry.json match without building",
    )
    args = parser.parse_args()

    if args.check_sync:
        if check_bundled_registry_sync():
            print("registry.json and bundled_registry.json are in sync.")
            return
        print("ERROR: bundled_registry.json is out of sync with registry.json!", file=sys.stderr)
        sys.exit(1)

    build_zip(args.dist)
    if args.install:
        target_dir = args.ok_import if args.ok_import is not None else detect_ok_import_dir()
        install_to_ok_import(target_dir, keep_backup=args.backup)


if __name__ == "__main__":
    main()
