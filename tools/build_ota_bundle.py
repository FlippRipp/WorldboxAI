#!/usr/bin/env python3
"""Build a self-contained WorldBox OTA / APK code bundle (`worldbox-ota-bundle.zip`)
plus `manifest.json`.

Included in the zip (swappable by OTA without touching user data):
  - backend/               (Python engine & FastAPI server, excluding .env & caches)
  - modules/               (Built-in modules, excluding tests & caches)
  - frontend/dist/         (Prebuilt Vite static UI)
  - jsx_cache/             (Pre-Babel-compiled module JSX so Android needs no Node.js)
  - demo_data/             (Lightweight default templates)
  - release_meta.json      (Commit SHA, timestamp, min_apk_version)

Usage:
    python3 tools/build_ota_bundle.py --out-dir dist_ota --min-apk-version 1
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import zipfile
from datetime import datetime, timezone

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from tools.precompile_modules_jsx import precompile_all  # noqa: E402

_SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache", "node_modules", "venv", ".venv"}
_SKIP_EXTS = (".pyc", ".pyo", ".tmp", ".log")


def _git_commit(repo_root: str) -> str:
    env_sha = os.environ.get("GITHUB_SHA") or os.environ.get("WB_OTA_COMMIT")
    if env_sha:
        return env_sha.strip()
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True
        ).strip()
    except Exception:
        return "dev"


def _add_dir(
    zf: zipfile.ZipFile,
    src_dir: str,
    arc_prefix: str,
    *,
    skip_tests: bool = True,
    skip_files: set[str] | None = None,
) -> int:
    if not os.path.isdir(src_dir):
        return 0
    skip_f = skip_files or set()
    count = 0
    for root, dirs, files in os.walk(src_dir):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for fname in sorted(files):
            if fname in skip_f or fname.endswith(_SKIP_EXTS):
                continue
            if skip_tests and (fname.startswith("test_") or fname == "conftest.py"):
                continue
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, src_dir).replace(os.sep, "/")
            zf.write(full, f"{arc_prefix}/{rel}")
            count += 1
    return count


def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 256), b""):
            h.update(chunk)
    return h.hexdigest()


def build_bundle(
    repo_root: str,
    out_dir: str,
    *,
    min_apk_version: int = 1,
    release_tag: str = "ota-latest",
    github_repo: str = "FlippRipp/WorldboxAI",
    skip_frontend_build: bool = False,
) -> dict:
    frontend_dir = os.path.join(repo_root, "frontend")
    frontend_dist = os.path.join(frontend_dir, "dist")

    if not skip_frontend_build:
        if not os.path.isdir(os.path.join(frontend_dir, "node_modules")):
            subprocess.run(["npm", "ci"], cwd=frontend_dir, check=True)
        subprocess.run(["npm", "run", "build"], cwd=frontend_dir, check=True)

    if not os.path.isfile(os.path.join(frontend_dist, "index.html")):
        raise SystemExit(f"frontend/dist/index.html missing at {frontend_dist}")

    commit = _git_commit(repo_root)
    built_at = datetime.now(timezone.utc).isoformat()
    os.makedirs(out_dir, exist_ok=True)
    bundle_filename = "worldbox-ota-bundle.zip"
    bundle_path = os.path.join(out_dir, bundle_filename)

    with tempfile.TemporaryDirectory(prefix="wb_jsx_precompile_") as jsx_tmp:
        jsx_count = precompile_all(repo_root, jsx_tmp)
        print(f"Precompiled {jsx_count} module JSX/JS files")

        release_meta = {
            "commit": commit,
            "short_commit": commit[:8],
            "built_at": built_at,
            "min_apk_version": min_apk_version,
        }

        total_files = 0
        with zipfile.ZipFile(bundle_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            total_files += _add_dir(
                zf,
                os.path.join(repo_root, "backend"),
                "backend",
                skip_tests=True,
                skip_files={".env"},
            )
            total_files += _add_dir(
                zf,
                os.path.join(repo_root, "modules"),
                "modules",
                skip_tests=True,
            )
            total_files += _add_dir(
                zf,
                frontend_dist,
                "frontend/dist",
                skip_tests=False,
            )
            total_files += _add_dir(
                zf,
                jsx_tmp,
                "jsx_cache",
                skip_tests=False,
            )
            total_files += _add_dir(
                zf,
                os.path.join(repo_root, "demo_data"),
                "demo_data",
                skip_tests=False,
            )
            zf.writestr("release_meta.json", json.dumps(release_meta, indent=2))
            total_files += 1

    sha256 = _sha256_file(bundle_path)
    size = os.path.getsize(bundle_path)
    base_dl = f"https://github.com/{github_repo}/releases/download/{release_tag}"
    manifest = {
        "commit": commit,
        "short_commit": commit[:8],
        "built_at": built_at,
        "min_apk_version": min_apk_version,
        "bundle_filename": bundle_filename,
        "bundle_url": f"{base_dl}/{bundle_filename}",
        "bundle_sha256": sha256,
        "bundle_size": size,
        "apk_url": f"{base_dl}/WorldBox-arm64.apk",
        "file_count": total_files,
    }
    manifest_path = os.path.join(out_dir, "manifest.json")
    with open(manifest_path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)

    print(
        f"Built {bundle_path} ({size / (1024 * 1024):.2f} MB, {total_files} files, sha256={sha256[:12]}...)"
    )
    return manifest


def main() -> None:
    parser = argparse.ArgumentParser(description="Build WorldBox OTA bundle and manifest.json.")
    parser.add_argument("--repo-root", default=REPO_ROOT)
    parser.add_argument("--out-dir", default=os.path.join(REPO_ROOT, "dist_ota"))
    parser.add_argument("--min-apk-version", type=int, default=1)
    parser.add_argument("--release-tag", default="ota-latest")
    parser.add_argument("--github-repo", default="FlippRipp/WorldboxAI")
    parser.add_argument("--skip-frontend-build", action="store_true")
    args = parser.parse_args()
    build_bundle(
        os.path.abspath(args.repo_root),
        os.path.abspath(args.out_dir),
        min_apk_version=args.min_apk_version,
        release_tag=args.release_tag,
        github_repo=args.github_repo,
        skip_frontend_build=args.skip_frontend_build,
    )


if __name__ == "__main__":
    main()
