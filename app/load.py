"""Load the corpus into the database: services from the saved pages, then documents.

Usage:
    python -m app.load CORPUS_DIR              # services published, documents unpublished; prints the review diff
    python -m app.load CORPUS_DIR --approve    # after review: the app may use the documents the run wrote

One command for what were three: ``app.catalogue_sync`` (saved pages to
``data/services.json``), ``app.ingest`` (that file into the database, with
embeddings) and ``app.document_ingest`` (READMEs, linked files and
deliverables as chunks, unpublished). They still run on their own; this
runs them in order, stopping at the first failure. Services come first
because a document's links point at service ids. Needs the corpus written
by ``app.catalogue_fetch``; touches no network beyond the embedding service.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from app import catalogue_sync, document_ingest, ingest
from app.catalogue_sync import SyncError


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("corpus", type=Path, help="folder with sources.csv and the saved files")
    ap.add_argument("--approve", action="store_true", help="approve the documents the last run wrote")
    ap.add_argument("--seed", type=Path, default=ingest.DEFAULT_SEED, help="where the services file is written")
    args = ap.parse_args()
    try:
        if args.approve:
            document_ingest.print_approve(*document_ingest.approve(args.corpus))
            return
        services = catalogue_sync.build_catalogue(args.corpus)
        old = json.loads(args.seed.read_text(encoding="utf-8")) if args.seed.exists() else []
        args.seed.write_text(catalogue_sync.dump(services), encoding="utf-8")
        print(f"Services ({args.seed}): {catalogue_sync.summary(old, services)}")
        count, links, unpublished, embedded = ingest.run(args.seed)
        print(
            f"  loaded {count}, {links} capability link(s), {embedded} embedding(s); "
            f"unpublished removed: {unpublished or 'none'}"
        )
        diff = document_ingest.run(args.corpus)
    except SyncError as exc:
        raise SystemExit(str(exc)) from None
    document_ingest.print_diff(diff)


if __name__ == "__main__":
    main()
