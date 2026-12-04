"""Catalogue ingestion: load data/services.json into the service tables.

Usage:
    python -m app.ingest                    # uses default data/services.json
    python -m app.ingest path/to/file.json  # explicit path

The loader is fail-closed: if any row references an unknown node_code or
capability_code, the entire load is aborted and nothing is written.
Running the loader more than once is safe (idempotent upsert).

The seed file is the source of truth: services missing from it are unpublished
(is_published = FALSE, kept for audit), and services that reappear are
published again.

When dense search is configured (EMBEDDING_BASE_URL), every service is
embedded on each run. If the embedding service fails, the load still
completes with embeddings cleared (NULL) and a warning: retrieval then needs a
full-text match for those services instead of serving stale vectors.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path

import sqlalchemy as sa

from app import embeddings
from app.config import settings

logger = logging.getLogger(__name__)

DEFAULT_SEED = Path(__file__).parent.parent / "data" / "services.json"

REQUIRED_FIELDS = {"id", "title", "description", "node_code", "source_url"}
OPTIONAL_FIELDS = {
    "owner",
    "capability_codes",
    "business_need",
    "kpis",
    "data_provided",
    "repository_url",
    "readme",
    "readme_url",
}
# Provenance invariant: every service points at its own catalogue page.
SOURCE_URL = "https://enertef.eu/service/details/{id}"
# READMEs are accepted only from the project partners' GitHub organisation,
# pinned to the commit they were read at.
GITHUB_ORG = "ENERTEF"
README_URL_RE = re.compile(rf"https://github\.com/{GITHUB_ORG}/[A-Za-z0-9_.-]+/blob/[0-9a-f]{{40}}/[^/\s]+")


def _load_file(path: Path) -> list[dict]:
    with path.open() as fh:
        data = json.load(fh)
    if not isinstance(data, list):
        raise SystemExit(f"ERROR: {path} must contain a JSON array, got {type(data).__name__}")
    if not data:
        # An empty seed would unpublish the whole catalogue.
        raise SystemExit(f"ERROR: {path} is empty — refusing to unpublish every service")
    return data


def _is_text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _row_errors(row: object, valid_nodes: set[str], valid_caps: set[str]) -> list[str]:
    if not isinstance(row, dict):
        return [f"must be a JSON object, got {type(row).__name__}"]
    errors: list[str] = []
    if unknown := row.keys() - REQUIRED_FIELDS - OPTIONAL_FIELDS:
        errors.append(f"unknown fields {sorted(unknown)}")
    if missing := REQUIRED_FIELDS - row.keys():
        return [*errors, f"missing required fields {sorted(missing)}"]

    sid = row["id"]
    if not isinstance(sid, int) or isinstance(sid, bool) or sid <= 0:
        errors.append(f"id must be a positive integer, got {sid!r}")
    for field in ("title", "description"):
        if not _is_text(row[field]):
            errors.append(f"{field} must be non-empty text")
    errors += [
        f"{field} must be non-empty text or absent"
        for field in ("owner", "business_need", "repository_url", "readme")
        if row.get(field) is not None and not _is_text(row[field])
    ]
    if ("readme" in row) != ("readme_url" in row):
        errors.append("readme and readme_url go together")
    elif "readme_url" in row and not README_URL_RE.fullmatch(str(row["readme_url"])):
        errors.append(f"readme_url must be a commit-pinned {GITHUB_ORG} README link, got {row['readme_url']!r}")
    errors += [
        f"{field} must be a list of non-empty text"
        for field in ("kpis", "data_provided")
        if not isinstance(row.get(field, []), list) or not all(_is_text(i) for i in row.get(field, []))
    ]
    if row["source_url"] != SOURCE_URL.format(id=sid):
        errors.append(f"source_url must be {SOURCE_URL.format(id=sid)!r}, got {row['source_url']!r}")
    if not isinstance(row["node_code"], str) or row["node_code"] not in valid_nodes:
        errors.append(f"unknown node_code {row['node_code']!r} — valid: {sorted(valid_nodes)}")

    caps = row.get("capability_codes", [])
    if not isinstance(caps, list):
        return [*errors, "capability_codes must be a list"]
    errors += [
        f"unknown capability_code {cap!r} — valid: {sorted(valid_caps)}"
        for cap in caps
        if not isinstance(cap, str) or cap not in valid_caps
    ]
    if len(set(map(str, caps))) != len(caps):
        errors.append(f"duplicate capability_codes {caps}")
    return errors


def _validate(rows: list, valid_nodes: set[str], valid_caps: set[str]) -> None:
    errors: list[str] = []
    seen: set[int] = set()
    for i, row in enumerate(rows):
        sid = row.get("id") if isinstance(row, dict) else None
        errors += [f"Row {i} (id={sid}): {e}" for e in _row_errors(row, valid_nodes, valid_caps)]
        if isinstance(sid, int):
            if sid in seen:
                errors.append(f"Row {i} (id={sid}): duplicate id")
            seen.add(sid)

    if errors:
        msg = "\n".join(["Validation failed — aborting, nothing written:", *errors])
        raise SystemExit(msg)


def _embed_services(rows: list[dict]) -> list[list[float]] | list[None]:
    if not embeddings.enabled():
        return [None] * len(rows)
    try:
        return embeddings.embed_documents([(r["title"], r["description"]) for r in rows])
    except Exception:
        logger.warning(
            "Embedding service failed; services loaded without embeddings",
            exc_info=True,
            extra={"event": "embedding_failed", "stage": "ingest"},
        )
        return [None] * len(rows)


def run(path: Path = DEFAULT_SEED) -> tuple[int, int, list[int], int]:
    """Load services from *path* into the database.

    Returns (services_upserted, capability_links_written, ids_unpublished,
    services_embedded).
    Raises SystemExit on any validation error (fail-closed).
    """
    rows = _load_file(path)

    # Use a sync engine; ingestion is a CLI operation, not a hot path.
    engine = sa.create_engine(settings.database_url)

    with engine.begin() as conn:
        valid_nodes = {r[0] for r in conn.execute(sa.text("SELECT code FROM tef_node"))}
        valid_caps = {r[0] for r in conn.execute(sa.text("SELECT code FROM capability"))}

    _validate(rows, valid_nodes, valid_caps)
    vectors = _embed_services(rows)

    services_upserted = 0
    links_written = 0

    with engine.begin() as conn:
        for row, vector in zip(rows, vectors, strict=True):
            conn.execute(
                sa.text("""
                    INSERT INTO service
                        (id, title, owner, node_code, description, source_url, embedding,
                         business_need, kpis, data_provided, repository_url, readme, readme_url)
                    VALUES
                        (:id, :title, :owner, :node_code, :description, :source_url, :embedding,
                         :business_need, :kpis, :data_provided, :repository_url, :readme, :readme_url)
                    ON CONFLICT (id) DO UPDATE SET
                        title       = EXCLUDED.title,
                        owner       = EXCLUDED.owner,
                        node_code   = EXCLUDED.node_code,
                        description = EXCLUDED.description,
                        source_url  = EXCLUDED.source_url,
                        embedding   = EXCLUDED.embedding,
                        business_need  = EXCLUDED.business_need,
                        kpis           = EXCLUDED.kpis,
                        data_provided  = EXCLUDED.data_provided,
                        repository_url = EXCLUDED.repository_url,
                        readme         = EXCLUDED.readme,
                        readme_url     = EXCLUDED.readme_url,
                        is_published = TRUE,
                        updated_at  = now()
                """),
                {
                    "id": row["id"],
                    "title": row["title"],
                    "owner": row.get("owner"),
                    "node_code": row["node_code"],
                    "description": row["description"],
                    "source_url": row["source_url"],
                    "embedding": vector,
                    "business_need": row.get("business_need"),
                    "kpis": row.get("kpis", []),
                    "data_provided": row.get("data_provided", []),
                    "repository_url": row.get("repository_url"),
                    "readme": row.get("readme"),
                    "readme_url": row.get("readme_url"),
                },
            )
            services_upserted += 1

            # Replace capability links atomically for this service
            conn.execute(
                sa.text("DELETE FROM service_capability WHERE service_id = :sid"),
                {"sid": row["id"]},
            )
            for cap in row.get("capability_codes", []):
                conn.execute(
                    sa.text("INSERT INTO service_capability (service_id, capability_code) VALUES (:sid, :cap)"),
                    {"sid": row["id"], "cap": cap},
                )
                links_written += 1

        unpublished = sorted(
            conn.execute(
                sa.text("""
                    UPDATE service SET is_published = FALSE, updated_at = now()
                    WHERE is_published AND NOT (id = ANY(:ids))
                    RETURNING id
                """),
                {"ids": [row["id"] for row in rows]},
            ).scalars()
        )

    return services_upserted, links_written, unpublished, sum(v is not None for v in vectors)


def main() -> None:
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_SEED
    if not path.exists():
        raise SystemExit(f"ERROR: seed file not found: {path}")

    services, links, unpublished, embedded = run(path)
    print(
        f"Ingested {services} service(s), {links} capability link(s), {embedded} embedding(s); "
        f"unpublished {len(unpublished)} removed service(s)" + (f": {unpublished}." if unpublished else ".")
    )


if __name__ == "__main__":
    main()
