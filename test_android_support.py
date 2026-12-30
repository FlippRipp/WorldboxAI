"""Tests for Android APK / OTA support: numpy vec_distance_l2 fallback,
bundled JSX cache, portable backup/restore, and Termux migration tokens."""

import hashlib
import os
import sqlite3
import tempfile
import zipfile

import numpy as np
import pytest

from backend.engine import jsx_compiler, memory
from backend.engine.backup_manager import (
    BackupError,
    MigrationTokenStore,
    create_backup_archive,
    restore_backup_archive,
    summarize_user_data,
)


def test_numpy_vec_distance_l2_matches_euclidean():
    a = memory._serialize([1.0, 2.0, 3.0, 4.0])
    b = memory._serialize([4.0, 6.0, 3.0, 4.0])
    dist = memory._py_vec_distance_l2(a, b)
    assert dist == pytest.approx(5.0, abs=1e-5)
    assert memory._py_vec_distance_l2(a, a) == pytest.approx(0.0, abs=1e-6)
    assert memory._py_vec_distance_l2(None, b) is None
    assert memory._py_vec_distance_l2(a, memory._serialize([1.0, 2.0])) is None


def test_memory_connect_uses_numpy_fallback_when_extensions_unavailable(monkeypatch, tmp_path):
    db_path = str(tmp_path / "mem.db")
    real_connect = sqlite3.connect

    class NoExtConn:
        """Minimal wrapper mimicking Chaquopy's sqlite3.Connection without enable_load_extension."""

        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            if name in ("enable_load_extension", "load_extension"):
                raise AttributeError(name)
            return getattr(self._inner, name)

        @property
        def row_factory(self):
            return self._inner.row_factory

        @row_factory.setter
        def row_factory(self, val):
            self._inner.row_factory = val

    monkeypatch.setattr(memory.sqlite3, "connect", lambda *a, **kw: NoExtConn(real_connect(*a, **kw)))

    conn = memory._connect(db_path)
    v1 = memory._serialize([0.0, 0.0])
    v2 = memory._serialize([3.0, 4.0])
    row = conn.execute("SELECT vec_distance_l2(?, ?) AS d", (v1, v2)).fetchone()
    assert row["d"] == pytest.approx(5.0, abs=1e-5)
    conn.close()


def test_jsx_compiler_uses_bundled_cache_without_node(monkeypatch, tmp_path):
    mod_dir = tmp_path / "modules" / "wb_demo"
    mod_dir.mkdir(parents=True)
    (mod_dir / "manifest.json").write_text('{"id": "demo", "name": "Demo"}', encoding="utf-8")
    src = "export default function Widget() { return <div>Hi</div>; }\n"
    (mod_dir / "widget.jsx").write_text(src, encoding="utf-8")

    cache_dir = tmp_path / "jsx_cache"
    cache_dir.mkdir()
    src_hash = hashlib.sha1(src.encode("utf-8")).hexdigest()
    (cache_dir / f"{src_hash}.cjs").write_text("exports.default = function(){};", encoding="utf-8")

    # Ensure Node is never called when bundled cache hits.
    def _boom(*args, **kwargs):
        raise AssertionError("Node compiler should not be invoked on bundled cache hit")

    monkeypatch.setattr(jsx_compiler, "_batch_compile_jsx", _boom)
    monkeypatch.setenv("WB_JSX_CACHE_DIR", str(cache_dir))
    jsx_compiler._COMPILED_CACHE.clear()

    etag, payload = jsx_compiler.build_widget_bundle(
        str(tmp_path / "modules"), str(tmp_path), "demo", "widget.jsx"
    )
    assert etag
    assert payload["files"]["widget"]["code"] == "exports.default = function(){};"


def test_backup_archive_roundtrip_and_secrets_flag(tmp_path):
    src_data = tmp_path / "src_data"
    src_global = tmp_path / "src_global"
    (src_data / "saves").mkdir(parents=True)
    (src_data / "saves" / "hero.wbx").write_bytes(b"PK-fake-save")
    (src_data / "worlds").mkdir()
    (src_data / "worlds" / "eldoria.json").write_text('{"name":"Eldoria"}', encoding="utf-8")
    (src_data / "logs").mkdir()
    (src_data / "logs" / "llm_calls.jsonl").write_text("{}", encoding="utf-8")

    (src_global / "providers" / "gemini").mkdir(parents=True)
    (src_global / "providers" / "gemini" / "config.json").write_text('{"api_key":"secret-123"}', encoding="utf-8")
    (src_global / "modules_state.json").write_text('{"disabled":[]}', encoding="utf-8")
    env_file = tmp_path / "backend.env"
    env_file.write_text("GEMINI_API_KEY=from-env\n", encoding="utf-8")

    summary = summarize_user_data(str(src_data), str(src_global), str(env_file))
    assert summary["saves"] == 1
    assert summary["worlds"] == 1
    assert summary["has_provider_configs"] is True
    assert summary["has_env"] is True

    # Full backup including secrets (excluding logs by default).
    zip_full = str(tmp_path / "full.zip")
    manifest = create_backup_archive(
        zip_full, str(src_data), str(src_global), str(env_file), include_secrets=True
    )
    assert manifest["includes_secrets"] is True

    dst_data = tmp_path / "dst_data"
    dst_global = tmp_path / "dst_global"
    result = restore_backup_archive(zip_full, str(dst_data), str(dst_global))
    assert result["files_restored"] >= 4
    assert (dst_data / "saves" / "hero.wbx").read_bytes() == b"PK-fake-save"
    assert (dst_data / "worlds" / "eldoria.json").is_file()
    assert not (dst_data / "logs" / "llm_calls.jsonl").exists()
    assert (dst_global / "providers" / "gemini" / "config.json").is_file()
    assert (dst_global / ".env").read_text(encoding="utf-8") == "GEMINI_API_KEY=from-env\n"

    # Backup without secrets should omit providers and .env.
    zip_nosecrets = str(tmp_path / "nosecrets.zip")
    create_backup_archive(
        zip_nosecrets, str(src_data), str(src_global), str(env_file), include_secrets=False
    )
    dst_ns_data = tmp_path / "dst_ns_data"
    dst_ns_global = tmp_path / "dst_ns_global"
    restore_backup_archive(zip_nosecrets, str(dst_ns_data), str(dst_ns_global))
    assert (dst_ns_data / "saves" / "hero.wbx").is_file()
    assert not (dst_ns_global / "providers").exists()
    assert not (dst_ns_global / ".env").exists()


def test_restore_backup_blocks_path_traversal(tmp_path):
    bad_zip = tmp_path / "evil.zip"
    with zipfile.ZipFile(bad_zip, "w") as zf:
        zf.writestr("backup_manifest.json", '{"format_version": 1}')
        zf.writestr("data/../../escape.txt", "nope")

    with pytest.raises(BackupError, match="Unsafe path"):
        restore_backup_archive(str(bad_zip), str(tmp_path / "d"), str(tmp_path / "g"))


def test_migration_token_store_single_use_and_expiry():
    store = MigrationTokenStore(ttl_seconds=60)
    assert store.status()["active"] is False

    tok = store.generate()
    code = tok["code"]
    assert len(code) == 6 and code.isdigit()
    assert store.status()["active"] is True

    # Wrong code fails and keeps token valid.
    assert store.verify_and_consume("000000" if code != "000000" else "111111") is False
    # Formatted code with spaces succeeds once and is consumed.
    assert store.verify_and_consume(f"{code[:3]} {code[3:]}") is True
    assert store.verify_and_consume(code) is False
    assert store.status()["active"] is False


def _min_manifest(mod_id: str, name: str, version: str = "1.0.0") -> str:
    import json
    return json.dumps({
        "id": mod_id,
        "name": name,
        "version": version,
        "dependencies": [],
        "consumes": {"state": ["turn"], "module_data": [], "module_configs": [], "world_data": False},
        "produces": {"module_data": False, "context_string": False, "messages": False},
    })


def test_registry_discovers_and_persists_user_modules(tmp_path):
    from backend.engine.registry import ModuleRegistry

    builtin_dir = tmp_path / "modules"
    user_dir = tmp_path / "user_data" / "user_modules"
    (builtin_dir / "wb_stock").mkdir(parents=True)
    (builtin_dir / "wb_stock" / "manifest.json").write_text(
        _min_manifest("wb_stock", "Stock"), encoding="utf-8"
    )
    (builtin_dir / "wb_stock" / "backend.py").write_text("X = 1\n", encoding="utf-8")

    (user_dir / "my_custom").mkdir(parents=True)
    (user_dir / "my_custom" / "manifest.json").write_text(
        _min_manifest("my_custom", "Custom", "0.1.0"), encoding="utf-8"
    )
    (user_dir / "my_custom" / "backend.py").write_text("Y = 2\n", encoding="utf-8")
    (user_dir / "my_custom" / "widget.jsx").write_text("export default () => null;\n", encoding="utf-8")

    reg = ModuleRegistry(
        str(builtin_dir),
        state_path=str(tmp_path / "user_data" / "modules_state.json"),
        user_modules_dir=str(user_dir),
    )
    reg.load_all_modules()

    assert "wb_stock" in reg.loaded_modules
    assert "my_custom" in reg.loaded_modules
    assert reg.is_installed("my_custom") is True
    assert reg.is_installed("wb_stock") is False

    # JSX finder locates custom module in user_modules_dir.
    found = jsx_compiler.find_module_dir(str(builtin_dir), "my_custom", extra_modules_dirs=[str(user_dir)])
    assert found == str(user_dir / "my_custom")

    # New zip installs land in user_modules_dir, leaving built-in modules/ untouched.
    import io
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("wb_extra/manifest.json", _min_manifest("wb_extra", "Extra"))
        zf.writestr("wb_extra/backend.py", "Z = 3\n")
    reg.install_module_from_zip(buf.getvalue())
    assert (user_dir / "wb_extra" / "backend.py").is_file()
    assert not (builtin_dir / "wb_extra").exists()


def test_backup_archive_transfers_custom_modules(tmp_path):
    from backend.engine.registry import ModuleRegistry

    src_data = tmp_path / "termux_data"
    src_data.mkdir()
    src_modules = tmp_path / "termux_modules"

    # Stock built-in module (should NOT be copied into backup).
    (src_modules / "wb_core_rpg").mkdir(parents=True)
    (src_modules / "wb_core_rpg" / "manifest.json").write_text(
        _min_manifest("core_rpg", "Core RPG"), encoding="utf-8"
    )
    (src_modules / "wb_core_rpg" / "backend.py").write_text("STOCK = True\n", encoding="utf-8")

    # Custom user module installed in Termux's modules/ dir (MUST be transferred).
    (src_modules / "my_magic_mod").mkdir(parents=True)
    (src_modules / "my_magic_mod" / "manifest.json").write_text(
        _min_manifest("my_magic_mod", "Magic Mod", "1.2.0"), encoding="utf-8"
    )
    (src_modules / "my_magic_mod" / "backend.py").write_text("MAGIC = 42\n", encoding="utf-8")
    (src_modules / "my_magic_mod" / "widget.jsx").write_text("export default () => null;\n", encoding="utf-8")
    (src_data / "modules_state.json").write_text(
        '{"disabled": [], "installed": ["my_magic_mod"], "sources": {}}', encoding="utf-8"
    )

    summary = summarize_user_data(str(src_data), str(src_data), modules_dir=str(src_modules))
    assert summary["custom_modules"] == 1

    zip_path = str(tmp_path / "migration.zip")
    manifest = create_backup_archive(
        zip_path, str(src_data), str(src_data), modules_dir=str(src_modules)
    )
    assert manifest["custom_modules"] == ["my_magic_mod"]

    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert "global/user_modules/my_magic_mod/manifest.json" in names
        assert "global/user_modules/my_magic_mod/backend.py" in names
        assert not any("wb_core_rpg" in n for n in names)

    # Restore onto Android user_data and verify ModuleRegistry loads it from user_modules/.
    android_user_data = tmp_path / "android_user_data"
    android_builtin = tmp_path / "android_ota_release" / "modules"
    android_builtin.mkdir(parents=True)

    restore_backup_archive(zip_path, str(android_user_data), str(android_user_data))
    reg = ModuleRegistry(
        str(android_builtin),
        state_path=str(android_user_data / "modules_state.json"),
        user_modules_dir=str(android_user_data / "user_modules"),
    )
    reg.load_all_modules()
    assert "my_magic_mod" in reg.loaded_modules
    assert reg.is_installed("my_magic_mod") is True


def test_fetch_github_changelog_compare_and_offline_fallback(monkeypatch):
    import asyncio
    import httpx
    from backend.engine.backup_manager import fetch_github_changelog

    class _FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class _FakeClient:
        def __init__(self, response=None, exc=None):
            self._response = response
            self._exc = exc
            self.last_url = None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, headers=None):
            self.last_url = url
            if self._exc:
                raise self._exc
            return self._response

    fake_compare = _FakeClient(
        response=_FakeResp(
            200,
            {
                "total_commits": 2,
                "commits": [
                    {
                        "sha": "1111111aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                        "commit": {
                            "message": "First change\n\nDetails line",
                            "author": {"name": "Filip", "date": "2026-12-30T10:00:00Z"},
                        },
                    },
                    {
                        "sha": "2222222bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
                        "commit": {
                            "message": "Second change",
                            "author": {"name": "Filip", "date": "2026-12-30T11:00:00Z"},
                        },
                    },
                ],
            },
        )
    )
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: fake_compare)
    res = asyncio.run(fetch_github_changelog(from_commit="aaaaaaa", to_commit="2222222"))
    assert res["offline"] is False
    assert res["total_commits"] == 2
    assert "/compare/aaaaaaa...2222222" in fake_compare.last_url
    # Newest commit first.
    assert [c["title"] for c in res["commits"]] == ["Second change", "First change"]
    assert res["commits"][1]["body"] == "Details line"

    # Offline / network error returns clean fallback without raising.
    fake_err = _FakeClient(exc=httpx.ConnectError("offline"))
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: fake_err)
    offline_res = asyncio.run(fetch_github_changelog(from_commit="aaaaaaa", to_commit="2222222"))
    assert offline_res["offline"] is True
    assert offline_res["commits"] == []
    assert "compare/aaaaaaa...2222222" in offline_res["compare_url"]


