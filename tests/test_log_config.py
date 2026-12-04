"""Structured logging (OPS-02). No DB needed."""

from __future__ import annotations

import json
import logging
import sys

from app.log_config import JsonFormatter


def test_json_formatter_writes_one_object_with_extra_fields() -> None:
    logger = logging.getLogger("app.test")
    try:
        raise ValueError("boom")  # noqa: TRY301 — need a real exc_info
    except ValueError:
        record = logger.makeRecord(
            "app.test",
            logging.WARNING,
            __file__,
            1,
            "Embedding failed for %s",
            ("x",),
            exc_info=sys.exc_info(),
            extra={"event": "embedding_failed", "stage": "retrieval"},
        )

    line = JsonFormatter().format(record)

    entry = json.loads(line)
    assert "\n" not in line  # one line per record, even with a traceback
    assert entry["level"] == "WARNING"
    assert entry["logger"] == "app.test"
    assert entry["msg"] == "Embedding failed for x"
    assert entry["event"] == "embedding_failed"
    assert entry["stage"] == "retrieval"
    assert "ValueError: boom" in entry["exc"]
    assert not {"args", "levelno", "pathname"} & set(entry)  # standard record attributes stay out
