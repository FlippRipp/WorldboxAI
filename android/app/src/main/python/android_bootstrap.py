"""Chaquopy entry point for the embedded WorldBox FastAPI server on Android.

Called from `EngineService.kt` on a background thread. Sets up native shared
library preloading, prepends the active OTA release directory onto `sys.path`,
configures writable user-data environment variables outside the OTA code folder,
and runs `uvicorn.Server` with clean shutdown support.
"""

from __future__ import annotations

import asyncio
import ctypes
import logging
import os
import sys
import traceback
from typing import Optional

_SERVER = None
_LAST_ERROR: str = ""

# Dependency-ordered shared libraries bundled by mobile-forge / pypi.flet.dev wheels.
_PRELOAD_LIBS = (
    "libc++_shared.so",
    "libsharpyuv.so",
    "libwebp.so",
    "libwebpdemux.so",
    "libwebpmux.so",
    "libjpeg.so",
    "libturbojpeg.so",
    "libtiff.so",
    "libfreetype.so",
    "libyaml.so",
)


def _preload_native_libs(native_lib_dir: str) -> None:
    """Best-effort RTLD_GLOBAL preload of native deps before importing numpy/PIL/yaml."""
    search_dirs: list[str] = []
    if native_lib_dir and os.path.isdir(native_lib_dir):
        search_dirs.append(native_lib_dir)
    for entry in list(sys.path):
        if isinstance(entry, str) and entry:
            opt_lib = os.path.join(entry, "opt", "lib")
            if os.path.isdir(opt_lib) and opt_lib not in search_dirs:
                search_dirs.append(opt_lib)

    for lib_name in _PRELOAD_LIBS:
        for directory in search_dirs:
            candidate = os.path.join(directory, lib_name)
            if os.path.isfile(candidate):
                try:
                    ctypes.CDLL(candidate, mode=ctypes.RTLD_GLOBAL)
                except OSError as exc:
                    print(f"[WorldBoxAndroid] preload warning for {candidate}: {exc}")
                break


def get_last_error() -> str:
    return _LAST_ERROR


def start_server(
    release_dir: str,
    user_data_dir: str,
    native_lib_dir: str,
    ota_commit: str = "",
    port: int = 8321,
) -> None:
    """Blocking call that boots and serves WorldBox's FastAPI app on 0.0.0.0:<port>."""
    global _SERVER, _LAST_ERROR
    _LAST_ERROR = ""

    try:
        release_dir = os.path.abspath(release_dir)
        user_data_dir = os.path.abspath(user_data_dir)
        os.makedirs(user_data_dir, exist_ok=True)

        # Avoid writing temp/pid files to read-only '/' on Android.
        os.chdir(user_data_dir)

        _preload_native_libs(native_lib_dir)

        # Ensure the active OTA release directory takes precedence over any cached modules.
        if release_dir in sys.path:
            sys.path.remove(release_dir)
        sys.path.insert(0, release_dir)

        os.environ["WB_ANDROID"] = "1"
        os.environ["WB_DATA_DIR"] = user_data_dir
        os.environ["WB_GLOBAL_DATA_DIR"] = user_data_dir
        os.environ["WB_MODULES_DIR"] = os.path.join(release_dir, "modules")
        os.environ["WB_FRONTEND_DIST"] = os.path.join(release_dir, "frontend", "dist")
        os.environ["WB_JSX_CACHE_DIR"] = os.path.join(release_dir, "jsx_cache")
        os.environ["WB_SERVE_FRONTEND"] = "1"
        os.environ["WB_OTA_COMMIT"] = ota_commit or ""
        os.environ["WB_PORT"] = str(port)
        os.environ["WB_HOST"] = "0.0.0.0"

        # Keep noisy third-party telemetry off on mobile.
        os.environ.setdefault("LITELLM_TELEMETRY", "False")
        os.environ.setdefault("DO_NOT_TRACK", "1")

        print(
            f"[WorldBoxAndroid] Starting FastAPI from {release_dir} "
            f"(data={user_data_dir}, commit={ota_commit[:8] if ota_commit else 'bundled'}, port={port})"
        )

        import uvicorn
        from backend.api.server import app

        config = uvicorn.Config(
            app=app,
            host="0.0.0.0",
            port=int(port),
            log_level="info",
            access_log=False,
            ws="websockets",
            loop="asyncio",
            http="h11",
        )
        server = uvicorn.Server(config)
        # Never install POSIX signal handlers from a non-main Android thread.
        server.install_signal_handlers = lambda: None
        _SERVER = server

        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(server.serve())
        finally:
            loop.close()
            _SERVER = None
    except Exception:
        _LAST_ERROR = traceback.format_exc()
        logging.exception("[WorldBoxAndroid] Fatal server error")
        print(_LAST_ERROR, file=sys.stderr, flush=True)
        raise


def stop_server() -> None:
    """Request graceful shutdown of the running uvicorn server."""
    global _SERVER
    srv = _SERVER
    if srv is not None:
        srv.should_exit = True
