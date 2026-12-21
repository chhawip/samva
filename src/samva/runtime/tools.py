"""Tools: what an agent can call, and how a call turns into a structured result.

In this first step tools run in-process. The next step puts the MCP gateway in front of them,
behind the same `ToolRegistry.execute` call, so the agent loop won't change.
"""

import asyncio
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any
from uuid import UUID

import jsonschema


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    input_schema: dict[str, Any]
    # strict=True makes the API guarantee arguments match the schema. It requires
    # "additionalProperties": false in the schema.
    strict: bool = False

    def to_api(self) -> dict[str, Any]:
        tool: dict[str, Any] = {
            "name": self.name,
            "description": self.description,
            "input_schema": self.input_schema,
        }
        if self.strict:
            tool["strict"] = True
        return tool


@dataclass(frozen=True)
class ToolContext:
    run_id: UUID
    user_id: UUID
    step_id: str


@dataclass(frozen=True)
class Ok:
    data: Any


@dataclass(frozen=True)
class Err:
    code: str  # unknown_tool | invalid_arguments | not_found | timeout | internal | ...
    message: str
    retryable: bool = False


ToolResult = Ok | Err
ToolFn = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass
class ToolRegistry:
    timeout_s: float = 20.0
    # Results are trimmed BEFORE they are written to the log. We never shrink old results
    # later, because the model must be sent earlier turns unchanged.
    max_result_chars: int = 8_000
    _tools: dict[str, tuple[ToolSpec, ToolFn]] = field(default_factory=dict)

    def register(self, spec: ToolSpec, fn: ToolFn) -> None:
        self._tools[spec.name] = (spec, fn)

    def specs(self) -> list[ToolSpec]:
        return [spec for spec, _ in self._tools.values()]

    async def execute(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        if name not in self._tools:
            return Err("unknown_tool", f"no tool named {name!r}")
        spec, fn = self._tools[name]
        try:
            jsonschema.validate(args, spec.input_schema)
        except jsonschema.ValidationError as e:
            return Err("invalid_arguments", e.message)
        try:
            return await asyncio.wait_for(fn(args, ctx), timeout=self.timeout_s)
        except TimeoutError:
            return Err("timeout", f"{name} took longer than {self.timeout_s}s", retryable=True)
        except Exception as e:  # a buggy tool must not crash the run
            return Err("internal", f"{type(e).__name__}: {e}")

    def render(self, result: ToolResult) -> str:
        """The text the model will see for a result, trimmed to the size cap."""
        text = (
            json.dumps(result.data, ensure_ascii=False, default=str)
            if isinstance(result, Ok)
            else result.message
        )
        if len(text) > self.max_result_chars:
            text = text[: self.max_result_chars] + " …[truncated]"
        return text
