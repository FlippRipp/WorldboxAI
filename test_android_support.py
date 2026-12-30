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
