"""Worker and IPC settings read from the process environment."""

from __future__ import annotations

import os


def env_bool(name: str) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    return raw in {"1", "true", "yes", "on"}


def env_int(name: str) -> int:
    default = 2000 if name == "PALIER_CANCEL_GRACE_MS" else 0
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def env_str(name: str) -> str:
    return os.environ.get(name, "")
