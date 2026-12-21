"""Run events: the append-only log that is the source of truth for every run.

A run's current state is never stored on its own; it is derived by reading these events in
order. That is what makes crash recovery simple: reload the log and continue.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EventType(StrEnum):
    RUN_STARTED = "run_started"
    # The model's full response, stored verbatim (text, thinking and tool_use blocks).
    # Replays read it from here; the model is never asked the same question twice.
    MODEL_RESPONDED = "model_responded"
    TOOL_COMPLETED = "tool_completed"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"


class RunState(StrEnum):
    RUNNING = "RUNNING"
    WAITING = "WAITING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


TERMINAL_STATES = frozenset({RunState.COMPLETED, RunState.FAILED, RunState.CANCELLED})


@dataclass(frozen=True)
class RunEvent:
    seq: int
    type: EventType
    payload: dict[str, Any]


def step_id(turn: int, index: int) -> str:
    """Our own id for the index-th tool call in a model turn, e.g. "2.0".

    It is deterministic: the same position in the log always gets the same id. The model's
    `tool_use_id` is not; if a model call is ever repeated it hands out fresh ids. Idempotency
    keys (milestone: idempotency) are derived from run_id + step_id for exactly that reason.
    """
    return f"{turn}.{index}"
