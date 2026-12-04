"""Lazy synchronous SQLAlchemy engine — the application's only database engine.

Used by retrieval, reasoning and all routers. settings.database_url is a plain
postgresql:// URL, which SQLAlchemy 2.1+ connects through psycopg (v3).

The engine is a lazily created, cached singleton shared by all sync callers.
"""

from __future__ import annotations

import functools

import sqlalchemy as sa

from app.config import settings


@functools.cache
def get_sync_engine() -> sa.Engine:
    return sa.create_engine(settings.database_url)
