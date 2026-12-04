"""Production startup guards.

R1: retired (there is no session secret since the session cookie was removed).
R2: auth_mode must not be "stub" in production (total auth bypass).
R3: with auth_mode "keycloak", the issuer and JWKS URL must be set.

Call validate_production_config() from the application lifespan. It raises
RuntimeError with all violations listed so the operator sees everything at once
rather than fixing one error at a time.
"""

from __future__ import annotations

from app.config import settings


def validate_production_config() -> None:
    if settings.env != "production":
        return
    errors: list[str] = []
    if settings.auth_mode == "stub":
        errors.append(
            "R2: AUTH_MODE=stub is a total auth bypass — "
            "set AUTH_MODE=keycloak with valid KEYCLOAK_* vars before deploying"
        )
    if settings.auth_mode == "keycloak" and not (settings.keycloak_issuer and settings.keycloak_jwks_url):
        errors.append("R3: AUTH_MODE=keycloak needs KEYCLOAK_ISSUER and KEYCLOAK_JWKS_URL")
    if errors:
        raise RuntimeError("Production startup blocked by misconfiguration:\n" + "\n".join(f"  • {e}" for e in errors))
