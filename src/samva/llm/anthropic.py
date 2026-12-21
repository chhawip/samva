"""ModelProvider backed by the Anthropic Messages API."""

from typing import Any

import anthropic

from samva.llm.provider import ModelResponse, Usage


class AnthropicProvider:
    def __init__(
        self,
        *,
        model: str,
        effort: str = "medium",
        refusal_fallback: bool = True,
        api_key: str | None = None,
        timeout_s: float = 120.0,
    ) -> None:
        # The SDK already retries transient failures (connection errors, 429, 5xx) with
        # backoff, so we don't wrap it in our own retry loop. If it still fails, the error
        # propagates, nothing is written to the run log, and the step can simply be retried.
        self._client = anthropic.AsyncAnthropic(api_key=api_key, timeout=timeout_s, max_retries=2)
        self._model = model
        self._effort = effort
        self._refusal_fallback = refusal_fallback

    async def complete(
        self,
        *,
        system: str,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
        max_tokens: int,
    ) -> ModelResponse:
        extra: dict[str, Any] = {}
        if self._refusal_fallback:
            # On a safety refusal, the API re-runs the request on a fallback model picked by
            # refusal category, inside the same call.
            extra["betas"] = ["server-side-fallback-2026-07-01"]
            extra["fallbacks"] = "default"

        response = await self._client.beta.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            system=system,
            messages=messages,
            tools=tools,
            output_config={"effort": self._effort},
            # Cache the stable prefix (tools + system + earlier turns) between turns.
            cache_control={"type": "ephemeral"},
            **extra,
        )

        u = response.usage
        return ModelResponse(
            content=[b.model_dump(mode="json", exclude_none=True) for b in response.content],
            stop_reason=response.stop_reason or "",
            usage=Usage(
                input_tokens=u.input_tokens,
                output_tokens=u.output_tokens,
                cache_read_input_tokens=u.cache_read_input_tokens or 0,
                cache_creation_input_tokens=u.cache_creation_input_tokens or 0,
            ),
            model=response.model,
            stop_details=(
                response.stop_details.model_dump(mode="json")
                if getattr(response, "stop_details", None)
                else None
            ),
        )
