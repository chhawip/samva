"""Postgres-backed run store: the event log plus the `runs` summary row.

The one rule that keeps runs safe: **an event is appended only if the run's version is still
the one the caller last saw.** If two processes ever try to advance the same run at once,
exactly one write lands and the other gets ConcurrencyConflict.
"""

import uuid
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import asyncpg

from samva.runtime.events import EventType, RunEvent, RunState


class ConcurrencyConflict(Exception):
    """Someone else advanced this run since we loaded it. Reload and decide again."""


class RunNotFound(Exception):
    pass


@dataclass(frozen=True)
class Run:
    id: UUID
    session_id: UUID
    user_id: UUID
    agent: str
    state: RunState
    version: int
    input_tokens: int
    output_tokens: int


class RunStore:
    def __init__(self, pool: asyncpg.Pool) -> None:
        self._pool = pool

    async def create(
        self, *, session_id: UUID, user_id: UUID, agent: str, started: dict[str, Any]
    ) -> UUID:
        """Create a run whose log starts with run_started (version 1)."""
        run_id = uuid.uuid4()
        async with self._pool.acquire() as conn, conn.transaction():
            await conn.execute(
                """
                INSERT INTO runs (id, session_id, user_id, agent, state, version)
                VALUES ($1, $2, $3, $4, 'RUNNING', 1)
                """,
                run_id,
                session_id,
                user_id,
                agent,
            )
            await conn.execute(
                "INSERT INTO run_events (run_id, seq, type, payload) VALUES ($1, 1, $2, $3)",
                run_id,
                EventType.RUN_STARTED.value,
                started,
            )
        return run_id

    async def load(self, run_id: UUID) -> tuple[Run, list[RunEvent]]:
        async with self._pool.acquire() as conn, conn.transaction(isolation="repeatable_read"):
            # One snapshot for both reads, so the row and the log always agree.
            row = await conn.fetchrow("SELECT * FROM runs WHERE id = $1", run_id)
            if row is None:
                raise RunNotFound(run_id)
            rows = await conn.fetch(
                "SELECT seq, type, payload FROM run_events WHERE run_id = $1 ORDER BY seq",
                run_id,
            )
        run = Run(
            id=row["id"],
            session_id=row["session_id"],
            user_id=row["user_id"],
            agent=row["agent"],
            state=RunState(row["state"]),
            version=row["version"],
            input_tokens=row["input_tokens"],
            output_tokens=row["output_tokens"],
        )
        return run, [RunEvent(r["seq"], EventType(r["type"]), r["payload"]) for r in rows]

    async def append(
        self,
        run_id: UUID,
        *,
        expected_version: int,
        type: EventType,
        payload: dict[str, Any],
        new_state: RunState | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
    ) -> int:
        """Append one event if the run is still at `expected_version`. Returns the new version."""
        async with self._pool.acquire() as conn, conn.transaction():
            # The UPDATE takes the row lock. A concurrent appender blocks here until we commit,
            # then re-checks `version = expected` against the committed row, matches nothing,
            # and gets ConcurrencyConflict.
            new_version = await conn.fetchval(
                """
                UPDATE runs
                   SET version       = version + 1,
                       state         = COALESCE($3, state),
                       input_tokens  = input_tokens + $4,
                       output_tokens = output_tokens + $5,
                       updated_at    = now()
                 WHERE id = $1 AND version = $2
             RETURNING version
                """,
                run_id,
                expected_version,
                new_state.value if new_state else None,
                input_tokens,
                output_tokens,
            )
            if new_version is None:
                raise ConcurrencyConflict(
                    f"run {run_id} is no longer at version {expected_version}"
                )
            await conn.execute(
                "INSERT INTO run_events (run_id, seq, type, payload) VALUES ($1, $2, $3, $4)",
                run_id,
                new_version,
                type.value,
                payload,
            )
        return new_version
