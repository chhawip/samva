"""The run state machine, written as pure functions over the event log.

`next_action(events)` answers "what is the single next thing this run should do?" using only
the log: no database, no network, no clock. Because of that:
  * resuming after a crash needs no special code: load the log, call next_action;
  * every branch is a plain table-driven unit test.

`build_messages(events)` rebuilds the exact Messages API conversation from the log. It only
ever appends, which matters: current Claude models check that earlier turns (including
thinking blocks) are sent back unchanged.
"""

import json
from dataclasses import dataclass
from typing import Any

from samva.runtime.events import EventType, RunEvent, step_id


@dataclass(frozen=True)
class Limits:
    max_turns: int = 10  # model calls per run
    max_total_tokens: int = 200_000  # input + output, summed over the run


@dataclass(frozen=True)
class CallModel:
    turn: int


@dataclass(frozen=True)
class CallTool:
    turn: int
    step_id: str
    tool_use_id: str
    name: str
    args: dict[str, Any]


@dataclass(frozen=True)
class Complete:
    answer: str


@dataclass(frozen=True)
class Fail:
    reason: str  # machine-readable: budget_exceeded | refusal | max_tokens | ...
    detail: str = ""


Action = CallModel | CallTool | Complete | Fail


class RunFinished(Exception):
    """next_action was asked about a run whose log already ends in a terminal event."""


def tool_use_blocks(content: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [b for b in content if b.get("type") == "tool_use"]


def final_text(content: list[dict[str, Any]]) -> str:
    return "\n".join(b["text"] for b in content if b.get("type") == "text").strip()


def next_action(events: list[RunEvent], limits: Limits) -> Action:
    if not events or events[0].type != EventType.RUN_STARTED:
        raise ValueError("a run's log must start with run_started")
    if events[-1].type in (EventType.RUN_COMPLETED, EventType.RUN_FAILED):
        raise RunFinished()

    model_events = [e for e in events if e.type == EventType.MODEL_RESPONDED]
    if not model_events:
        return _call_model_within_budget(events, limits, turn=1)

    last = model_events[-1].payload
    turn, content, stop = last["turn"], last["content"], last["stop_reason"]

    if stop == "tool_use":
        done = {
            e.payload["step_id"]
            for e in events
            if e.type == EventType.TOOL_COMPLETED and e.payload["turn"] == turn
        }
        for index, block in enumerate(tool_use_blocks(content)):
            sid = step_id(turn, index)
            if sid not in done:
                return CallTool(turn, sid, block["id"], block["name"], block.get("input") or {})
        # Every tool of this turn has a result: hand them all back to the model.
        return _call_model_within_budget(events, limits, turn=turn + 1)

    if stop in ("end_turn", "stop_sequence"):
        return Complete(final_text(content))
    if stop == "pause_turn":  # server-side tool paused mid-turn; continue it
        return _call_model_within_budget(events, limits, turn=turn + 1)
    if stop == "refusal":
        category = (last.get("stop_details") or {}).get("category") or ""
        return Fail("refusal", category)
    if stop == "max_tokens":
        return Fail("max_tokens", "the model's reply hit the max_tokens limit")
    return Fail("unexpected_stop_reason", str(stop))


def _call_model_within_budget(events: list[RunEvent], limits: Limits, turn: int) -> Action:
    turns_used = sum(1 for e in events if e.type == EventType.MODEL_RESPONDED)
    if turns_used >= limits.max_turns:
        return Fail("budget_exceeded", f"max_turns={limits.max_turns}")
    tokens_used = sum(
        e.payload["usage"]["input_tokens"] + e.payload["usage"]["output_tokens"]
        for e in events
        if e.type == EventType.MODEL_RESPONDED
    )
    if tokens_used >= limits.max_total_tokens:
        return Fail("budget_exceeded", f"max_total_tokens={limits.max_total_tokens}")
    return CallModel(turn)


def build_messages(events: list[RunEvent]) -> list[dict[str, Any]]:
    """Rebuild the conversation to send to the model, from the log alone."""
    started = events[0].payload
    # Earlier turns of this session, frozen into run_started when the run began, so that
    # replaying this run always produces the same messages.
    messages: list[dict[str, Any]] = [*started.get("history", [])]
    messages.append({"role": "user", "content": started["input"]})

    results_by_step = {
        e.payload["step_id"]: e.payload for e in events if e.type == EventType.TOOL_COMPLETED
    }
    for e in events:
        if e.type != EventType.MODEL_RESPONDED:
            continue
        turn, content = e.payload["turn"], e.payload["content"]
        messages.append({"role": "assistant", "content": content})
        if e.payload["stop_reason"] != "tool_use":
            continue
        blocks = tool_use_blocks(content)
        results = [results_by_step.get(step_id(turn, i)) for i in range(len(blocks))]
        if any(r is None for r in results):
            break  # this turn's tools are still running; nothing more to send yet
        # All results of one turn go back in ONE user message (splitting them teaches the
        # model to stop making parallel calls).
        messages.append({"role": "user", "content": [_tool_result_block(r) for r in results]})
    return messages


def _tool_result_block(result: dict[str, Any]) -> dict[str, Any]:
    if result["ok"]:
        return {
            "type": "tool_result",
            "tool_use_id": result["tool_use_id"],
            "content": result["content"],
        }
    return {
        "type": "tool_result",
        "tool_use_id": result["tool_use_id"],
        "content": json.dumps({"error": result["error_code"], "message": result["content"]}),
        "is_error": True,
    }
