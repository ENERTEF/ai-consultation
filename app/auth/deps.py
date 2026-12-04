"""FastAPI dependencies for authentication."""

from __future__ import annotations

from typing import Annotated

from fastapi import Depends, HTTPException, Request

from app.auth.base import AuthenticatedUser, Authenticator
from app.auth.factory import get_authenticator
from app.config import settings


def _get_auth() -> Authenticator:
    return get_authenticator()


def get_current_user(
    request: Request,
    auth: Annotated[Authenticator, Depends(_get_auth)],
) -> AuthenticatedUser | None:
    return auth.authenticate(request)


def require_auth(
    user: Annotated[AuthenticatedUser | None, Depends(get_current_user)],
) -> AuthenticatedUser:
    if user is None:
        raise HTTPException(status_code=401, detail="Authentication required")
    return user


def require_moderator(
    user: Annotated[AuthenticatedUser, Depends(require_auth)],
) -> AuthenticatedUser:
    """Require the caller to be an authenticated moderator.

    Moderators hold the Keycloak realm role named by MODERATOR_ROLE. An empty
    MODERATOR_ROLE means nobody can moderate — fail closed.
    """
    if not settings.moderator_role or settings.moderator_role not in user.roles:
        raise HTTPException(status_code=403, detail="Moderator access required")
    return user
