# EnerTEF AI Consultation — Auth Model

## Overview

Authentication is provided by Keycloak (RS256 JWTs). The backend validates tokens
and extracts the subject (`sub`) claim. It never stores passwords or credentials.

Two auth modes exist, controlled by `AUTH_MODE`:

| Mode | When | How |
|------|------|-----|
| `stub` | Development / CI | Reads `X-Debug-Sub` (identity) and `X-Debug-Roles` (comma-separated realm roles) headers; no token validation |
| `keycloak` | Production | Validates Keycloak-issued RS256 Bearer JWT via JWKS |

`AUTH_MODE=stub` is blocked in production by startup guard R2.

## Architecture

```
app/auth/
  base.py          — AuthenticatedUser dataclass, Authenticator Protocol
  stub_auth.py     — StubAuthenticator (X-Debug-Sub header)
  keycloak_auth.py — KeycloakAuthenticator (PyJWT + PyJWKClient, RS256)
  factory.py       — get_authenticator() from settings.auth_mode
  deps.py          — get_current_user(), require_auth() FastAPI dependencies
```

`get_current_user()` returns `AuthenticatedUser | None` — callers decide whether
to require auth. `require_auth()` raises HTTP 401 if the user is not authenticated.

## FastAPI dependencies

```python
# Optional auth (chat endpoint — guests allowed)
user: AuthenticatedUser | None = Depends(get_current_user)

# Mandatory auth (profile endpoints)
user: AuthenticatedUser = Depends(require_auth)
```

## Keycloak JWT validation

`KeycloakAuthenticator` uses `PyJWKClient` to fetch and cache JWKS from
`KEYCLOAK_JWKS_URL`. One authenticator is created per process, so the key set
is cached for 5 minutes and refetched when a token names an unknown key ID
(key rotation). For each request it:

1. Extracts the `Bearer <token>` from the `Authorization` header.
2. Resolves the signing key from the JWT header's `kid` via JWKS.
3. Validates: RS256 signature, `exp`, `iss` (= `KEYCLOAK_ISSUER`),
   `aud` (= `KEYCLOAK_AUDIENCE`), presence of `sub`.
4. Returns `AuthenticatedUser(sub=..., roles=...)` on success, with `roles`
   from the `realm_access.roles` claim. Any failure, including an unreachable
   JWKS endpoint, returns `None`: the caller is treated as a guest, and
   endpoints that need auth answer 401.

Moderation endpoints additionally require the realm role named by
`MODERATOR_ROLE` (default `enertef-moderator`); see
[submissions.md](submissions.md#who-can-moderate).

The token value is never logged (invariant 7).

## User profiles

Authenticated users have a durable `user_profile` row (migration 0003) keyed by
Keycloak `sub`. Profiles are only accessible to the owning subject.

| Endpoint | Method | Auth | Description |
|----------|--------|------|-------------|
| `/api/profile` | GET | required | Return stored profile (404 if none) |
| `/api/profile` | PUT | required | Upsert profile |
| `/api/profile` | DELETE | required | Delete profile, 204 |

### Profile fields

| Field | Type | Notes |
|-------|------|-------|
| `sub` | TEXT PK | Keycloak subject identifier |
| `user_type` | TEXT | e.g. SME, TSO, DSO, DATA_PROVIDER |
| `node_hint` | TEXT FK | Preferred TEF node code |
| `capability_hints` | TEXT[] | Preferred capability codes |
| `domain_tags` | TEXT[] | Free-form domain interests |
| `skills` | TEXT[] | For builder/opportunity matching |
| `strategic_goals` | TEXT | Free text |
| `consent_version` | TEXT | Which consent text was accepted (required) |

### Profile seeding in chat

On every chat turn of a signed-in user, the backend starts `UserContext` from
the stored profile (`node_hint` → `node_code`, `capability_hints` →
`capability_codes`). The pipeline merges what the LLM extracts from the
message on top and uses the result as search boosts; in agent mode the
stored hints go to the agent as context. Only these two fields are used:
`domain_tags`, `skills` and `strategic_goals` are stored but not used in
recommendations yet. There is no server-side session, so the profile is how hints persist across
turns.

Profile seeding is best-effort — if the profile table is unavailable, the chat
continues with the extracted hints alone.

### Anonymous vs signed-in chat

With `ANONYMOUS_LLM=true` (the default in both compose files for this
draft, as the web chat has no login) anonymous users get the LLM path too.
With `false` they get the retrieved list only, no LLM call, and any valid
token (no role needed) unlocks the LLM path: extraction and explanations,
or the agent. See
[api.md](api.md#post-apichat).

## Production startup guards

`app/startup.py::validate_production_config()` runs at application start and
raises `RuntimeError` when `ENV=production` and any of:

- **R2** — `AUTH_MODE=stub` (total auth bypass).
- **R3** — `AUTH_MODE=keycloak` without `KEYCLOAK_ISSUER` or `KEYCLOAK_JWKS_URL`.

All violations are reported together so the operator can fix all issues at once.

## Environment variables

`AUTH_MODE`, `KEYCLOAK_ISSUER`, `KEYCLOAK_AUDIENCE`, `KEYCLOAK_JWKS_URL`,
`MODERATOR_ROLE` and `ENV`, with their defaults: see
[`.env.example`](../.env.example). `MODERATOR_ROLE` empty means nobody can
moderate (fail closed); in the production compose an empty value falls back
to the default.
