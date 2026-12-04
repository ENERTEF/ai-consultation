"""Shared test setup."""

from __future__ import annotations

import pytest

from app import ratelimit


@pytest.fixture(autouse=True)
def _fresh_rate_limits() -> None:
    """Each test starts with empty rate-limit counters, so test order can't trip a limit."""
    for limiter in ratelimit.ALL:
        limiter.reset()
