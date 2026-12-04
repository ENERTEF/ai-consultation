# Running Locally — One-Command Demo

> **Local demo only.** This setup uses stub authentication and a stub LLM
> (deterministic, no API key). It is explicitly not production-hardened;
> see [deployment.md](deployment.md) for the production setup.

---

## Prerequisites

- Docker and Docker Compose (v2 — `docker compose`, not `docker-compose`)
- Python 3.12 on the host, for the two catalogue commands below
- A few hundred MB of disk for the Postgres volume and Python image

---

## Quickstart

The catalogue (`data/services.json`) is generated from enertef.eu and not
kept in git, so build it first. It is copied into the app image, so do this
before `--build`:

```bash
pip install -e .                          # once, for the two catalogue commands
python -m app.catalogue_fetch corpus      # save the enertef.eu service pages (~1 min)
python -m app.catalogue_sync corpus       # write data/services.json
docker compose up --build
```

Without it the app still starts, with an empty catalogue and a warning in
the log. The tests don't need it: they use the made-up catalogue in
`tests/fixtures/services.json`. Project documents (passages and figures)
are loaded separately, after the stack is up: see the README Quickstart and
[ingestion.md](ingestion.md#document-ingest).

That single command:
1. Pulls PostgreSQL 16 with `pgvector` (`pgvector/pgvector:pg16-trixie`) and the llama.cpp server image, and builds the app image
   from the `Dockerfile`.
2. Starts Postgres and the `embed` service (embeddinggemma-2 on CPU, for hybrid
   search), each with a health check. **On first start `embed` downloads the
   model (~310 MB) from Hugging Face**, so it can take a minute or two to become
   healthy; later starts reuse the `llama_models` volume.
3. Once both are healthy, the app container:
   - Waits for the DB to accept connections
   - Runs `alembic upgrade head` (applies all migrations)
   - Runs `python -m app.ingest` (loads and embeds the catalogue — idempotent;
     skipped with a warning if `data/services.json` is missing)
   - Starts `uvicorn` on port 8000

**Open your browser:** http://localhost:8000

The guest chat is immediately usable — no login, no API key.

### Local settings

Put anything specific to your machine or organisation — a different host
port, `LLM_PROVIDER=llamacpp` with your server's `LLAMACPP_BASE_URL`, API
keys — in `docker-compose.override.yml` next to `docker-compose.yml`. Compose
loads it automatically and git ignores it, so internal URLs and secrets never
reach the (public) repository. Example:

```yaml
services:
  app:
    ports: !override
      - "4000:8000"
    environment:
      LLM_PROVIDER: llamacpp
      LLAMACPP_BASE_URL: https://llm.example.eu/v1
```

### Re-runs

`docker compose up` (without `--build`) is safe to run repeatedly. The
migrate and ingest steps are idempotent.

### Clean slate

```bash
docker compose down -v   # removes the named volume
docker compose up --build
```

---

## Stub auth explained

In `AUTH_MODE=stub` the authenticated user identity is set by the
`X-Debug-Sub` HTTP header. Any string you put there becomes your Keycloak
subject (`sub`). No token validation occurs. This mode is blocked by startup
guard R2 when `ENV=production`.

`X-Debug-Roles` (comma-separated) stands in for the user's Keycloak realm
roles. Moderators hold the `enertef-moderator` role, so send
`X-Debug-Roles: enertef-moderator` to exercise the moderation endpoints.

---

## Exercising each tier

### 1. Guest chat (browser)

Open http://localhost:8000. Type a message. The UI has no login, but the dev
compose sets `ANONYMOUS_LLM=true`, so it shows explanations as a signed-in
user would see them (with the default stub LLM they are templated text).
With `ANONYMOUS_LLM=false` the UI shows the retrieved list only.

To call the signed-in path explicitly, send the stub auth header:

```bash
curl -s -X POST http://localhost:8000/api/chat \
  -H "Content-Type: application/json" -H "X-Debug-Sub: alice" \
  -d '{"message": "predict fuel cell degradation"}' | python3 -m json.tool
# "used_llm" is false with the default stub LLM; set LLM_PROVIDER=llamacpp and LLAMACPP_BASE_URL for real explanations
```

### 2. Health check

```bash
curl http://localhost:8000/health
# {"status":"ok"}
```

### 3. Authenticated profile (curl)

```bash
# Create / update a profile
curl -s -X PUT http://localhost:8000/api/profile \
  -H "Content-Type: application/json" \
  -H "X-Debug-Sub: alice" \
  -d '{
    "user_type": "SME",
    "node_hint": "DSO",
    "capability_hints": ["MONITORING_ANOMALY"],
    "consent_version": "v1"
  }' | python3 -m json.tool

# Read it back
curl -s http://localhost:8000/api/profile \
  -H "X-Debug-Sub: alice" | python3 -m json.tool

# Guest (no header) gets 401
curl -s -o /dev/null -w "%{http_code}" http://localhost:8000/api/profile
# 401
```

### 4. Submit an idea

```bash
curl -s -X POST http://localhost:8000/api/submissions \
  -H "Content-Type: application/json" \
  -H "X-Debug-Sub: alice" \
  -d '{
    "title": "Automated fault detection for EV charging stations",
    "body": "Combine smart-meter anomaly detection with SCADA integration to flag faults in real time.",
    "node_code": "EV"
  }' | python3 -m json.tool
# Note the "id" field — you need it for moderation below
```

The submission starts in `PENDING_REVIEW` and does **not** appear in chat
recommendations until a moderator approves it.

### 5. Moderate a submission (approve → PUBLISHED)

Replace `<SUBMISSION_ID>` with the UUID from the previous step:

```bash
# Approve (demo-moderator holds the enertef-moderator role)
curl -s -X POST http://localhost:8000/api/moderation/<SUBMISSION_ID>/approve \
  -H "X-Debug-Sub: demo-moderator" -H "X-Debug-Roles: enertef-moderator" | python3 -m json.tool
# status should be "PUBLISHED"

# A non-moderator gets 403
curl -s -o /dev/null -w "%{http_code}" \
  -X POST http://localhost:8000/api/moderation/<SUBMISSION_ID>/approve \
  -H "X-Debug-Sub: alice"
# 403
```

### 6. See the published submission appear in recommendations

```bash
curl -s -X POST http://localhost:8000/api/chat \
  -H "Content-Type: application/json" \
  -d '{"message": "automated fault detection EV charging"}' | python3 -m json.tool
# The approved submission title should appear in "recommendations"
# with "source": "submission"
```

The agent does not search submissions yet; this works here because the
stub LLM makes every agent turn fall back to the pipeline. With a real LLM
in agent mode, check it with `ANONYMOUS_LLM=false` (the list-only path,
which searches submissions) instead.

### 7. Moderation queue

```bash
# Submit a second idea (stays PENDING_REVIEW); keep its id for step 9
curl -s -X POST http://localhost:8000/api/submissions \
  -H "Content-Type: application/json" \
  -H "X-Debug-Sub: bob" \
  -d '{"title": "Grid flexibility marketplace", "body": "P2P flexibility trading using blockchain ledger."}' \
  | python3 -m json.tool

# View the queue as a moderator
curl -s http://localhost:8000/api/moderation/queue \
  -H "X-Debug-Sub: demo-moderator" -H "X-Debug-Roles: enertef-moderator" | python3 -m json.tool
```

### 8. My submissions

```bash
curl -s http://localhost:8000/api/submissions/mine \
  -H "X-Debug-Sub: alice" | python3 -m json.tool
# alice's submissions only — not bob's
```

### 9. Reject a submission

Only a submission still in `PENDING_REVIEW` can be rejected, so use bob's
from step 7, not the one approved in step 5. The request needs a JSON body;
`{}` is enough when there is no reason.

```bash
curl -s -X POST http://localhost:8000/api/moderation/<SECOND_SUBMISSION_ID>/reject \
  -H "Content-Type: application/json" \
  -H "X-Debug-Sub: demo-moderator" -H "X-Debug-Roles: enertef-moderator" \
  -d '{"reject_reason": "Out of scope for this release."}' | python3 -m json.tool
```

---

## Manual smoke checklist

A reviewer can verify the demo is working correctly by following these steps:

- [ ] `docker compose up --build` completes with no errors; `uvicorn` log
      shows "Application startup complete."
- [ ] `curl http://localhost:8000/health` returns `{"status":"ok"}`.
- [ ] Browser at http://localhost:8000 loads the chat UI.
- [ ] A chat message about an energy need returns a non-empty
      `recommendations` array; with `ANONYMOUS_LLM=false` and no `X-Debug-Sub`
      every `why` is `null`.
- [ ] An off-topic chat message (e.g. "how do I bake sourdough bread")
      returns an empty `recommendations` array and a "No matching services"
      reply (hybrid search's relevance gate).
- [ ] `GET /api/profile` without a header returns HTTP 401.
- [ ] `PUT /api/profile` with `X-Debug-Sub: alice` returns 200.
- [ ] `POST /api/submissions` with `X-Debug-Sub: alice` returns 201 with
      `"status": "PENDING_REVIEW"`.
- [ ] A chat query for the submission title does NOT include it in
      recommendations (quarantine active).
- [ ] `POST /api/moderation/<id>/approve` with `X-Debug-Sub: demo-moderator`
      and `X-Debug-Roles: enertef-moderator` returns 200 with `"status": "PUBLISHED"`.
- [ ] The same chat query now includes the submission in recommendations
      with `"source": "submission"`.
- [ ] `POST /api/moderation/<id>/approve` a second time returns 409.
- [ ] `docker compose down -v && docker compose up --build` completes
      cleanly (volume removed and rebuilt from scratch).

---

## Bare-metal (without Docker)

If you prefer to run outside Docker:

1. Start a local PostgreSQL 16 with the `pgvector` extension available, DB
   `enertef`, user `enertef`, password `enertef` (or adjust `DATABASE_URL`).
2. Copy `.env.example` to `.env` and edit as needed.
3. Install: `pip install -e ".[dev]"`
4. Migrate: `alembic upgrade head`
5. Catalogue: `python -m app.catalogue_fetch corpus && python -m app.catalogue_sync corpus`,
   then ingest: `python -m app.ingest`
6. Run: `uvicorn app.main:app --reload`

---

## What the local demo leaves out

The local demo favours a one-command start over production settings. The
production setup in `docker-compose.prod.yml` adds the rest; see
[deployment.md](deployment.md):

| Local demo | Production |
|---|---|
| Plain HTTP on localhost | TLS at a reverse proxy on the host |
| Stub auth (`X-Debug-Sub`, `X-Debug-Roles` headers) | Keycloak JWT validation; moderators need a realm role |
| Migrations and ingest on app start | A one-shot `migrate` step before the app starts |
| `ENV=development`: startup guards off | `ENV=production`: guards R2 and R3 enforced |
| Text logs | JSON logs (`LOG_FORMAT=json`) |
