# EnerTEF AI Consultation — Data Model

The schema as implemented by the Alembic migrations in `alembic/versions/`
(0001–0011). It is updated with every migration; where this sketch and a
migration disagree, the migration is right and this file is a bug.

## Design principles

1. One PostgreSQL database holds everything: catalogue, ideas, profiles, quarantine,
   and both search modes (full-text and dense vectors).
2. The retrieval layer reads only from **approved, published** content. Unmoderated
   user submissions live in a separate state and are never visible to retrieval.
3. Personal data exists only for authenticated (Keycloak) users and is linked by the
   Keycloak subject identifier, never by storing credentials locally.
4. Search is hybrid: native Postgres `tsvector` full-text plus dense embeddings
   stored as `pgvector` `vector(768)` with HNSW indexes (migration 0008; plain
   `REAL[]` since migration 0005 before that), compared in SQL by cosine
   distance.

## Entities overview

- `service` — the EnerTEF catalogue items, transcribed from the enertef.eu service pages.
- `tef_node` — controlled vocabulary of nodes/satellites (DSO, EV, RES, TSO, BUILD, IND, H2, DHN).
- `capability` — controlled vocabulary of core capabilities (7 values).
- `service_capability` — many-to-many join between service and capability.
- `submission` — user-contributed ideas/projects. Has a moderation lifecycle.
- `user_profile` — stored profile for logged-in users only.
- `document` — a project document from the corpus folder (README, a file a README
  links to, public deliverable), evidence for services. Enters unpublished.
- `document_service` — which services a document (or part of it) is evidence for.
- `document_found_in` — the README(s) a document was reached from.
- `document_chunk` — a document's text split along headings, searched and cited.
- `document_figure` — a captioned image of a DOCX deliverable, stored with its document.

## Controlled vocabularies

`tef_node.code` ∈ { DSO, EV, RES, TSO, BUILD, IND, H2, DHN }
`capability.code` ∈ {
  MONITORING_ANOMALY,
  PREDICTIVE_PRESCRIPTIVE,
  OPTIMIZATION_DECISION,
  AUTOMATION_CONTROL,
  DATA_INTEGRATION,
  REGULATORY_COMPLIANCE,
  UI_VISUALIZATION
}

These mirror the public catalogue facets exactly so that recommendations are
explainable in the same terms users already see on enertef.eu.

## Moderation lifecycle (submissions)

```
DRAFT --> PENDING_REVIEW --> APPROVED --> PUBLISHED
                       \--> REJECTED
PUBLISHED --> ARCHIVED
```

Retrieval reads ONLY rows in state `PUBLISHED`.
Only signed-in users create submissions; they enter `PENDING_REVIEW`, and a
moderator's approve moves them straight to `PUBLISHED` (reject: `REJECTED`).
`DRAFT`, `APPROVED` and `ARCHIVED` are allowed by the constraint but not used
yet. A submission NEVER reaches `PUBLISHED` without an explicit human
moderation action. This is the
prompt-injection / spam containment boundary and is non-negotiable.

## Schema (authoritative DDL sketch)

```sql
-- Controlled vocabularies -------------------------------------------------

CREATE TABLE tef_node (
    code        TEXT PRIMARY KEY,        -- e.g. 'DSO'
    label       TEXT NOT NULL,           -- e.g. 'TEF DSO Node'
    kind        TEXT NOT NULL            -- 'node' | 'satellite'
);

CREATE TABLE capability (
    code        TEXT PRIMARY KEY,        -- e.g. 'MONITORING_ANOMALY'
    label       TEXT NOT NULL            -- e.g. 'Monitoring & Anomaly Detection'
);

-- Catalogue ---------------------------------------------------------------

CREATE TABLE service (
    id              BIGINT PRIMARY KEY,          -- mirrors enertef.eu /service/details/{id}
    title           TEXT NOT NULL,
    owner           TEXT,                         -- partner / end user, e.g. 'ELES'
    node_code       TEXT REFERENCES tef_node(code),
    description     TEXT NOT NULL,
    source_url      TEXT,                         -- canonical enertef.eu URL
    -- Extra page fields, verbatim from the service page (migration 0006); display only
    business_need   TEXT,
    kpis            TEXT[] NOT NULL DEFAULT '{}',
    data_provided   TEXT[] NOT NULL DEFAULT '{}',
    repository_url  TEXT,                         -- the page's GitHub link
    -- README of that repository, verbatim, ENERTEF organisation only (migration 0007);
    -- read whole by the agent's get_readme tool, not searched
    readme          TEXT,
    readme_url      TEXT,                         -- the README pinned to the commit it was read at
    is_published    BOOLEAN NOT NULL DEFAULT TRUE,
    ingested_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at      TIMESTAMPTZ NOT NULL DEFAULT now(),

    -- Full-text search (release 1)
    search_tsv      TSVECTOR
        GENERATED ALWAYS AS (
            setweight(to_tsvector('english', coalesce(title,'')), 'A') ||
            setweight(to_tsvector('english', coalesce(description,'')), 'B')
        ) STORED,

    -- Dense search (migration 0005, vector(768) since 0008): L2-normalised
    -- embedding of "title + description", written by the ingest loader. NULL =
    -- not embedded (embedding service off or failed); retrieval then needs a
    -- text match. Index: service_embedding_hnsw (hnsw, vector_cosine_ops).
    embedding       vector(768)
);

CREATE INDEX service_search_idx ON service USING GIN (search_tsv);
CREATE INDEX service_node_idx   ON service (node_code);

CREATE TABLE service_capability (
    service_id      BIGINT REFERENCES service(id) ON DELETE CASCADE,
    capability_code TEXT REFERENCES capability(code),
    PRIMARY KEY (service_id, capability_code)
);

-- User submissions (ideas / projects) -------------------------------------

CREATE TABLE submission (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    title           TEXT NOT NULL,
    body            TEXT NOT NULL,
    submitter_sub   TEXT NOT NULL,                -- Keycloak subject of the signed-in submitter
    node_code       TEXT REFERENCES tef_node(code),
    status          TEXT NOT NULL DEFAULT 'PENDING_REVIEW',
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now(),
    moderated_at    TIMESTAMPTZ,
    moderated_by    TEXT,                         -- moderator identity
    reject_reason   TEXT,

    -- Full-text search (added in migration 0004, mirrors service.search_tsv)
    search_tsv      TSVECTOR
        GENERATED ALWAYS AS (
            setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
            setweight(to_tsvector('english', coalesce(body, '')), 'B')
        ) STORED,

    -- Dense search (migration 0005, vector(768) since 0008): written when a
    -- moderator publishes the submission. NULL until then, or if embedding
    -- failed. Index: submission_embedding_hnsw (hnsw, vector_cosine_ops).
    embedding       vector(768),

    CONSTRAINT submission_status_chk CHECK (
        status IN ('DRAFT','PENDING_REVIEW','APPROVED','PUBLISHED','REJECTED','ARCHIVED')
    )
);

CREATE INDEX submission_status_idx  ON submission (status);
CREATE INDEX submission_search_idx  ON submission USING GIN (search_tsv);

-- Logged-in user profiles (personal data — authenticated only) -------------

CREATE TABLE user_profile (
    sub              TEXT PRIMARY KEY,             -- Keycloak subject identifier
    user_type        TEXT,                         -- 'SME','DATA_PROVIDER','TSO','DSO','COMMUNITY', etc.
    node_hint        TEXT REFERENCES tef_node(code), -- preferred TEF node (seeds chat context)
    capability_hints TEXT[] NOT NULL DEFAULT '{}', -- preferred capability codes (seeds chat context)
    domain_tags      TEXT[] NOT NULL DEFAULT '{}', -- free-form domain interests (stored, not used in ranking)
    skills           TEXT[] NOT NULL DEFAULT '{}', -- stored, not used in ranking
    strategic_goals  TEXT,                          -- stored, not used in ranking
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    consent_version  TEXT NOT NULL                 -- which consent text they accepted
);

-- Project documents as evidence (migration 0009) -----------------------------
-- Filled by the reviewed document ingest (app.load). Text is stored as extracted,
-- never rewritten by a model; links to services come from service pages,
-- the manifest or READMEs, never from a model. Retrieval may read only
-- documents with is_published = TRUE, and their chunks.

CREATE TABLE document (
    id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    path                TEXT NOT NULL UNIQUE,      -- path in the corpus folder, the sources.csv key
    kind                TEXT NOT NULL,             -- sources.csv kind: readme, repo_file, zenodo_record, deliverable, ...
    title               TEXT NOT NULL,
    reference           TEXT,                      -- deliverable number, e.g. 'D5.3'
    source_url          TEXT NOT NULL,             -- resolves to the original (pinned to a commit or record if it has one)
    source_revision     TEXT,                      -- commit SHA or record version the text was read at
    dissemination_level TEXT NOT NULL DEFAULT 'PU' CHECK (dissemination_level = 'PU'),  -- set, not detected: the reviewer checks a file is public
    language            TEXT,                      -- ISO 639-1, if known
    content_sha256      TEXT NOT NULL,             -- change detection on re-ingest
    is_published        BOOLEAN NOT NULL DEFAULT FALSE,  -- quarantine: the reviewed ingest publishes
    updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE document_found_in (                 -- several when READMEs share a target
    document_id UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    found_in_id UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    PRIMARY KEY (document_id, found_in_id),
    CHECK (document_id <> found_in_id)
);

CREATE TABLE document_service (                  -- whole file, a page range, or a heading's section
    id          BIGSERIAL PRIMARY KEY,
    document_id UUID   NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    service_id  BIGINT NOT NULL REFERENCES service(id) ON DELETE CASCADE,
    page_from   INT,
    page_to     INT,
    anchor      TEXT,                            -- heading anchor; the section runs to the next heading of its level
    origin      TEXT NOT NULL CHECK (origin IN ('service_page', 'manifest', 'readme_link')),
    UNIQUE NULLS NOT DISTINCT (document_id, service_id, page_from, page_to, anchor),
    CHECK ((page_from IS NULL) = (page_to IS NULL) AND page_from <= page_to)
);
CREATE INDEX document_service_service_idx ON document_service (service_id);

CREATE TABLE document_chunk (
    id           BIGSERIAL PRIMARY KEY,
    document_id  UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    ordinal      INT  NOT NULL,                  -- position in the document
    heading_path TEXT,                           -- e.g. 'TEF RES > Cascaded Hydropower Forecasting > Results'
    page_from    INT,                            -- PDFs only
    page_to      INT,
    anchor       TEXT,                           -- deep-link suffix, e.g. '#inputs'
    text         TEXT NOT NULL,                  -- verbatim extracted text
    search_tsv   TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
    embedding    vector(768),
    UNIQUE (document_id, ordinal)
);
CREATE INDEX document_chunk_search_idx ON document_chunk USING GIN (search_tsv);
CREATE INDEX document_chunk_embedding_hnsw ON document_chunk USING hnsw (embedding vector_cosine_ops);

-- One row per image; a caption covering several images has several rows. No approval of its own:
-- visible exactly when its document is approved and its section is linked to a published service.
CREATE TABLE document_figure (
    id           BIGSERIAL PRIMARY KEY,
    document_id  UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
    ordinal      INT  NOT NULL,                  -- position among the document's images
    anchor       TEXT,                           -- section it is in, e.g. '§4.1.2'
    label        TEXT NOT NULL,                  -- 'Figure 12'
    caption      TEXT NOT NULL,                  -- the caption paragraph as written
    media_type   TEXT NOT NULL CHECK (media_type IN ('image/png', 'image/jpeg')),
    image        BYTEA NOT NULL,
    image_sha256 TEXT NOT NULL,
    licence      TEXT,                           -- as the document states it, 'CC BY 4.0'; NULL: not shown
    licence_url  TEXT,                           -- the licence link the document gives
    UNIQUE (document_id, ordinal)
);
```

Images live in the database rather than a media volume, so they are
approved, removed and backed up with their document (a few tens of MB per
deliverable).

## What is explicitly out of the schema

- No storage of raw LLM prompts or full response bodies (privacy + cost).
- No storage of chat conversations, for guests or signed-in users.
- No log of recommendations or queries.

## Retrieval contract (informs, but is not, the schema)

The retrieval layer exposes a single internal interface:

    retrieve(query_text, filters) -> ranked list of candidates

Implementation: structured facet boosts (node_code, capability) combined
with Postgres full-text ranking over `search_tsv` and, when an embedding
service is configured, dense similarity over `embedding` with a relevance
gate. Document passages are searched separately
(`retrieve_passages(query, service_ids, limit)`) and returned under the
services they are linked to ([retrieval.md](retrieval.md)).
