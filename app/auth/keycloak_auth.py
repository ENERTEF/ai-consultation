"""KeycloakAuthenticator — validates RS256 JWTs issued by Keycloak.

Uses PyJWT + PyJWKClient (JWKS fetched from keycloak_jwks_url). Verifies:
- RS256 signature via JWKS
- expiry (exp claim)
- issuer (iss claim)
- audience (aud claim)

Returns None on any validation failure (fail-closed).
Never logs the token value itself (invariant 7).
"""

from __future__ import annotations

import logging

import jwt
from fastapi import Request

from app.auth.base import AuthenticatedUser
from app.config import settings

logger = logging.getLogger(__name__)


class KeycloakAuthenticator:
    def __init__(self) -> None:
        self._jwks_client = jwt.PyJWKClient(settings.keycloak_jwks_url)

    def authenticate(self, request: Request) -> AuthenticatedUser | None:
        auth_header = request.headers.get("Authorization", "")
        if not auth_header.startswith("Bearer "):
            return None
        token = auth_header[len("Bearer ") :]
        try:
            signing_key = self._jwks_client.get_signing_key_from_jwt(token)
            data = jwt.decode(
                token,
                signing_key.key,
                algorithms=["RS256"],
                audience=settings.keycloak_audience,
                issuer=settings.keycloak_issuer,
                options={"require": ["exp", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:  # invalid token, or JWKS unreachable (PyJWKClientError): fail closed
            logger.warning(
                "JWT validation failed: %s",
                type(exc).__name__,
                extra={"event": "auth_failed", "error": type(exc).__name__},
            )
            return None
        sub = data.get("sub")
        if not sub:
            return None
        realm_access = data.get("realm_access")
        roles = realm_access.get("roles") if isinstance(realm_access, dict) else None
        if not isinstance(roles, list):
            roles = []
        return AuthenticatedUser(sub=sub, roles=frozenset(r for r in roles if isinstance(r, str)))
