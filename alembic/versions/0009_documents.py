"""Project documents as evidence for services: documents, their service links, chunks.

A document is one file from the corpus folder (a README, a file a README
links to, a public deliverable), keyed by its path there, as the manifest
(sources.csv) lists it. Text is stored as extracted, never rewritten by a
model (AGENTS.md invariant 2). Documents enter unpublished; only the
reviewed ingest publishes them, and retrieval reads only published documents
and their chunks (invariant 3). Public content only.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-03
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE document (
            id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            path                TEXT NOT NULL UNIQUE,
            kind                TEXT NOT NULL,
            title               TEXT NOT NULL,
            reference           TEXT,
            source_url          TEXT NOT NULL,
            source_revision     TEXT,
            dissemination_level TEXT NOT NULL DEFAULT 'PU' CHECK (dissemination_level = 'PU'),
            language            TEXT,
            content_sha256      TEXT NOT NULL,
            is_published        BOOLEAN NOT NULL DEFAULT FALSE,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)
    # The README(s) a document was reached from; several when READMEs share a target.
    op.execute("""
        CREATE TABLE document_found_in (
            document_id UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            found_in_id UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            PRIMARY KEY (document_id, found_in_id),
            CHECK (document_id <> found_in_id)
        )
    """)
    op.execute("""
        CREATE TABLE document_service (
            id          BIGSERIAL PRIMARY KEY,
            document_id UUID   NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            service_id  BIGINT NOT NULL REFERENCES service(id) ON DELETE CASCADE,
            page_from   INT,
            page_to     INT,
            anchor      TEXT,
            origin      TEXT NOT NULL CHECK (origin IN ('service_page', 'manifest', 'readme_link')),
            UNIQUE NULLS NOT DISTINCT (document_id, service_id, page_from, page_to, anchor),
            CHECK ((page_from IS NULL) = (page_to IS NULL) AND page_from <= page_to)
        )
    """)
    op.execute("CREATE INDEX document_service_service_idx ON document_service (service_id)")
    op.execute("""
        CREATE TABLE document_chunk (
            id           BIGSERIAL PRIMARY KEY,
            document_id  UUID NOT NULL REFERENCES document(id) ON DELETE CASCADE,
            ordinal      INT  NOT NULL,
            heading_path TEXT,
            page_from    INT,
            page_to      INT,
            anchor       TEXT,
            text         TEXT NOT NULL,
            search_tsv   TSVECTOR GENERATED ALWAYS AS (to_tsvector('english', text)) STORED,
            embedding    vector(768),
            UNIQUE (document_id, ordinal)
        )
    """)
    op.execute("CREATE INDEX document_chunk_search_idx ON document_chunk USING GIN (search_tsv)")
    op.execute("CREATE INDEX document_chunk_embedding_hnsw ON document_chunk USING hnsw (embedding vector_cosine_ops)")


def downgrade() -> None:
    op.execute("DROP TABLE document_chunk")
    op.execute("DROP TABLE document_service")
    op.execute("DROP TABLE document_found_in")
    op.execute("DROP TABLE document")
