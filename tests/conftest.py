from __future__ import annotations

from datetime import UTC, datetime

import pytest

from youtrack_mcp.backends import MockBackend
from youtrack_mcp.config import Settings

# The fixture's reference_time. Tests keep the dates as written (no shift to today).
REFERENCE = datetime(2026, 11, 29, 7, 0, tzinfo=UTC)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def settings() -> Settings:
    return Settings(timezone="Asia/Riyadh")


@pytest.fixture
def mock_backend() -> MockBackend:
    return MockBackend(shift_to_now=False)
