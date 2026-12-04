# EnerTEF AI Consultation

EnerTEF AI Consultation is a chat that helps SMEs, startups and other
energy stakeholders find the services in the [EnerTEF](https://enertef.eu)
AI services catalogue that fit their needs. Users describe their
organisation, goals and the problem they want to solve; the recommendation
engine suggests catalogue services, explains why each one fits, and cites
the project documents behind its answer. This repository holds the backend and its thin
web chat.

It implements EnerTEF Task 7.4, *AI-driven recommendation engine for
SMEs/Startups service development consultation* (technological enabler
TE-15, led by COMS, deliverables D7.2 and D7.5).

### User workflow

1. The user describes, in the chat and in their own language, their
   organisation, goals, expertise and the problem they want to address.
2. The engine recommends matching catalogue services, asks a clarifying
   question when the request is too vague, or says that no service matches.
3. Each recommendation says why it fits; in agent mode it also lists the
   document passages behind it, with document, section and link, and
   figures where the source has them.
4. The user asks follow-up questions (how a service works, what data it
   needs, results from the demonstrations), optionally limited to services
   they tick.
5. The user opens the service's page on enertef.eu to take it further.

A transmission system operator asks for a grid stability assessment
service and gets one recommendation, with the reason it fits and links to
its service page, repository and README:

![A TSO's question answered with the Dynamic AI-Enhanced Transmission Grid Stability Assessment service](docs/figures/261204-consultation-screenshot.png)

A follow-up about the service's results returns figures from deliverable
D5.2, each with its caption, section link and CC BY 4.0 credit line:

<p>
  <img src="docs/figures/261204-consultation-report_part1.png" width="49%" alt="Follow-up question about performance charts, answered with Figure 17 from D5.2">
  <img src="docs/figures/261204-consultation-report_part2.png" width="49%" alt="Figures 18 and 19 from D5.2 with their captions and CC BY 4.0 credit lines">
</p>

### Task 7.4 and what this prototype covers

| The task asks for | Here today |
|---|---|
| Services from the AI services catalogue (T2.1) | Every published service (65 on 2026-12-04), transcribed from enertef.eu; every card is a real catalogue entry with a link to its service page |
| Guidance by profile, strategic goals and expertise | Taken from what the user writes in the chat. A signed-in user's stored profile adds energy-node and capability hints; its goals and skills fields are stored but not yet used in ranking, and the web chat has no profile form or login yet |
| Insights from the WP5 demonstrations | Agent mode searches and cites D5.2 (*Demonstration of AI services across EnerTEF's nodes and satellites*), where its sections are linked to services, with figures under their CC BY licence. D5.1 is loaded but not yet linked to services; D5.3 is not yet public |
| Explore and understand the recommendations | Each card says why it fits and lists the document passages behind it, with document, section and link; follow-up questions can be limited to services the user ticks |
| Before accessing the EnerTEF marketplace | Cards link to the service's enertef.eu page; there is no marketplace integration |
| A user-friendly, accessible interface | A single-page chat; not yet tested with users or audited for accessibility |

**Real data and test fixtures.** The catalogue, READMEs and documents the app
serves are real: generated from enertef.eu, the partners' GitHub
repositories and public deliverables (see Quickstart), never kept in git.
The tests use a made-up catalogue (`tests/fixtures/services.json`) and a
stub LLM, and the local demo stack (`docker-compose.yml`) runs with stub
authentication and, unless you configure a real model, the stub LLM. The
evaluation set (`data/eval_retrieval.json`) runs against the real catalogue;
its expected answers are a first draft.

**Status: prototype.** A single-VM production setup exists
([docs/deployment.md](docs/deployment.md)): Keycloak auth, rate limits, JSON
logs, migrations as a separate step. It has not been load-tested or run
against a real Keycloak realm. The evaluation set's expected answers are a
first draft that still needs review by the service owners.

## How it works

The catalogue (services transcribed from enertef.eu) is searched with
hybrid retrieval: PostgreSQL full-text match plus dense embeddings
(embeddinggemma-2, on CPU), with energy-node and capability boosts. Items
below a similarity threshold are dropped, so an off-topic question gets "no
matching services" rather than filler. Retrieval involves no generative LLM.
On top of it, `REASONING_MODE` chooses one of two modes:

- **`pipeline`** (the app's default; the production compose uses `agent`):
  the LLM maps the message to energy node and capability codes, code
  retrieves the services, and the LLM writes a short "why" for each and
  may drop misfits, or asks a clarifying question when the request is too
  vague. It cannot add services, and it uses no project
  documents.
- **`agent`:** the LLM searches with read-only tools: the catalogue, a
  service's README, and passages and figures from project documents (the
  READMEs and files linked from them, and public deliverables). It answers
  in prose and cites the document and section it used. Code keeps only the
  services and passages the tools returned in that turn and takes titles,
  owners, links and citations from the database. If the model gives no
  usable answer, the pipeline answers instead.

Documents enter through a reviewed load and are used only after approval.
Loaded today: the service READMEs and the files they link to, and the
public deliverable D5.2, of which some sections are linked to services.
The D5.1 sections are not yet linked to services, and D5.3 will be added
once it is public on CORDIS. Figures are shown only from documents under a
CC BY licence, with the credit line.

In this draft anonymous users get the full LLM answers too
(`ANONYMOUS_LLM=true`, the default in both compose files), because the web
chat has no login yet. With `ANONYMOUS_LLM=false` they get the retrieved
list only, without an LLM call, and only signed-in users (any Keycloak
account, through an API client that sends a token) get LLM answers. What
anonymous users may use will be settled in a later release. Passages and figures appear only for services that have
approved documents linked to them, and only those the answer cites. The model
prose is instructed to stay within the retrieved services and documents but
is not checked; the cards and citation links are.

Recommendations are always real catalogue entries, and submissions only become
searchable after a moderator publishes them. Project rules and invariants are in
[AGENTS.md](AGENTS.md).

**Stack:** Python 3.12, FastAPI, PostgreSQL (SQLAlchemy 2.1 + psycopg 3,
Alembic), Keycloak JWT auth, pluggable LLM provider (a stub for tests, or a
self-hosted llama.cpp server, by default with Qwen3.6 35B-A3B),
embeddinggemma-2 embeddings on a CPU llama.cpp container.

## Quickstart

```bash
pip install -e .                          # once, for the two catalogue commands
python -m app.catalogue_fetch corpus      # save the enertef.eu service pages (~1 min)
python -m app.catalogue_sync corpus       # write data/services.json
docker compose up --build
```

The catalogue is not kept in git: the first two commands build
`data/services.json` from the public pages on enertef.eu
([docs/ingestion.md](docs/ingestion.md#catalogue-sync-from-saved-pages)).
Open http://localhost:8000. This runs migrations, loads and embeds the catalogue
from `data/services.json`, and starts the app with a stub LLM and stub auth — no
keys needed. The first start downloads the embedding model (~310 MB). Details, stub-auth headers and a smoke-test checklist:
[docs/running-locally.md](docs/running-locally.md).

Project documents (the READMEs and files `catalogue_fetch` saved, and any
public deliverables) are loaded separately, with the stack running, and
used only after you approve them:

```bash
load() {
  docker compose run --rm --user "$(id -u):$(id -g)" -e HOME=/tmp \
    -e PYTHONPATH=/w -v "$PWD:/w" -w /w --entrypoint python app -m app.load corpus "$@"
}
load              # writes new and changed documents unpublished, prints the diff
load --approve    # after reviewing it: the app may use them
```

Deliverables are not fetched: put the public DOCX in `corpus/deliverables/`
and add its row to `corpus/sources.csv` by hand, with the services or
sections it belongs to
([docs/ingestion.md](docs/ingestion.md#document-ingest)). Passages and
figures appear only in agent mode with a real LLM (below); the stub LLM
falls back to the plain service list.

To use a real LLM, set `LLM_PROVIDER=llamacpp` with `LLAMACPP_BASE_URL` (a
self-hosted llama.cpp server). All settings are listed in [.env.example](.env.example); put local
values in a git-ignored `docker-compose.override.yml` or `.env`, never in
tracked files.

## Development

```bash
python3.12 -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
cp .env.example .env

ruff check . && ruff format --check . && ty check app/ alembic/
DATABASE_URL=postgresql://enertef:enertef@localhost:5432/enertef_test pytest
python -m app.evaluate   # retrieval quality against data/eval_retrieval.json
```

Database tests need `DATABASE_URL` pointing at a **dedicated test database** —
they migrate it up and back down to empty. Without it they are skipped. Live
LLM smoke tests run only when `LLAMACPP_BASE_URL` is set.

## Documentation

| Topic | Doc |
|-------|-----|
| Running locally (demo, smoke test) | [docs/running-locally.md](docs/running-locally.md) |
| Architecture overview (diagram) | [docs/architecture.md](docs/architecture.md) |
| Chat API and environment variables | [docs/api.md](docs/api.md) |
| Data model (authoritative schema) | [docs/data-model.md](docs/data-model.md) |
| Retrieval and scoring | [docs/retrieval.md](docs/retrieval.md) |
| Reasoning and prompt hygiene | [docs/reasoning.md](docs/reasoning.md) |
| LLM providers | [docs/llm-provider.md](docs/llm-provider.md) |
| Authentication | [docs/auth.md](docs/auth.md) |
| Submissions and moderation | [docs/submissions.md](docs/submissions.md) |
| Catalogue ingestion | [docs/ingestion.md](docs/ingestion.md) |
| Deploying to a single VM | [docs/deployment.md](docs/deployment.md) |

## Funding

EnerTEF is co-funded by the European Union under Grant Agreement
No 101172887. Views and opinions expressed are those of the author(s) only
and do not necessarily reflect those of the European Union or the granting
authority. Neither the European Union nor the granting authority can be held
responsible for them.

## License

Apache 2.0 — see [LICENSE](LICENSE). Contributors are listed in
[CONTRIBUTORS.md](CONTRIBUTORS.md).
