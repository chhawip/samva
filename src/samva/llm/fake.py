"""A scripted ModelProvider for tests: returns canned responses and records every call."""

import itertools
from typing import Any

from samva.llm.provider import ModelResponse, Usage

_ids = itertools.count(1)


def text_response(text: str, *, input_tokens: int = 100, output_tokens: int = 20) -> ModelResponse:
    return ModelResponse(
        content=[{"type": "text", "text": text}],
        stop_reason="end_turn",
        usage=Usage(input_tokens, output_tokens),
        model="fake",
    )


def tool_response(
    *calls: tuple[str, dict[str, Any]], input_tokens: int = 100, output_tokens: int = 20
) -> ModelResponse:
    """A response asking for one or more tool calls, e.g. tool_response(("get_time", {...}))."""
    return ModelResponse(
        content=[
            {"type": "tool_use", "id": f"toolu_fake_{next(_ids)}", "name": name, "input": args}
            for name, args in calls
        ],
        stop_reason="tool_use",
        usage=Usage(input_tokens, output_tokens),
        model="fake",
    )


def stop_response(stop_reason: str, stop_details: dict | None = None) -> ModelResponse:
    return ModelResponse(
        content=[],
        stop_reason=stop_reason,
        usage=Usage(100, 0),
        model="fake",
        stop_details=stop_details,
    )


class ScriptedProvider:
    def __init__(self, *responses: ModelResponse) -> None:
        self._responses = list(responses)
        self.calls: list[list[dict[str, Any]]] = []  # the messages sent on each call

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
    ) -> ModelResponse:
        self.calls.append(messages)
        if not self._responses:
            raise AssertionError("ScriptedProvider ran out of responses (unexpected model call)")
        return self._responses.pop(0)
