"""What every channel (Telegram, CLI, web later) hands to Samva, and what Samva hands back."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class InboundMessage:
    channel: str  # "telegram"
    message_key: str  # unique per channel, used for de-duplication (Telegram: update_id)
    user_external_id: str  # who sent it (Telegram: user id)
    chat_id: str  # where to reply (Telegram: chat id)
    display_name: str
    text: str


class Channel(Protocol):
    name: str

    async def send(self, chat_id: str, text: str) -> None: ...

    # Added with approvals: ask_decision(chat_id, prompt, options, deadline) -> decision_id
