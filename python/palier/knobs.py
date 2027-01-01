"""Worker, CLI and server settings read and validated from the process environment."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Mapping

# Match Rust str::trim (Unicode White_Space). Python also strips U+001C–001F.
_SPACE = " \t\n\r\v\f\x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
_TRUE_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSE_VALUES = frozenset({"0", "false", "no", "off"})
_INT_RE = re.compile(r"^[+]?[0-9]+$")

DEFAULT_CANCEL_GRACE_MS = 2_000
MAX_CANCEL_GRACE_MS = 60_000
DEFAULT_RESULT_MAX_BYTES = 2 << 30  # 2 GiB

SENSITIVE_ENV_VARS: frozenset[str] = frozenset({
    "PALIER_JWT_SECRET",
    "PALIER_PROXY_SECRET",
    "PALIER_METRICS_TOKEN",
})

KNOWN_ENV_VARS: frozenset[str] = frozenset({
    "PALIER_AUTH_MODE",
    "PALIER_BASE_PATH",
    "PALIER_CANCEL_GRACE_MS",
    "PALIER_CANCEL_ON_DISCONNECT",
    "PALIER_DETACH_LIVE_S",
    "PALIER_DUCKDB_IDLE_S",
    "PALIER_DUCKDB_MAX_PATHS",
    "PALIER_IPC_BUDGET_BYTES",
    "PALIER_EXPORT_IDLE_MS",
    "PALIER_FRAME_ANCESTORS",
    "PALIER_INSPECT",
    "PALIER_ISOLATED_CHILD",
    "PALIER_ISOLATE_SESSIONS",
    "PALIER_JWKS_FILE",
    "PALIER_JWT_AUDIENCE",
    "PALIER_JWT_ISSUER",
    "PALIER_JWT_LEEWAY_S",
    "PALIER_JWT_REQUIRE_EXP",
    "PALIER_JWT_SECRET",
    "PALIER_MAX_CONNECTIONS",
    "PALIER_MAX_PG_SNAPSHOTS",
    "PALIER_MAX_REMOTE_EXPORTS",
    "PALIER_MAX_REMOTE_PAGES",
    "PALIER_MAX_SESSIONS",
    "PALIER_MAX_SESSIONS_PER_IP",
    "PALIER_MAX_TABLE_BYTES",
    "PALIER_METRICS_TOKEN",
    "PALIER_PREBUILT_SERVER",
    "PALIER_PROXY_SECRET",
    "PALIER_RATE_LIMIT_RPS",
    "PALIER_RESULT_DIR",
    "PALIER_RESULT_MAX_BYTES",
    "PALIER_RUN_TIMEOUT_S",
    "PALIER_RUNNER_THREADS",
    "PALIER_SERVER",
    "PALIER_SESSION_TTL_S",
    "PALIER_SHUTDOWN_GRACE_S",
    "PALIER_STUDIO_ORIGIN",
    "PALIER_STUDIO_ORIGINAL",
    "PALIER_TABLE_SLICES",
    "PALIER_TELEMETRY_LOG",
    "PALIER_TRUSTED_PROXIES",
    "PALIER_WATCH",
    "PALIER_WORKER_CHECKPOINT",
    "PALIER_WORKER_HELLO",
    "PALIER_WORKERS",
    "PALIER_WS_PING_S",
})


def _env_map(environ: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if environ is None else environ


def _display_value(name: str, raw: str) -> str:
    return "'<redacted>'" if name in SENSITIVE_ENV_VARS else repr(raw)


def env_optional_bool(name: str, *, environ: Mapping[str, str] | None = None) -> bool | None:
    """Parse an optional boolean environment variable strictly.

    Returns ``None`` when unset or whitespace-only. Raises ``ValueError`` on
    unrecognized tokens instead of silently falling back.
    """
    raw = _env_map(environ).get(name)
    if raw is None:
        return None
    normalized = raw.strip(_SPACE).lower()
    if not normalized:
        return None
    if normalized in _TRUE_VALUES:
        return True
    if normalized in _FALSE_VALUES:
        return False
    raise ValueError(
        f"invalid {name}={_display_value(name, raw)}; "
        "expected boolean (0/1, false/true, no/yes, off/on)"
    )


def env_bool(
    name: str,
    *,
    default: bool = False,
    environ: Mapping[str, str] | None = None,
) -> bool:
    """Parse a boolean environment variable strictly, using ``default`` when unset or empty."""
    parsed = env_optional_bool(name, environ=environ)
    return default if parsed is None else parsed


def env_int(
    name: str,
    *,
    default: int | None = None,
    minimum: int | None = None,
    maximum: int | None = None,
    environ: Mapping[str, str] | None = None,
) -> int:
    """Parse an integer environment variable strictly with optional bounds."""
    resolved_default = (DEFAULT_CANCEL_GRACE_MS if name == "PALIER_CANCEL_GRACE_MS" else 0) if default is None else default
    raw = _env_map(environ).get(name)
    if raw is None:
        return resolved_default
    trimmed = raw.strip(_SPACE)
    if not trimmed:
        return resolved_default
    if not _INT_RE.match(trimmed):
        raise ValueError(_int_error(name, raw, minimum, maximum))
    # Strip insignificant zeros before applying Python's decimal digit limit.
    digits = trimmed.removeprefix("+").lstrip("0") or "0"
    if len(digits) > 20:
        raise ValueError(_int_error(name, raw, minimum, 2**64 - 1))
    parsed = int(digits)
    if parsed > 2**64 - 1:
        raise ValueError(_int_error(name, raw, minimum, 2**64 - 1))
    if (minimum is not None and parsed < minimum) or (maximum is not None and parsed > maximum):
        raise ValueError(_int_error(name, raw, minimum, maximum))
    return parsed


def _int_error(name: str, raw: str, minimum: int | None, maximum: int | None) -> str:
    shown = _display_value(name, raw)
    if minimum is not None and maximum is not None:
        return f"invalid {name}={shown}; expected integer in {minimum}..={maximum}"
    if minimum is not None:
        return f"invalid {name}={shown}; expected integer >= {minimum}"
    if maximum is not None:
        return f"invalid {name}={shown}; expected integer <= {maximum}"
    return f"invalid {name}={shown}; expected integer"


def env_float(
    name: str,
    *,
    default: float = 0.0,
    minimum: float | None = None,
    environ: Mapping[str, str] | None = None,
) -> float:
    """Parse a finite floating-point environment variable strictly."""
    raw = _env_map(environ).get(name)
    if raw is None:
        return default
    trimmed = raw.strip(_SPACE)
    if not trimmed:
        return default
    try:
        parsed = float(trimmed) if trimmed.isascii() and "_" not in trimmed else math.nan
    except ValueError:
        parsed = math.nan
    if not math.isfinite(parsed) or (minimum is not None and parsed < minimum):
        bound = f" >= {minimum:g}" if minimum is not None else ""
        raise ValueError(f"invalid {name}={_display_value(name, raw)}; expected finite number{bound}")
    return parsed


def env_str(name: str, *, environ: Mapping[str, str] | None = None) -> str:
    return _env_map(environ).get(name, "")


def resolve_isolation(environ: Mapping[str, str] | None = None) -> bool:
    """Resolve operator policy independently of any inherited child marker."""
    env = _env_map(environ)
    timeout = env_int("PALIER_RUN_TIMEOUT_S", default=0, minimum=0, environ=env)
    explicit = env_optional_bool("PALIER_ISOLATE_SESSIONS", environ=env)
    if timeout > 0 and explicit is False:
        raise ValueError(
            "conflicting configuration: PALIER_RUN_TIMEOUT_S (> 0) requires session isolation, "
            "but PALIER_ISOLATE_SESSIONS is disabled; unset PALIER_ISOLATE_SESSIONS, "
            "pass --isolate-sessions, or set --run-timeout 0"
        )
    if explicit is not None:
        return explicit
    return timeout > 0


def unknown_palier_env_vars(environ: Mapping[str, str] | None = None) -> list[str]:
    """Return sorted names of unrecognized ``PALIER_*`` variables without reading their values."""
    env = _env_map(environ)
    return sorted(key for key in env if key.startswith("PALIER_") and key not in KNOWN_ENV_VARS)


def validate_worker_env(environ: Mapping[str, str] | None = None) -> bool:
    """Validate all worker-side settings and return effective session isolation."""
    env = _env_map(environ)
    isolated = resolve_isolation(env)
    env_bool("PALIER_WATCH", default=True, environ=env)
    env_bool("PALIER_INSPECT", default=False, environ=env)
    env_bool("PALIER_WORKER_CHECKPOINT", default=False, environ=env)
    env_bool("PALIER_WORKER_HELLO", default=False, environ=env)
    env_bool("PALIER_TABLE_SLICES", default=False, environ=env)
    env_int(
        "PALIER_CANCEL_GRACE_MS",
        default=DEFAULT_CANCEL_GRACE_MS,
        minimum=0,
        maximum=MAX_CANCEL_GRACE_MS,
        environ=env,
    )
    env_int(
        "PALIER_RESULT_MAX_BYTES",
        default=DEFAULT_RESULT_MAX_BYTES,
        minimum=1,
        environ=env,
    )
    env_int("PALIER_MAX_PG_SNAPSHOTS", default=16, minimum=1, maximum=1024, environ=env)
    env_int("PALIER_RUNNER_THREADS", default=0, minimum=0, maximum=64, environ=env)
    env_int("PALIER_DUCKDB_MAX_PATHS", default=16, minimum=1, maximum=1024, environ=env)
    env_int("PALIER_IPC_BUDGET_BYTES", default=64 << 20, minimum=1, maximum=1 << 30, environ=env)
    env_float("PALIER_DUCKDB_IDLE_S", default=15.0, minimum=0.0, environ=env)
    return isolated


def validate_runtime_env(environ: Mapping[str, str] | None = None) -> tuple[bool, list[str]]:
    """Validate all server and worker runtime settings before launching the server.

    Returns ``(isolated, unknown_names)``. Unrecognized ``PALIER_*`` variables are
    reported by name only so private app variables remain allowed and secret
    values are never logged.
    """
    env = _env_map(environ)
    isolated = validate_worker_env(env)
    env_int("PALIER_MAX_SESSIONS", default=500, minimum=1, maximum=100_000, environ=env)
    env_int("PALIER_MAX_SESSIONS_PER_IP", default=0, minimum=0, maximum=100_000, environ=env)
    env_int("PALIER_MAX_CONNECTIONS", default=2048, minimum=1, maximum=100_000, environ=env)
    env_int("PALIER_MAX_TABLE_BYTES", default=0, minimum=0, environ=env)
    env_int("PALIER_MAX_REMOTE_EXPORTS", default=4, minimum=1, maximum=256, environ=env)
    env_int("PALIER_MAX_REMOTE_PAGES", default=8, minimum=1, maximum=256, environ=env)
    env_int("PALIER_SESSION_TTL_S", default=600, minimum=1, environ=env)
    env_int("PALIER_DETACH_LIVE_S", default=30, minimum=0, environ=env)
    env_int("PALIER_WS_PING_S", default=20, minimum=1, environ=env)
    env_int("PALIER_SHUTDOWN_GRACE_S", default=5, minimum=1, environ=env)
    env_int("PALIER_EXPORT_IDLE_MS", default=30_000, minimum=1, environ=env)
    env_int("PALIER_WORKERS", default=1, minimum=1, maximum=32, environ=env)
    env_float("PALIER_RATE_LIMIT_RPS", default=0.0, minimum=0.0, environ=env)
    env_bool("PALIER_CANCEL_ON_DISCONNECT", default=True, environ=env)
    env_bool("PALIER_JWT_REQUIRE_EXP", default=False, environ=env)
    env_int("PALIER_JWT_LEEWAY_S", default=0, minimum=0, maximum=300, environ=env)
    raw_auth = env.get("PALIER_AUTH_MODE", "").strip().lower()
    if raw_auth not in ("", "none", "headers", "jwt"):
        raise ValueError(
            f"invalid PALIER_AUTH_MODE={raw_auth!r}; expected 'none', 'headers', or 'jwt'"
        )
    return isolated, unknown_palier_env_vars(env)
