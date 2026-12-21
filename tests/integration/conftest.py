"""Integration tests run against a real Postgres (docker compose up -d postgres).

They use a separate `samva_test` database, migrated once per session and truncated per test.
If Postgres isn't reachable the tests are skipped, not failed.
"""

import os

import asyncpg
import pytest

from samva.db import create_pool, migrate

ADMIN_URL = os.environ.get(
    "TEST_ADMIN_DATABASE_URL", "postgresql://samva:samva@localhost:5432/samva"
)
TEST_URL = os.environ.get("TEST_DATABASE_URL", "postgresql://samva:samva@localhost:5432/samva_test")


@pytest.fixture(scope="session")
async def pool():
    try:
        admin = await asyncpg.connect(ADMIN_URL, timeout=3)
    except (OSError, asyncpg.PostgresError) as e:
        pytest.skip(f"Postgres not reachable ({e}); run: docker compose up -d postgres")
    exists = await admin.fetchval("SELECT 1 FROM pg_database WHERE datname = 'samva_test'")
    if not exists:
        await admin.execute("CREATE DATABASE samva_test")
    await admin.close()

    p = await create_pool(TEST_URL)
    await migrate(p)
    yield p
    await p.close()


@pytest.fixture(autouse=True)
async def clean(request):
    if "pool" not in request.fixturenames:
        yield
        return
    p = request.getfixturevalue("pool")
    await p.execute(
        "TRUNCATE channel_inbox, channel_allowlist, run_events, runs, sessions, "
        "channel_identities, users RESTART IDENTITY CASCADE"
    )
    yield
