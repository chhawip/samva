"""Telegram channel over the plain Bot API (https://core.telegram.org/bots/api), no framework.

How it works: long polling. We call getUpdates with timeout=30; Telegram holds the request open
until a message arrives (or 30 s pass), so replies are near-instant without needing a public URL.
Passing `offset = last update_id + 1` tells Telegram we've received everything before it.
"""

import asyncio
import contextlib
import logging
from collections import defaultdict
from typing import Any

import httpx

from samva.channels.base import InboundMessage
from samva.chat import ChatService

log = logging.getLogger(__name__)

POLL_TIMEOUT_S = 30
MAX_MESSAGE_CHARS = 4096  # Telegram's limit per message


class TelegramError(Exception):
    """A Bot API failure. Deliberately never includes the URL: it contains the bot token."""


class TelegramClient:
    name = "telegram"

    def __init__(self, token: str) -> None:
        self._base = f"https://api.telegram.org/bot{token}/"
        # The read timeout must outlast the long-poll timeout.
        self._http = httpx.AsyncClient(timeout=httpx.Timeout(POLL_TIMEOUT_S + 10, connect=10))

    async def _call(self, method: str, **params: Any) -> Any:
        try:
            resp = await self._http.post(self._base + method, json=params)
            body = resp.json()
        except (httpx.HTTPError, ValueError) as e:
            raise TelegramError(f"{method}: {type(e).__name__}") from None
        if not body.get("ok"):
            raise TelegramError(f"{method}: {body.get('error_code')} {body.get('description')}")
        return body["result"]

    async def get_me(self) -> dict[str, Any]:
        return await self._call("getMe")

    async def get_updates(self, offset: int | None) -> list[dict[str, Any]]:
        return await self._call(
            "getUpdates", offset=offset, timeout=POLL_TIMEOUT_S, allowed_updates=["message"]
        )

    async def send(self, chat_id: str, text: str) -> None:
        for chunk in split_message(text):
            await self._call("sendMessage", chat_id=chat_id, text=chunk)

    async def typing(self, chat_id: str) -> None:
        await self._call("sendChatAction", chat_id=chat_id, action="typing")

    async def aclose(self) -> None:
        await self._http.aclose()


def split_message(text: str, limit: int = MAX_MESSAGE_CHARS) -> list[str]:
    """Split on paragraph/line boundaries where possible, hard-cut otherwise."""
    chunks: list[str] = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut <= 0:
            cut = limit
        chunks.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        chunks.append(text)
    return chunks or [""]


def to_inbound(update: dict[str, Any]) -> InboundMessage | None:
    """Translate a Telegram update into an InboundMessage, or None if we don't handle it."""
    msg = update.get("message")
    if not msg or "text" not in msg or msg.get("chat", {}).get("type") != "private":
        return None  # only private text messages for now (no groups, photos, stickers…)
    sender = msg.get("from") or {}
    return InboundMessage(
        channel="telegram",
        message_key=str(update["update_id"]),
        user_external_id=str(sender.get("id")),
        chat_id=str(msg["chat"]["id"]),
        display_name=sender.get("first_name") or sender.get("username") or "friend",
        text=msg["text"],
    )


class TelegramPoller:
    def __init__(self, client: TelegramClient, chat: ChatService) -> None:
        self._client = client
        self._chat = chat
        # Messages from one chat are handled in order; different chats run concurrently.
        self._chat_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
        self._tasks: set[asyncio.Task] = set()

    async def run_forever(self) -> None:
        offset: int | None = None
        backoff = 1.0
        while True:
            try:
                updates = await self._client.get_updates(offset)
                backoff = 1.0
            except TelegramError as e:
                log.warning("getUpdates failed (%s); retrying in %.0fs", e, backoff)
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60)
                continue
            for update in updates:
                offset = update["update_id"] + 1
                inbound = to_inbound(update)
                if inbound is None:
                    continue
                task = asyncio.create_task(self._handle(inbound))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)

    async def _handle(self, msg: InboundMessage) -> None:
        async with self._chat_locks[msg.chat_id]:
            typing = asyncio.create_task(self._keep_typing(msg.chat_id))
            try:
                reply = await self._chat.handle(msg)
            except Exception:
                log.exception("failed to handle message %s", msg.message_key)
                reply = None
            finally:
                typing.cancel()
            if reply is None:
                return
            try:
                await self._client.send(msg.chat_id, reply.text)
                log.info("replied to %s (run %s)", msg.display_name, reply.run_id)
            except TelegramError as e:
                log.error("sendMessage failed for run %s: %s", reply.run_id, e)

    async def _keep_typing(self, chat_id: str) -> None:
        """Show "typing…" in Telegram while the agent works (the indicator lasts ~5 s)."""
        with contextlib.suppress(TelegramError):
            while True:
                await self._client.typing(chat_id)
                await asyncio.sleep(4)
