# Deploying to a single VM

`docker-compose.prod.yml` runs the recommender on one VM: PostgreSQL, the
CPU embedding server, a one-shot migration step, and one app process. A
reverse proxy on the same host terminates TLS and forwards to the app on
loopback. This is a prototype deployment, not a high-availability setup.

```
internet ──HTTPS──▶ reverse proxy (host) ──HTTP──▶ 127.0.0.1:8000 app ──▶ db, embed
                                                         └──────▶ LLM (llama.cpp server), Keycloak JWKS
```

## Before you start

- Docker Engine with Compose v2.
- A reverse proxy on the host with a TLS certificate (nginx, Caddy, Traefik).
- A Keycloak realm with:
  - a client whose tokens carry `aud: enertef-recommender` (add an audience
    mapper if the client id differs);
  - a realm role `enertef-moderator`, assigned to the people who review
    submissions.
- Outbound access to the LLM endpoint (`LLAMACPP_BASE_URL`)
  and to Hugging Face on first start (the embedding model, ~310 MB).

## Configure

```bash
cp .env.production.example .env.production
chmod 600 .env.production
openssl rand -hex 32   # for POSTGRES_PASSWORD
```

Fill in the four required values. The app refuses to start in production
with stub auth or missing Keycloak URLs (startup guards R2, R3). Never commit
`.env.production`.

**Without a Keycloak realm** (this draft): set placeholder URLs that can
never resolve, for example

```bash
KEYCLOAK_ISSUER=https://auth.invalid/realms/none
KEYCLOAK_JWKS_URL=https://auth.invalid/realms/none/protocol/openid-connect/certs
```

The app then starts, anonymous chat works (with `ANONYMOUS_LLM=true`, the
default), and every token is rejected because its signing key can't be
fetched: profiles, submissions and moderation answer 401, so nobody can
sign in or publish. Replace them with the real realm's URLs once there is
one.

## Start and update

The catalogue is generated, not in git, and is built into the image, so
generate it on the host first (see
[ingestion.md](ingestion.md#catalogue-sync-from-saved-pages)):

```bash
pip install -e .   # once, with Python 3.12
python -m app.catalogue_fetch corpus && python -m app.catalogue_sync corpus
docker compose -f docker-compose.prod.yml --env-file .env.production up -d --build
docker compose -f docker-compose.prod.yml --env-file .env.production ps
curl -s http://127.0.0.1:8000/health
```

The first `up` waits while `embed` downloads its model, up to 30 minutes on
a slow link; the model is then cached in the `llama_models` volume.

`migrate` runs `alembic upgrade head` and then the catalogue ingest, and
exits. The app starts only after it succeeded, so a failed migration never
serves traffic; a missing `data/services.json` fails it too. To deploy a new
version, `git pull` and run the same `up` command; migrations and ingest run
again before the app is replaced. To update the catalogue, run the fetch and
sync again, check the printed added/removed/changed ids, then `up --build`.

## Documents and agent mode

Project documents (READMEs, the files they link to, public deliverables)
are not built into the image: the migration step loads services only. Load
them from the corpus folder of the checkout, with the stack running, and
publish them after reviewing the printed diff (see
[ingestion.md](ingestion.md#document-ingest)):

```bash
load() {
  docker compose -f docker-compose.prod.yml --env-file .env.production run --rm \
    --user "$(id -u):$(id -g)" -e HOME=/tmp -e PYTHONPATH=/w -v "$PWD:/w" -w /w \
    --entrypoint python migrate -m app.load corpus "$@"
}
load              # writes new and changed documents unpublished, prints the diff
load --approve    # after reviewing it: the app may use them
```

Documents are used only in agent mode, the default here, and only on the
LLM path: the web chat has no login, so browser users get it through
`ANONYMOUS_LLM=true`, the default here (with `false`, the retrieved list
without an LLM). With
`REASONING_MODE=pipeline` in `.env.production` answers list services
without passages or figures, at two LLM calls per turn. An agent turn makes
several LLM calls and can take 20 s or more, so give the reverse proxy a
read timeout above that (150 s below).

## Reverse proxy

Forward everything to `127.0.0.1:8000` and set `X-Forwarded-For` and
`X-Forwarded-Proto`. nginx example:

```nginx
location / {
    proxy_pass http://127.0.0.1:8000;
    proxy_set_header Host $host;
    proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
    proxy_set_header X-Forwarded-Proto $scheme;
    proxy_read_timeout 150s;  # a chat turn waits for the LLM, several calls in agent mode

    # The app sets no security headers; the proxy adds them.
    add_header Strict-Transport-Security "max-age=31536000" always;
    add_header X-Content-Type-Options "nosniff" always;
    add_header X-Frame-Options "DENY" always;
    add_header Referrer-Policy "strict-origin-when-cross-origin" always;
}
```

The app trusts `X-Forwarded-For` from any peer because its port is bound to
loopback. Rate limits use that address for guests, so do not publish the app
port on a public interface.

## What production mode changes

| Setting | Effect |
|---|---|
| `ENV=production` | Startup guards R2, R3 |
| `REASONING_MODE` | `agent` (default here): the LLM searches with read-only tools and cites document passages and figures, falling back to the pipeline; `pipeline` (the app's own default): code selects services, the LLM explains them |
| `AUTH_MODE=keycloak` | RS256 tokens checked against the realm's JWKS. Anonymous users get LLM answers while `ANONYMOUS_LLM=true` (the default in this compose file), else the retrieved list only; any signed-in user also gets LLM explanations; moderators need `MODERATOR_ROLE` |
| `LOG_FORMAT=json` | One JSON object per line; warnings carry `event` (`llm_degraded`, `embedding_failed`, `auth_failed`, `rate_limited`) |
| Rate limits | Chat 20/min per caller, submissions 10/h and profile writes 30/h per user; 429 with `Retry-After` |

## Operations

- **Logs:** `docker compose -f docker-compose.prod.yml --env-file .env.production logs -f app`.
- **Backup:** `docker compose -f docker-compose.prod.yml --env-file .env.production exec db pg_dump -U enertef enertef > enertef-$(date +%F).sql`.
  The database holds profiles and submissions; the catalogue can be
  regenerated from enertef.eu and re-ingested. The dump creates the `vector`
  extension, so restore it into the same image (`pgvector/pgvector:pg16-trixie`).
- **Upgrading from `postgres:16`:** the database image is now
  `pgvector/pgvector:pg16-trixie`, PostgreSQL 16 with the `pgvector`
  extension on the same Debian release, so the existing data volume is used
  as it is (no dump and restore) and migration 0008 converts the embeddings
  on the next start. Take a backup first. Keep the `-trixie` tag: the
  plain `pg16` tag is built on an older Debian whose collation library
  differs, which PostgreSQL reports as a collation version mismatch.
- **Restart:** nothing is lost; the app keeps no per-user state.

## Limits of this setup

- **Rate limits are per process.** The app keeps no per-user state, so more
  processes work, but each keeps its own counters: two processes allow twice
  the configured rate. Move them to a shared store such as Redis if several
  processes must share one limit.
- No monitoring or alerting is included; the JSON logs and `/health` are the
  hooks for it.
- Backups, TLS certificates and Keycloak itself are run outside this stack.
- Key rotation in Keycloak is handled by PyJWT's JWKS refresh, but hasn't been
  tested against a real rotation.
