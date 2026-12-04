#!/bin/bash
set -e

echo "[entrypoint] Waiting for Postgres..."
python - << 'PYEOF'
import os, sys, time
import sqlalchemy as sa

url = os.environ["DATABASE_URL"]
engine = sa.create_engine(url)
timeout = 60
for i in range(timeout):
    try:
        with engine.connect() as conn:
            conn.execute(sa.text("SELECT 1"))
        print(f"[entrypoint] Postgres ready after {i + 1}s.")
        sys.exit(0)
    except Exception as exc:
        if i == timeout - 1:
            print(
                f"[entrypoint] ERROR: Postgres not ready after {timeout}s: {exc}",
                file=sys.stderr,
            )
            sys.exit(1)
        print(f"[entrypoint] Waiting for Postgres... ({i + 1}/{timeout})")
        time.sleep(1)
PYEOF

echo "[entrypoint] Running migrations..."
alembic upgrade head

if [ -f data/services.json ]; then
    echo "[entrypoint] Ingesting catalogue..."
    python -m app.ingest
else
    # The catalogue is generated, not in git: see docs/ingestion.md.
    echo "[entrypoint] WARNING: data/services.json not found; starting with an empty catalogue." >&2
    echo "[entrypoint] Generate it with: python -m app.catalogue_fetch corpus && python -m app.catalogue_sync corpus" >&2
fi

echo "[entrypoint] Starting application..."
exec uvicorn app.main:app --host 0.0.0.0 --port 8000
