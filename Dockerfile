FROM python:3.12-slim

WORKDIR /app

# Runtime dependencies — keep in sync with pyproject.toml [project.dependencies].
# Installed before copying source so this layer is cached across source changes.
RUN pip install --no-cache-dir \
    "fastapi~=0.165" \
    "uvicorn[standard]~=0.55" \
    "sqlalchemy~=2.1" \
    "alembic~=1.20" \
    "httpx~=0.29" \
    "jinja2~=3.1" \
    "psycopg[binary]~=3.3" \
    "pydantic-settings~=2.16" \
    "python-multipart~=0.0.34" \
    "PyJWT~=2.15" \
    "cryptography~=51.0"

# Copy source and install the package itself (no-deps: deps are already above)
COPY pyproject.toml .
COPY app/ app/
COPY alembic/ alembic/
# Static assets (logo, EU flag) served by FastAPI StaticFiles at /static
COPY alembic.ini .
COPY data/ data/
COPY templates/ templates/

RUN pip install --no-cache-dir --no-deps .

# Non-root user (good hygiene; not a security boundary in this local demo)
RUN useradd --create-home --shell /bin/bash appuser \
    && chown -R appuser:appuser /app

COPY entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh

USER appuser

EXPOSE 8000

ENTRYPOINT ["/entrypoint.sh"]
