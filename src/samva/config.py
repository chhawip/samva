"""Settings, read from environment variables (and a local .env file in development)."""

import os
from dataclasses import dataclass

from dotenv import load_dotenv


@dataclass(frozen=True)
class Settings:
    database_url: str
    anthropic_api_key: str | None
    model: str
    # Thinking depth on Opus 5.5. Its default is "medium"; we set it explicitly so a model
    # upgrade can't silently change cost and latency.
    effort: str
    # On a safety refusal, let the API re-run the request on a fallback model (beta feature).
    refusal_fallback: bool
    telegram_bot_token: str | None


def load_settings() -> Settings:
    load_dotenv()  # no-op if there's no .env; real environment variables win
    return Settings(
        database_url=os.environ.get(
            "DATABASE_URL", "postgresql://samva:samva@localhost:5432/samva"
        ),
        anthropic_api_key=os.environ.get("ANTHROPIC_API_KEY") or None,
        model=os.environ.get("SAMVA_MODEL", "claude-opus-5-5"),
        effort=os.environ.get("SAMVA_EFFORT", "medium"),
        refusal_fallback=os.environ.get("SAMVA_REFUSAL_FALLBACK", "true").lower() == "true",
        telegram_bot_token=os.environ.get("TELEGRAM_BOT_TOKEN") or None,
    )
