#!/usr/bin/env python3
"""Create a portable WorldBox backup `.zip` from the command line (great for Termux).

Usage:
    python3 tools/export_backup.py
    python3 tools/export_backup.py --out /sdcard/Download/worldbox-backup.zip
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import datetime

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if REPO_ROOT not in sys.path:
    sys.path.insert(0, REPO_ROOT)

from backend.engine.backup_manager import create_backup_archive  # noqa: E402


def _default_out_path() -> str:
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    fname = f"worldbox-backup-{stamp}.zip"
    # On Termux with storage access, drop directly into Android's Downloads folder.
    for candidate in ("/sdcard/Download", os.path.expanduser("~/storage/downloads")):
        if os.path.isdir(candidate) and os.access(candidate, os.W_OK):
            return os.path.join(candidate, fname)
    return os.path.join(REPO_ROOT, fname)


def main() -> None:
    parser = argparse.ArgumentParser(description="Export a full WorldBox backup ZIP for migration.")
    parser.add_argument("--out", default=None, help="Output ZIP path (defaults to Android Downloads if writable)")
    parser.add_argument("--no-secrets", action="store_true", help="Exclude API keys and .env")
    parser.add_argument("--include-logs", action="store_true", help="Include LLM call logs")
    args = parser.parse_args()

    global_data_dir = os.path.abspath(os.environ.get("WB_GLOBAL_DATA_DIR") or os.path.join(REPO_ROOT, "data"))
    data_dir = os.path.abspath(os.environ.get("WB_DATA_DIR") or global_data_dir)
    modules_dir = os.path.abspath(os.environ.get("WB_MODULES_DIR") or os.path.join(REPO_ROOT, "modules"))
    user_modules_dir = os.path.abspath(os.environ.get("WB_USER_MODULES_DIR") or os.path.join(global_data_dir, "user_modules"))
    backend_env = os.path.join(REPO_ROOT, "backend", ".env")
    out_path = os.path.abspath(args.out or _default_out_path())

    manifest = create_backup_archive(
        out_path,
        data_dir,
        global_data_dir,
        backend_env_path=backend_env,
        modules_dir=modules_dir,
        user_modules_dir=user_modules_dir,
        include_secrets=not args.no_secrets,
        include_logs=args.include_logs,
    )
    size_mb = os.path.getsize(out_path) / (1024 * 1024)
    print(f"Backup written to: {out_path} ({size_mb:.2f} MB, {manifest['file_count']} files)")
    print(f"Summary: {manifest['summary']}")


if __name__ == "__main__":
    main()
