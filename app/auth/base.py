"""Auth abstractions: AuthenticatedUser dataclass and Authenticator Protocol."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from fastapi import Request


@dataclass
class AuthenticatedUser:
    sub: str
    roles: frozenset[str] = field(default_factory=frozenset)  # Keycloak realm roles


class Authenticator(Protocol):
    def authenticate(self, request: Request) -> AuthenticatedUser | None: ...
