"""Immutable identity supplied to each session by the server."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class UserContext:
    """Immutable identity & roles extracted by `palier-server` (headers or HS256/RS256 JWT)."""

    authenticated: bool = False
    id: str = ""
    email: str = ""
    name: str = ""
    roles: tuple[str, ...] = ()

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> UserContext:
        if not data:
            return cls()
        raw_roles = data.get("roles") or ()
        if isinstance(raw_roles, str):
            roles = tuple(r.strip() for r in raw_roles.replace(";", ",").split(",") if r.strip())
        elif isinstance(raw_roles, Iterable):
            roles = tuple(str(r).strip() for r in raw_roles if str(r).strip())
        else:
            roles = ()
        return cls(
            authenticated=bool(data.get("authenticated", False)),
            id=str(data.get("id", "")),
            email=str(data.get("email", "")),
            name=str(data.get("name", "")),
            roles=roles,
        )


ANONYMOUS_USER = UserContext()
