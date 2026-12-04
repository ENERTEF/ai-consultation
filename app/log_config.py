"""Logging setup: readable text in development, one JSON object per line in production (OPS-02).

Log calls add structured fields through `extra`, e.g.
`logger.warning("...", extra={"event": "llm_degraded"})`. The JSON formatter
writes every such field next to ts, level, logger and msg, so log
aggregation can filter and alert on `event`. Never put prompts, LLM reply
bodies, tokens or credentials in a log record (AGENTS.md invariant 7).
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime

_RECORD_ATTRS = set(vars(logging.makeLogRecord({}))) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        entry = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        entry.update({k: v for k, v in vars(record).items() if k not in _RECORD_ATTRS})
        if record.exc_info:
            entry["exc"] = self.formatException(record.exc_info)
        return json.dumps(entry, default=str, ensure_ascii=False)


def configure_logging(fmt: str) -> None:
    """Send app and uvicorn logs to stderr through one handler: JSON when *fmt* is "json", else text."""
    handler = logging.StreamHandler()
    handler.setFormatter(
        JsonFormatter() if fmt == "json" else logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    )
    root = logging.getLogger()
    root.handlers = [handler]
    root.setLevel(logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)  # else one INFO line per embedding and LLM call
    for name in ("uvicorn", "uvicorn.error", "uvicorn.access"):
        uvicorn_logger = logging.getLogger(name)
        uvicorn_logger.handlers = []
        uvicorn_logger.propagate = True
