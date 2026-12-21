"""Channel-independent handling of a user's message: dedupe, access check, run the agent, reply.

Telegram (and later the web UI) only translate between their own format and InboundMessage /
reply text. Everything that matters for correctness lives here, once.
"""

import logging
from dataclasses import dataclass
from uuid import UUID

import asyncpg

from samva.channels.base import InboundMessage
from samva.runtime.events import TERMINAL_STATES, RunState
from samva.runtime.loop import AgentLoop, AgentSpec
from samva.runtime.store import RunStore
from samva.sessions import create_session, get_or_create_user, start_run

log = logging.getLogger(__name__)

WELCOME = (
    "Hi, I'm Samva. Right now I can tell you the time in cities around the world; "
    "event bookings and news are coming.\n\nSend /new to start a fresh conversation."
)


@dataclass(frozen=True)
class Reply:
    text: str
    run_id: UUID | None = None


class ChatService:
    def __init__(
        self, pool: asyncpg.Pool, store: RunStore, loop: AgentLoop, agent: AgentSpec, model: str
    ) -> None:
        self._pool = pool
        self._store = store
        self._loop = loop
        self._agent = agent
        self._model = model

    async def handle(self, msg: InboundMessage) -> Reply | None:
        """Returns the reply to send, or None if this message was already handled."""
        if not await self._is_allowed(msg):
            return Reply(
                "Samva is invite-only for now. "
                f"Ask the owner to add your Telegram id: {msg.user_external_id}"
            )

        # 1. Record the message before doing anything (at-least-once delivery → dedupe here).
        existing_run = await self._claim_inbox(msg)
        if existing_run is not None:
            run, _ = await self._store.load(existing_run)
            if run.state in TERMINAL_STATES:
                return None  # a redelivery of a message we already answered
            log.info("redelivered message %s: resuming run %s", msg.message_key, run.id)
            return await self._finish(existing_run)

        user_id = await get_or_create_user(
            self._pool,
            channel=msg.channel,
            external_id=msg.user_external_id,
            display_name=msg.display_name,
        )
        text = msg.text.strip()
        if text in ("/start", "/new"):
            await create_session(self._pool, user_id=user_id, channel=msg.channel)
            return Reply(WELCOME if text == "/start" else "Started a new conversation.")

        session_id = await self._current_session(user_id, msg.channel)
        run_id = await start_run(
            self._pool,
            self._store,
            session_id=session_id,
            user_id=user_id,
            agent=self._agent.name,
            text=text,
            model=self._model,
            limits=self._agent.limits,
        )
        await self._pool.execute(
            "UPDATE channel_inbox SET run_id = $3 WHERE channel = $1 AND message_key = $2",
            msg.channel,
            msg.message_key,
            run_id,
        )
        return await self._finish(run_id)

    async def _finish(self, run_id: UUID) -> Reply:
        try:
            run = await self._loop.run_to_completion(run_id)
        except Exception:
            # e.g. the model API is down even after the SDK's retries. Nothing bad was written:
            # the run stays RUNNING and can be resumed (`samva resume <run_id>`).
            log.exception("run %s failed with an exception", run_id)
            return Reply("Sorry, something went wrong on my side. Please try again.", run_id)
        _, events = await self._store.load(run_id)
        last = events[-1].payload
        if run.state == RunState.COMPLETED:
            return Reply(last.get("answer") or "(no answer)", run_id)
        if run.state == RunState.FAILED and last.get("reason") == "budget_exceeded":
            return Reply("That took too many steps, so I stopped. Try a simpler question?", run_id)
        return Reply("Sorry, I couldn't complete that.", run_id)

    async def _is_allowed(self, msg: InboundMessage) -> bool:
        return bool(
            await self._pool.fetchval(
                "SELECT 1 FROM channel_allowlist WHERE channel = $1 AND external_id = $2",
                msg.channel,
                msg.user_external_id,
            )
        )

    async def _claim_inbox(self, msg: InboundMessage) -> UUID | None:
        """Insert the message into the inbox. Returns the run of an earlier delivery, if any."""
        inserted = await self._pool.fetchval(
            """
            INSERT INTO channel_inbox (channel, message_key) VALUES ($1, $2)
            ON CONFLICT DO NOTHING
            RETURNING 1
            """,
            msg.channel,
            msg.message_key,
        )
        if inserted:
            return None
        return await self._pool.fetchval(
            "SELECT run_id FROM channel_inbox WHERE channel = $1 AND message_key = $2",
            msg.channel,
            msg.message_key,
        )

    async def _current_session(self, user_id: UUID, channel: str) -> UUID:
        session_id = await self._pool.fetchval(
            """
            SELECT id FROM sessions WHERE user_id = $1 AND channel = $2
            ORDER BY created_at DESC LIMIT 1
            """,
            user_id,
            channel,
        )
        return session_id or await create_session(self._pool, user_id=user_id, channel=channel)


async def allow(pool: asyncpg.Pool, channel: str, external_id: str, note: str | None) -> None:
    await pool.execute(
        """
        INSERT INTO channel_allowlist (channel, external_id, note) VALUES ($1, $2, $3)
        ON CONFLICT (channel, external_id) DO UPDATE SET note = EXCLUDED.note
        """,
        channel,
        external_id,
        note,
    )
