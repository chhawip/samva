"""Users, sessions, and starting a run from a user's message."""

import uuid
from typing import Any
from uuid import UUID

import asyncpg

from samva.runtime.decide import Limits
from samva.runtime.store import RunStore

HISTORY_RUNS = 10  # how many earlier exchanges of a session a new run sees


async def get_or_create_user(
    pool: asyncpg.Pool, *, channel: str, external_id: str, display_name: str
) -> UUID:
    async with pool.acquire() as conn, conn.transaction():
        user_id = await conn.fetchval(
            "SELECT user_id FROM channel_identities WHERE channel = $1 AND external_id = $2",
            channel,
            external_id,
        )
        if user_id:
            return user_id
        user_id = uuid.uuid4()
        await conn.execute(
            "INSERT INTO users (id, display_name) VALUES ($1, $2)", user_id, display_name
        )
        await conn.execute(
            "INSERT INTO channel_identities (channel, external_id, user_id) VALUES ($1, $2, $3)",
            channel,
            external_id,
            user_id,
        )
        return user_id


async def create_session(pool: asyncpg.Pool, *, user_id: UUID, channel: str) -> UUID:
    session_id = uuid.uuid4()
    await pool.execute(
        "INSERT INTO sessions (id, user_id, channel) VALUES ($1, $2, $3)",
        session_id,
        user_id,
        channel,
    )
    return session_id


async def session_history(pool: asyncpg.Pool, session_id: UUID) -> list[dict[str, Any]]:
    """Earlier completed exchanges of this session as plain user/assistant text.

    Only the question and the final answer are carried over, not the tool calls, which keeps
    context small. (Smarter memory comes later.)
    """
    rows = await pool.fetch(
        """
        SELECT s.payload->>'input' AS input, c.payload->>'answer' AS answer
          FROM runs r
          JOIN run_events s ON s.run_id = r.id AND s.seq = 1
          JOIN run_events c ON c.run_id = r.id AND c.type = 'run_completed'
         WHERE r.session_id = $1 AND r.state = 'COMPLETED'
         ORDER BY r.created_at DESC
         LIMIT $2
        """,
        session_id,
        HISTORY_RUNS,
    )
    history: list[dict[str, Any]] = []
    for r in reversed(rows):
        history.append({"role": "user", "content": r["input"]})
        history.append({"role": "assistant", "content": r["answer"] or "(no answer)"})
    return history


async def start_run(
    pool: asyncpg.Pool,
    store: RunStore,
    *,
    session_id: UUID,
    user_id: UUID,
    agent: str,
    text: str,
    model: str,
    limits: Limits,
) -> UUID:
    history = await session_history(pool, session_id)
    return await store.create(
        session_id=session_id,
        user_id=user_id,
        agent=agent,
        started={
            "input": text,
            # Frozen into the log so a replay of this run always sees the same context.
            "history": history,
            "agent": agent,
            "model": model,
            "limits": {"max_turns": limits.max_turns, "max_total_tokens": limits.max_total_tokens},
        },
    )
