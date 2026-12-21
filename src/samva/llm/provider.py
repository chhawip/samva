"""The model interface the runtime depends on. Swapping models or providers = a new class."""

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class Usage:
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
        }


@dataclass(frozen=True)
class ModelResponse:
    # Raw content blocks as plain dicts, exactly as the API returned them. They are stored
    # verbatim in the run log and sent back unchanged on later turns.
    content: list[dict[str, Any]]
    stop_reason: str
    usage: Usage
    model: str
    stop_details: dict[str, Any] | None = field(default=None)


class ModelProvider(Protocol):
    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
    ) -> ModelResponse: ...
