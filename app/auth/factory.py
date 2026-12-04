"""Authenticator factory — select implementation from settings.auth_mode."""

from __future__ import annotations

from functools import cache

from app.auth.base import Authenticator
from app.config import settings


@cache  # one instance per process: KeycloakAuthenticator's JWKS cache must outlive a request (SEC-03)
def get_authenticator() -> Authenticator:
    if settings.auth_mode == "keycloak":
        from app.auth.keycloak_auth import KeycloakAuthenticator

        return KeycloakAuthenticator()
    from app.auth.stub_auth import StubAuthenticator

    return StubAuthenticator()
