"""Table tests for the run state machine (pure functions, no I/O)."""

import json

import pytest

from samva.runtime.decide import (
    CallModel,
    CallTool,
    Complete,
    Fail,
    Limits,
    RunFinished,
    build_messages,
    next_action,
)
from samva.runtime.events import EventType, RunEvent

LIMITS = Limits(max_turns=3, max_total_tokens=10_000)


class Log:
    """Builds an event log the way the loop would."""

    def __init__(self, text: str = "hi", history: list | None = None) -> None:
        self.events: list[RunEvent] = []
        self._add(EventType.RUN_STARTED, {"input": text, "history": history or []})

    def _add(self, type: EventType, payload: dict) -> "Log":
        self.events.append(RunEvent(len(self.events) + 1, type, payload))
        return self

    def model(self, turn, content, stop, tokens=(100, 20), stop_details=None) -> "Log":
        return self._add(
            EventType.MODEL_RESPONDED,
            {
                "turn": turn,
                "content": content,
                "stop_reason": stop,
                "stop_details": stop_details,
                "usage": {"input_tokens": tokens[0], "output_tokens": tokens[1]},
            },
        )

    def tool_done(self, turn, index, tool_use_id, ok=True, content="{}", code=None) -> "Log":
        return self._add(
            EventType.TOOL_COMPLETED,
            {
                "turn": turn,
                "step_id": f"{turn}.{index}",
                "tool_use_id": tool_use_id,
                "name": "t",
                "ok": ok,
                "content": content,
                "error_code": code,
            },
        )

    def completed(self) -> "Log":
        return self._add(EventType.RUN_COMPLETED, {"answer": "x"})


def tool_use(id, name="get_time", input=None):
    return {"type": "tool_use", "id": id, "name": name, "input": input or {"city": "Tokyo"}}


def text(t):
    return {"type": "text", "text": t}


# ---- next_action ---------------------------------------------------------------------------


def test_fresh_run_calls_the_model():
    assert next_action(Log().events, LIMITS) == CallModel(turn=1)


def test_tool_request_runs_the_first_pending_tool():
    log = Log().model(1, [text("let me check"), tool_use("a")], "tool_use")
    assert next_action(log.events, LIMITS) == CallTool(1, "1.0", "a", "get_time", {"city": "Tokyo"})


def test_parallel_tools_run_one_at_a_time_in_order():
    log = Log().model(1, [tool_use("a"), tool_use("b", input={"city": "Delhi"})], "tool_use")
    log.tool_done(1, 0, "a")
    assert next_action(log.events, LIMITS) == CallTool(1, "1.1", "b", "get_time", {"city": "Delhi"})


def test_all_tools_done_calls_the_model_again():
    log = Log().model(1, [tool_use("a"), tool_use("b")], "tool_use")
    log.tool_done(1, 0, "a").tool_done(1, 1, "b")
    assert next_action(log.events, LIMITS) == CallModel(turn=2)


def test_end_turn_completes_with_the_text():
    log = Log().model(1, [{"type": "thinking", "thinking": ""}, text("It's 9pm.")], "end_turn")
    assert next_action(log.events, LIMITS) == Complete("It's 9pm.")


@pytest.mark.parametrize(
    ("stop", "details", "expected"),
    [
        ("refusal", {"category": "cyber"}, Fail("refusal", "cyber")),
        ("max_tokens", None, Fail("max_tokens", "the model's reply hit the max_tokens limit")),
        ("something_new", None, Fail("unexpected_stop_reason", "something_new")),
    ],
)
def test_bad_stop_reasons_fail_the_run(stop, details, expected):
    log = Log().model(1, [], stop, stop_details=details)
    assert next_action(log.events, LIMITS) == expected


def test_max_turns_fails_instead_of_calling_the_model():
    log = Log()
    for turn in (1, 2, 3):
        log.model(turn, [tool_use(f"t{turn}")], "tool_use").tool_done(turn, 0, f"t{turn}")
    assert next_action(log.events, LIMITS) == Fail("budget_exceeded", "max_turns=3")


def test_token_budget_fails_instead_of_calling_the_model():
    log = Log().model(1, [tool_use("a")], "tool_use", tokens=(9_000, 1_000)).tool_done(1, 0, "a")
    assert next_action(log.events, LIMITS) == Fail("budget_exceeded", "max_total_tokens=10000")


def test_finished_run_has_no_next_action():
    log = Log().model(1, [text("done")], "end_turn").completed()
    with pytest.raises(RunFinished):
        next_action(log.events, LIMITS)


# ---- build_messages ------------------------------------------------------------------------


def test_messages_replay_history_input_and_verbatim_content():
    history = [{"role": "user", "content": "earlier"}, {"role": "assistant", "content": "ok"}]
    thinking = {"type": "thinking", "thinking": "", "signature": "sig123"}
    log = Log("time in Tokyo?", history).model(1, [thinking, tool_use("a")], "tool_use")
    log.tool_done(1, 0, "a", content='{"local_time": "21:00"}')

    msgs = build_messages(log.events)

    assert msgs[:2] == history
    assert msgs[2] == {"role": "user", "content": "time in Tokyo?"}
    # Assistant content goes back unchanged, thinking block and signature included.
    assert msgs[3] == {"role": "assistant", "content": [thinking, tool_use("a")]}
    assert msgs[4] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "a", "content": '{"local_time": "21:00"}'}
        ],
    }


def test_all_results_of_a_turn_go_in_one_user_message():
    log = Log().model(1, [tool_use("a"), tool_use("b")], "tool_use")
    log.tool_done(1, 0, "a").tool_done(1, 1, "b")
    last = build_messages(log.events)[-1]
    assert last["role"] == "user"
    assert [b["tool_use_id"] for b in last["content"]] == ["a", "b"]


def test_errors_are_sent_as_structured_is_error_results():
    log = Log().model(1, [tool_use("a")], "tool_use")
    log.tool_done(1, 0, "a", ok=False, content="unknown city 'Atlantis'", code="not_found")
    block = build_messages(log.events)[-1]["content"][0]
    assert block["is_error"] is True
    assert json.loads(block["content"]) == {
        "error": "not_found",
        "message": "unknown city 'Atlantis'",
    }
