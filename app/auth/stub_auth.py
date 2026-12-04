"""StubAuthenticator — development-only auth bypass via X-Debug-Sub header.

X-Debug-Roles (comma-separated) stands in for Keycloak realm roles.

Never enabled in production (startup guard R2 blocks stub auth_mode in production).
"""

from __future__ import annotations

from fastapi import Request

from app.auth.base import AuthenticatedUser


class StubAuthenticator:
    def authenticate(self, request: Request) -> AuthenticatedUser | None:
        sub = request.headers.get("X-Debug-Sub")
        if not sub:
            return None
        roles = request.headers.get("X-Debug-Roles") or ""
        return AuthenticatedUser(sub=sub, roles=frozenset(r.strip() for r in roles.split(",") if r.strip()))
