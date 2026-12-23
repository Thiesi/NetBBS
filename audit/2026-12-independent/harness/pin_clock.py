"""pytest plugin: run unmodified tests with the wall clock started at AUDIT_PIN_DATE (needs freezegun)."""
import os
import pytest
from freezegun import freeze_time


@pytest.fixture(autouse=True)
def _pinned_clock():
    with freeze_time(os.environ["AUDIT_PIN_DATE"], tick=True, ignore=["asyncio", "aiohttp", "sqlite3"]):
        yield
