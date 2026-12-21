"""Postgres access: a connection pool plus a tiny migration runner.

Why a migration runner: the schema grows milestone by milestone (jobs, gateway, bookings...).
Once real users have data we can't drop the database to change it. Each numbered SQL file in
`migrations/` is applied exactly once per database, in order, and recorded in
`schema_migrations`, so a laptop, CI and a server all end up with the same schema.
"""

import asyncio
import json
from pathlib import Path

import asyncpg

MIGRATIONS_DIR = Path(__file__).resolve().parents[2] / "migrations"

# Arbitrary constant: the key of a Postgres advisory lock so that two processes starting at
# the same time can't apply the same migration twice.
_MIGRATION_LOCK_KEY = 7_220_001


async def _init_connection(conn: asyncpg.Connection) -> None:
    # Let asyncpg send and receive jsonb as Python dicts/lists.
    await conn.set_type_codec("jsonb", encoder=json.dumps, decoder=json.loads, schema="pg_catalog")


async def create_pool(database_url: str) -> asyncpg.Pool:
    return await asyncpg.create_pool(database_url, init=_init_connection, min_size=1, max_size=10)


def _read_migrations(migrations_dir: Path) -> list[tuple[str, str]]:
    """(version, sql) pairs in order, e.g. ("0001_init", "CREATE TABLE ...")."""
    return [(p.stem, p.read_text()) for p in sorted(migrations_dir.glob("*.sql"))]


async def migrate(pool: asyncpg.Pool, migrations_dir: Path = MIGRATIONS_DIR) -> list[str]:
    """Apply pending migrations. Returns the versions applied by this call."""
    migrations = await asyncio.to_thread(_read_migrations, migrations_dir)
    applied_now: list[str] = []
    async with pool.acquire() as conn:
        await conn.execute("SELECT pg_advisory_lock($1)", _MIGRATION_LOCK_KEY)
        try:
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    version     text PRIMARY KEY,
                    applied_at  timestamptz NOT NULL DEFAULT now()
                )
                """
            )
            done = {r["version"] for r in await conn.fetch("SELECT version FROM schema_migrations")}
            for version, sql in migrations:
                if version in done:
                    continue
                # One transaction per file: a broken migration leaves no half-applied schema.
                async with conn.transaction():
                    await conn.execute(sql)
                    await conn.execute(
                        "INSERT INTO schema_migrations (version) VALUES ($1)", version
                    )
                applied_now.append(version)
        finally:
            await conn.execute("SELECT pg_advisory_unlock($1)", _MIGRATION_LOCK_KEY)
    return applied_now
