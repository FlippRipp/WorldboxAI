"""Pure-Python drop-in shim for `fastuuid` used by LiteLLM on Android."""

from uuid import *  # noqa: F401, F403
import os as _os
import time as _time
import uuid as _stdlib_uuid


def uuid4_bulk(n: int):
    return [_stdlib_uuid.uuid4() for _ in range(n)]


def uuid4_as_strings_bulk(n: int):
    return [str(_stdlib_uuid.uuid4()) for _ in range(n)]


def uuid7():
    ms = int(_time.time() * 1000) & 0xFFFFFFFFFFFF
    rand_a = int.from_bytes(_os.urandom(2), "big") & 0x0FFF
    rand_b = int.from_bytes(_os.urandom(8), "big") & 0x3FFFFFFFFFFFFFFF
    val = (ms << 80) | (0x7 << 76) | (rand_a << 64) | (0x2 << 62) | rand_b
    return _stdlib_uuid.UUID(int=val)
