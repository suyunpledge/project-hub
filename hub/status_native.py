"""Optional, ABI-versioned status pagination for large worktrees."""
from __future__ import annotations

import ctypes
import os
from functools import lru_cache
from pathlib import Path

LIBRARY = Path(__file__).with_name("status-win-x64.dll")
_SIZE = ctypes.c_size_t
_SPAN = _SIZE * 2


def bind(path):
    fn = ctypes.CDLL(str(path)).ph_status_window_v1
    fn.argtypes = (ctypes.c_char_p, _SIZE, _SIZE, _SIZE, _SIZE, ctypes.POINTER(_SIZE))
    fn.restype = _SIZE
    return fn


@lru_cache(maxsize=1)
def scanner():
    if os.name != "nt" or os.environ.get("PROJECT_HUB_NATIVE") == "0":
        return None
    try:
        return bind(LIBRARY)
    except (OSError, AttributeError):
        return None


def window(raw, start, offset, limit):
    scan = scanner()
    if scan is None:
        return None
    span = _SPAN()
    size = len(raw)
    total = scan(raw, size, start, min(offset, size), min(limit, size), span)
    first, end = span
    if not start <= first <= end <= size or total > size:
        return None
    return first, end, total
