"""Full backup export/import and Termux-to-Android migration helpers.

Archives all user-owned state (saves, worlds, characters, lorebooks, scenarios,
prompt presets, prompt library, theme, global settings, provider API keys,
module state, custom third-party modules, and .env) into a single portable
`.zip` that can be restored on Android, desktop, or Termux.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import time
import zipfile
from datetime import datetime, timezone
from typing import Any, Optional

BACKUP_FORMAT_VERSION = 1

# Transient / host-specific directories omitted from portable backups.
_SKIP_DIR_NAMES = {"__pycache__", "debug_bridge", ".git", "tmp", "node_modules"}
_SKIP_FILE_SUFFIXES = (".tmp", ".lock", ".pyc")
_SKIP_RELATIVE_DATA_DIRS = {"logs"}

# Stock built-in WorldBox module folder names & IDs (already shipped with APK/OTA).
_BUILTIN_MODULE_NAMES = {
    "wb_character_tracker", "character_tracker",
    "wb_core_rpg", "core_rpg",
    "wb_image_gen", "image_gen",
    "wb_inventory", "inventory",
    "wb_npc_system", "npc_system",
    "wb_plot_director", "plot_director",
    "wb_test_sidebar", "test_sidebar",
    "wb_time_tracker", "time_tracker",
    "wb_tts", "tts",
    "wb_worldgen", "worldgen",
}

# Maximum uncompressed total size allowed on restore (2 GB safety cap).
MAX_RESTORE_BYTES = 2 * 1024 * 1024 * 1024


class BackupError(ValueError):
    """User-reportable backup/restore error."""


def _count_items(directory: str, predicate) -> int:
    if not os.path.isdir(directory):
        return 0
    try:
        return sum(1 for name in os.listdir(directory) if predicate(os.path.join(directory, name), name))
    except OSError:
        return 0


def _read_installed_module_ids(global_data_dir: str) -> set[str]:
    state_path = os.path.join(global_data_dir, "modules_state.json")
    if not os.path.isfile(state_path):
        return set()
    try:
        with open(state_path, "r", encoding="utf-8") as f:
            raw = json.load(f)
        installed = raw.get("installed", [])
        if isinstance(installed, list):
            return {m for m in installed if isinstance(m, str)}
    except Exception:
        pass
    return set()


def discover_custom_module_dirs(
    global_data_dir: str,
    modules_dir: Optional[str] = None,
    user_modules_dir: Optional[str] = None,
) -> list[tuple[str, str]]:
    """Return `[(folder_name, abs_path), ...]` for all user-installed or custom
    third-party modules found in `user_modules_dir` or `modules_dir`.

    Matches:
      - Every valid module folder inside `user_modules_dir` (e.g. `data/user_modules/`),
      - Every folder inside `modules_dir` whose manifest ID is listed in
        `modules_state.json["installed"]`, or whose folder/ID is not one of the
        stock built-in WorldBox modules (catching manually dropped-in modules).
    """
    installed_ids = _read_installed_module_ids(global_data_dir)
    found: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    seen_folders: set[str] = set()

    def _scan(root: Optional[str], *, treat_all_as_custom: bool) -> None:
        if not root or not os.path.isdir(root):
            return
        for item in sorted(os.listdir(root)):
            if item.startswith(".") or item in _SKIP_DIR_NAMES:
                continue
            cand = os.path.join(root, item)
            manifest_path = os.path.join(cand, "manifest.json")
            if not (os.path.isdir(cand) and os.path.isfile(manifest_path)):
                continue
            try:
                with open(manifest_path, "r", encoding="utf-8") as f:
                    manifest = json.load(f)
                mod_id = str(manifest.get("id") or "").strip()
            except Exception:
                continue
            if not mod_id:
                continue
            is_custom = (
                treat_all_as_custom
                or mod_id in installed_ids
                or (item not in _BUILTIN_MODULE_NAMES and mod_id not in _BUILTIN_MODULE_NAMES)
            )
            if not is_custom:
                continue
            if mod_id in seen_ids:
                continue
            folder_name = item
            if folder_name in seen_folders:
                folder_name = mod_id
            seen_ids.add(mod_id)
            seen_folders.add(folder_name)
            found.append((folder_name, cand))

    # Prefer user_modules_dir first, then fall back to built-in modules_dir
    # (where desktop/Termux installs custom modules by default).
    effective_user_dir = user_modules_dir or os.path.join(global_data_dir, "user_modules")
    _scan(effective_user_dir, treat_all_as_custom=True)
    _scan(modules_dir, treat_all_as_custom=False)
    return found


def summarize_user_data(
    data_dir: str,
    global_data_dir: str,
    backend_env_path: Optional[str] = None,
    *,
    modules_dir: Optional[str] = None,
    user_modules_dir: Optional[str] = None,
) -> dict[str, Any]:
    """Return non-sensitive counts describing the user's local WorldBox data."""
    saves_dir = os.path.join(data_dir, "saves")
    saves = _count_items(
        saves_dir,
        lambda p, n: n.endswith(".wbx") or (os.path.isdir(p) and not n.startswith(".")),
    )
    worlds_dir = os.path.join(data_dir, "worlds")
    worlds = _count_items(worlds_dir, lambda p, n: not n.startswith("."))
    chars_dir = os.path.join(data_dir, "characters")
    characters = _count_items(chars_dir, lambda p, n: n.endswith(".json") or os.path.isdir(p))
    lore_dir = os.path.join(data_dir, "lorebooks")
    lorebooks = _count_items(lore_dir, lambda p, n: n.endswith(".json") and n != "links.json")
    scenarios_dir = os.path.join(data_dir, "scenarios")
    scenarios = _count_items(scenarios_dir, lambda p, n: n.endswith(".json"))
    custom_modules = len(
        discover_custom_module_dirs(
            global_data_dir, modules_dir=modules_dir, user_modules_dir=user_modules_dir
        )
    )

    providers_dir = os.path.join(global_data_dir, "providers")
    has_provider_configs = False
    if os.path.isdir(providers_dir):
        for root, _, files in os.walk(providers_dir):
            if "config.json" in files:
                has_provider_configs = True
                break

    has_env = bool(
        (backend_env_path and os.path.isfile(backend_env_path))
        or os.path.isfile(os.path.join(global_data_dir, ".env"))
    )

    return {
        "saves": saves,
        "worlds": worlds,
        "characters": characters,
        "lorebooks": lorebooks,
        "scenarios": scenarios,
        "custom_modules": custom_modules,
        "has_provider_configs": has_provider_configs,
        "has_env": has_env,
        "android": bool(os.environ.get("WB_ANDROID")),
    }


def _should_skip_file(filename: str) -> bool:
    return filename.endswith(_SKIP_FILE_SUFFIXES)


def _add_tree(
    zf: zipfile.ZipFile,
    src_root: str,
    arc_prefix: str,
    *,
    skip_top_dirs: set[str] | None = None,
    include_secrets: bool = True,
    seen_arcnames: set[str] | None = None,
) -> int:
    if not os.path.isdir(src_root):
        return 0
    count = 0
    skip_top = skip_top_dirs or set()
    seen = seen_arcnames if seen_arcnames is not None else set()

    for root, dirs, files in os.walk(src_root):
        rel_root = os.path.relpath(root, src_root)
        is_top = rel_root == "."
        filtered_dirs = []
        for d in sorted(dirs):
            if d in _SKIP_DIR_NAMES:
                continue
            if is_top and d in skip_top:
                continue
            if not include_secrets and is_top and d == "providers":
                continue
            filtered_dirs.append(d)
        dirs[:] = filtered_dirs

        for fname in sorted(files):
            if _should_skip_file(fname):
                continue
            if not include_secrets and fname in (".env", "credentials.json"):
                continue
            full = os.path.join(root, fname)
            if not os.path.isfile(full):
                continue
            rel = fname if is_top else os.path.join(rel_root, fname)
            arcname = f"{arc_prefix}/{rel.replace(os.sep, '/')}"
            if arcname in seen:
                continue
            seen.add(arcname)
            zf.write(full, arcname)
            count += 1
    return count


def create_backup_archive(
    out_path: str,
    data_dir: str,
    global_data_dir: str,
    backend_env_path: Optional[str] = None,
    *,
    modules_dir: Optional[str] = None,
    user_modules_dir: Optional[str] = None,
    include_secrets: bool = True,
    include_logs: bool = False,
) -> dict[str, Any]:
    """Write a portable WorldBox backup `.zip` to `out_path` and return its manifest."""
    data_real = os.path.realpath(data_dir)
    global_real = os.path.realpath(global_data_dir)
    same_root = data_real == global_real

    summary = summarize_user_data(
        data_dir,
        global_data_dir,
        backend_env_path,
        modules_dir=modules_dir,
        user_modules_dir=user_modules_dir,
    )
    seen: set[str] = set()
    # Archive custom modules uniformly under global/user_modules/ below so they
    # aren't duplicated if user_modules/ already lives inside data_dir.
    skip_data_top = {"user_modules"} if include_logs else (set(_SKIP_RELATIVE_DATA_DIRS) | {"user_modules"})

    os.makedirs(os.path.dirname(os.path.abspath(out_path)), exist_ok=True)
    with zipfile.ZipFile(out_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
        data_files = _add_tree(
            zf,
            data_dir,
            "data",
            skip_top_dirs=skip_data_top,
            include_secrets=include_secrets,
            seen_arcnames=seen,
        )
        global_files = 0
        if not same_root:
            # Archive app-global state separately when profile data_dir differs.
            global_files = _add_tree(
                zf,
                global_data_dir,
                "global",
                skip_top_dirs={"saves", "worlds", "characters", "lorebooks", "scenarios", "logs", "user_modules"},
                include_secrets=include_secrets,
                seen_arcnames=seen,
            )

        # Archive custom / third-party modules under global/user_modules/<folder>/
        # so both Python restore_backup_archive and Android's TermuxMigrationHelper
        # unpack them cleanly into <global_data_dir>/user_modules/.
        custom_mods = discover_custom_module_dirs(
            global_data_dir, modules_dir=modules_dir, user_modules_dir=user_modules_dir
        )
        custom_mod_files = 0
        for folder_name, mod_path in custom_mods:
            custom_mod_files += _add_tree(
                zf,
                mod_path,
                f"global/user_modules/{folder_name}",
                include_secrets=include_secrets,
                seen_arcnames=seen,
            )

        # Preserve backend/.env or global_data_dir/.env under global/.env
        if include_secrets:
            env_candidates = [
                os.path.join(global_data_dir, ".env"),
                backend_env_path,
            ]
            for env_path in env_candidates:
                if env_path and os.path.isfile(env_path) and "global/.env" not in seen:
                    zf.write(env_path, "global/.env")
                    seen.add("global/.env")
                    global_files += 1
                    break

        manifest = {
            "format_version": BACKUP_FORMAT_VERSION,
            "created_at": datetime.now(timezone.utc).isoformat(),
            "includes_secrets": include_secrets,
            "includes_logs": include_logs,
            "file_count": data_files + global_files + custom_mod_files,
            "custom_modules": [folder for folder, _ in custom_mods],
            "summary": summary,
        }
        zf.writestr("backup_manifest.json", json.dumps(manifest, indent=2))

    return manifest


def _safe_target_path(root_dir: str, rel_posix: str) -> str:
    parts = [p for p in rel_posix.split("/") if p and p != "."]
    if not parts or any(p == ".." or "\\" in p for p in parts):
        raise BackupError(f"Unsafe path in backup archive: {rel_posix}")
    root_real = os.path.realpath(root_dir)
    dest = os.path.realpath(os.path.join(root_real, *parts))
    if not (dest == root_real or dest.startswith(root_real + os.sep)):
        raise BackupError(f"Path escapes target directory: {rel_posix}")
    return dest


def restore_backup_archive(
    zip_path: str,
    data_dir: str,
    global_data_dir: str,
) -> dict[str, Any]:
    """Restore a WorldBox backup `.zip` into `data_dir` and `global_data_dir`."""
    if not os.path.isfile(zip_path):
        raise BackupError("Backup file not found.")
    if not zipfile.is_zipfile(zip_path):
        raise BackupError("Uploaded file is not a valid ZIP archive.")

    os.makedirs(data_dir, exist_ok=True)
    os.makedirs(global_data_dir, exist_ok=True)

    with zipfile.ZipFile(zip_path, "r") as zf:
        infos = zf.infolist()
        total_bytes = sum(i.file_size for i in infos)
        if total_bytes > MAX_RESTORE_BYTES:
            raise BackupError("Backup archive exceeds maximum supported size (2 GB).")

        names = {i.filename for i in infos}
        has_manifest = "backup_manifest.json" in names
        has_data = any(n.startswith("data/") for n in names)
        has_global = any(n.startswith("global/") for n in names)
        if not (has_manifest or has_data or has_global):
            raise BackupError(
                "Archive does not look like a WorldBox backup (missing backup_manifest.json and data/)."
            )

        manifest = {}
        if has_manifest:
            try:
                manifest = json.loads(zf.read("backup_manifest.json").decode("utf-8"))
            except Exception as exc:
                raise BackupError(f"Corrupt backup_manifest.json: {exc}") from exc

        # Validate all archive paths before writing anything to disk.
        extraction_plan: list[tuple[zipfile.ZipInfo, str]] = []
        for info in infos:
            if info.is_dir():
                continue
            fname = info.filename
            if fname == "backup_manifest.json":
                continue
            if fname.startswith("data/"):
                rel = fname[len("data/"):]
                # Providers / modules_state / user_modules live in global_data_dir when split.
                if rel.startswith(("providers/", "user_modules/")) or rel == "modules_state.json":
                    dest = _safe_target_path(global_data_dir, rel)
                else:
                    dest = _safe_target_path(data_dir, rel)
                extraction_plan.append((info, dest))
            elif fname.startswith("global/"):
                rel = fname[len("global/"):]
                dest = _safe_target_path(global_data_dir, rel)
                extraction_plan.append((info, dest))

        files_restored = 0
        for info, dest in extraction_plan:
            os.makedirs(os.path.dirname(dest), exist_ok=True)
            with zf.open(info, "r") as src, open(dest, "wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 256)
            files_restored += 1

    return {
        "files_restored": files_restored,
        "manifest": manifest,
        "summary": summarize_user_data(data_dir, global_data_dir),
        "needs_restart": True,
    }


class MigrationTokenStore:
    """Short-lived 6-digit numeric transfer codes for live Termux -> APK migration.

    Prevents any arbitrary app on the phone from pulling API keys over loopback
    without explicit user confirmation in the running Termux WorldBox instance.
    """

    def __init__(self, ttl_seconds: int = 300):
        self.ttl_seconds = ttl_seconds
        self._code: Optional[str] = None
        self._expires_at: float = 0.0

    def generate(self) -> dict[str, Any]:
        code = f"{secrets.randbelow(1_000_000):06d}"
        self._code = code
        self._expires_at = time.time() + self.ttl_seconds
        return {
            "code": code,
            "expires_at": int(self._expires_at),
            "ttl_seconds": self.ttl_seconds,
        }

    def status(self) -> dict[str, Any]:
        now = time.time()
        if not self._code or now >= self._expires_at:
            self._code = None
            return {"active": False, "expires_at": 0}
        return {
            "active": True,
            "expires_at": int(self._expires_at),
            "remaining_seconds": max(0, int(self._expires_at - now)),
        }

    def verify_and_consume(self, candidate: str) -> bool:
        now = time.time()
        if not self._code or now >= self._expires_at:
            self._code = None
            return False
        cleaned = (candidate or "").strip().replace(" ", "").replace("-", "")
        if not cleaned:
            return False
        ok = secrets.compare_digest(cleaned, self._code)
        if ok:
            self._code = None
            self._expires_at = 0.0
        return ok


_HEX_SHA_RE = __import__("re").compile(r"^[0-9a-fA-F]{7,40}$")
DEFAULT_GITHUB_REPO = "FlippRipp/WorldboxAI"


def _clean_ref(value: Optional[str]) -> str:
    v = (value or "").strip()
    if v == "main" or _HEX_SHA_RE.match(v):
        return v
    return ""


def _parse_github_commit(item: dict[str, Any]) -> dict[str, Any]:
    sha = str(item.get("sha") or "")
    commit_obj = item.get("commit") or {}
    raw_msg = str(commit_obj.get("message") or "").strip()
    lines = raw_msg.splitlines()
    title = lines[0].strip() if lines else "(no message)"
    body = "\n".join(lines[1:]).strip() if len(lines) > 1 else ""
    author_obj = commit_obj.get("author") or {}
    return {
        "sha": sha,
        "short_sha": sha[:7],
        "title": title,
        "body": body,
        "date": str(author_obj.get("date") or ""),
        "author": str(author_obj.get("name") or ""),
    }


async def fetch_github_changelog(
    from_commit: Optional[str] = None,
    to_commit: Optional[str] = None,
    *,
    limit: int = 12,
    github_repo: str = DEFAULT_GITHUB_REPO,
) -> dict[str, Any]:
    """Fetch human-readable commit entries between `from_commit` and `to_commit`
    from GitHub (or recent commits when `from_commit` is omitted). Never raises
    on network/rate-limit failures so the UI can degrade cleanly."""
    import httpx

    safe_limit = max(1, min(int(limit or 12), 30))
    frm = _clean_ref(from_commit)
    to = _clean_ref(to_commit) or "main"

    use_compare = bool(frm and to and frm != "main" and to != "main" and not to.startswith(frm) and not frm.startswith(to))
    if use_compare:
        api_url = f"https://api.github.com/repos/{github_repo}/compare/{frm}...{to}"
        web_url = f"https://github.com/{github_repo}/compare/{frm[:8]}...{to[:8]}"
    else:
        api_url = f"https://api.github.com/repos/{github_repo}/commits?sha={to}&per_page={safe_limit}"
        web_url = f"https://github.com/{github_repo}/commits/{to[:8] if to != 'main' else 'main'}"

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "WorldBoxAI-Changelog",
    }

    try:
        async with httpx.AsyncClient(timeout=5.0, follow_redirects=True) as client:
            resp = await client.get(api_url, headers=headers)
            if resp.status_code != 200:
                return {
                    "from_commit": frm,
                    "to_commit": to,
                    "commits": [],
                    "total_commits": 0,
                    "compare_url": web_url,
                    "offline": True,
                }
            data = resp.json()
    except Exception:
        return {
            "from_commit": frm,
            "to_commit": to,
            "commits": [],
            "total_commits": 0,
            "compare_url": web_url,
            "offline": True,
        }

    if use_compare and isinstance(data, dict):
        raw_commits = list(reversed(data.get("commits") or []))
        total = int(data.get("total_commits") or len(raw_commits))
        commits = [_parse_github_commit(c) for c in raw_commits[:safe_limit]]
    elif isinstance(data, list):
        commits = [_parse_github_commit(c) for c in data[:safe_limit]]
        total = len(commits)
    else:
        commits = []
        total = 0

    return {
        "from_commit": frm,
        "to_commit": to,
        "commits": commits,
        "total_commits": total,
        "compare_url": web_url,
        "offline": False,
    }
