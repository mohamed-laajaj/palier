"""Closed chat value vocabulary: private typed arguments and plain-text annotations."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from ipaddress import IPv4Address, IPv6Address
from typing import Any
from urllib.parse import urlsplit

from .recovery import PackedLimitError, _pack, _unpack

MAX_SOURCES = 8


def _freeze(values: Any, limit: int = 8192) -> str:
    """Private, typed arguments. A retry decodes a fresh copy, never a live signal."""
    try:
        encoded = _pack(values, budget=[limit], finite_decimals=True)
        packed = json.dumps(encoded, allow_nan=False, ensure_ascii=False, separators=(",", ":"))
        size = len(packed.encode())
    except PackedLimitError:
        raise
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError("Unsupported chat value. Use finite scalars, dates, selections or bounded containers.") from exc
    if size > limit:
        raise PackedLimitError("Chat argument budget exceeded.")
    return packed


def _thaw(packed: str) -> Any:
    return _unpack(json.loads(packed))


def check_text(value: str, limit: int, *, optional: bool = False) -> None:
    if (type(value) is not str or len(value) > limit or len(value.encode()) > limit
            or (not optional and not value.strip()) or re.search(r"[\x00-\x1f\x7f-\x9f]", value)):
        raise ValueError(f"Expected plain chat text up to {limit} UTF-8 bytes.")


def _check_url(value: str) -> None:
    """Same absolute, credential-free HTTP(S) subset as ChatBus. No fetching."""
    if (type(value) is not str or len(value) > 2048
            or not re.fullmatch(r"https?://[a-z0-9._~:/?#\[\]@!$&'()*+,;=%-]+", value, re.IGNORECASE | re.ASCII)
            or re.search(r"%(?![0-9a-fA-F]{2})", value)):
        raise ValueError("Expected an absolute HTTP(S) source URL.")
    parts = urlsplit(value)
    host = parts.hostname
    if not host or "@" in parts.netloc or parts.netloc.endswith(":") or parts.port == 0:
        raise ValueError("Invalid source authority.")
    if parts.netloc.startswith("["):
        if "%" in host or not re.fullmatch(r"\[[0-9a-fA-F:.]+\](?::[0-9]+)?", parts.netloc):
            raise ValueError("Invalid source address.")
        IPv6Address(host)
    elif re.fullmatch(r"[0-9.]+", host):
        IPv4Address(host)
    elif len(host) > 253 or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in host.split(".")
    ):
        raise ValueError("Invalid source host.")


@dataclass(frozen=True)
class Source:
    label: str
    detail: str
    url: str | None

    def __post_init__(self) -> None:
        check_text(self.label, 256)
        check_text(self.detail, 1024, optional=True)
        if self.url is not None:
            _check_url(self.url)
