#!/usr/bin/env python3
"""Precompile all module .jsx/.js UI files into a content-addressed `jsx_cache/`.

Used when building the Android APK or OTA release bundles so the mobile app
never needs Node.js on-device and skips downloading/running the 2.8 MB
`@babel/standalone` bundle in the WebView.

Usage:
    python3 tools/precompile_modules_jsx.py --out path/to/jsx_cache
"""

from __future__ import annotations

import argparse
import hashlib
import os
import sys

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from backend.engine.jsx_compiler import _batch_compile_jsx  # noqa: E402


def precompile_all(repo_root: str, out_dir: str) -> int:
    modules_dir = os.path.join(repo_root, "modules")
    if not os.path.isdir(modules_dir):
        raise SystemExit(f"modules directory not found: {modules_dir}")

    sources: dict[str, str] = {}
    hashes: dict[str, str] = {}
    for root, dirs, files in os.walk(modules_dir):
        dirs[:] = [d for d in dirs if d not in ("__pycache__", "node_modules", ".git")]
        for fname in sorted(files):
            if not fname.endswith((".jsx", ".js")):
                continue
            full = os.path.join(root, fname)
            rel = os.path.relpath(full, modules_dir).replace(os.sep, "/")
            with open(full, "r", encoding="utf-8") as f:
                src = f.read()
            sources[rel] = src
            hashes[rel] = hashlib.sha1(src.encode("utf-8")).hexdigest()

    if not sources:
        os.makedirs(out_dir, exist_ok=True)
        return 0

    compiled = _batch_compile_jsx(sources, repo_root)
    if compiled is None:
        raise SystemExit(
            "Failed to compile module JSX via Node + @babel/standalone. "
            "Ensure `npm install` has been run in `frontend/` and `node` is on PATH."
        )

    os.makedirs(out_dir, exist_ok=True)
    for rel, code in compiled.items():
        dst = os.path.join(out_dir, f"{hashes[rel]}.cjs")
        with open(dst, "w", encoding="utf-8") as f:
            f.write(code)
    return len(compiled)


def main() -> None:
    parser = argparse.ArgumentParser(description="Precompile module JSX files for mobile/OTA builds.")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Repository root directory")
    parser.add_argument("--out", default=os.path.join(REPO_ROOT, "jsx_cache"), help="Output cache directory")
    args = parser.parse_args()
    count = precompile_all(os.path.abspath(args.repo_root), os.path.abspath(args.out))
    print(f"Precompiled {count} module JSX/JS files into {args.out}")


if __name__ == "__main__":
    main()
