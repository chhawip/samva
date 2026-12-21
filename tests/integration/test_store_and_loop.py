"""The two claims the runtime rests on:

1. Two writers can never both advance the same run (optimistic concurrency).
2. A run survives a crash: a brand-new loop resumes it without repeating model calls.
"""

import asyncio

import pytest

from samva.agents.demo import build_demo_agent
from samva.llm.fake import ScriptedProvider, text_response, tool_response
from samva.runtime.events import EventType, RunState
from samva.runtime.loop import AgentLoop, StepOutcome
from samva.runtime.store import ConcurrencyConflict, RunStore
from samva.sessions import create_session, get_or_create_user, start_run


async def new_run(pool, text="what time is it in Tokyo?"):
    store = RunStore(pool)
    user = await get_or_create_user(pool, channel="test", external_id="u1", display_name="T")
    session = await create_session(pool, user_id=user, channel="test")
    run_id = await start_run(
        pool,
        store,
        session_id=session,
        user_id=user,
        agent="demo",
        text=text,
        model="fake",
        limits=build_demo_agent().limits,
    )
    return store, run_id, session


async def test_append_then_load_round_trips(pool):
    store, run_id, _ = await new_run(pool)
    v = await store.append(
        run_id,
        expected_version=1,
        type=EventType.RUN_COMPLETED,
        payload={"answer": "hi"},
        new_state=RunState.COMPLETED,
    )
    run, events = await store.load(run_id)
    assert v == 2 and run.version == 2 and run.state == RunState.COMPLETED
    assert [e.type for e in events] == [EventType.RUN_STARTED, EventType.RUN_COMPLETED]


async def test_stale_version_is_rejected(pool):
    store, run_id, _ = await new_run(pool)
    await store.append(run_id, expected_version=1, type=EventType.RUN_COMPLETED, payload={})
    with pytest.raises(ConcurrencyConflict):
        await store.append(run_id, expected_version=1, type=EventType.RUN_FAILED, payload={})


async def test_concurrent_appenders_exactly_one_wins(pool):
    store, run_id, _ = await new_run(pool)

    async def writer(n: int):
        return await store.append(
            run_id, expected_version=1, type=EventType.RUN_FAILED, payload={"writer": n}
        )

    results = await asyncio.gather(*(writer(n) for n in range(10)), return_exceptions=True)
    winners = [r for r in results if not isinstance(r, Exception)]
    conflicts = [r for r in results if isinstance(r, ConcurrencyConflict)]
    assert len(winners) == 1 and len(conflicts) == 9
    _, events = await store.load(run_id)
    assert len(events) == 2  # run_started + the single winner


async def test_full_run_with_a_tool_call(pool):
    store, run_id, _ = await new_run(pool)
    provider = ScriptedProvider(
        tool_response(("get_time", {"city": "Tokyo"})),
        text_response("It's evening in Tokyo."),
    )
    loop = AgentLoop(store, provider, {"demo": build_demo_agent()})

    run = await loop.run_to_completion(run_id)

    assert run.state == RunState.COMPLETED
    _, events = await store.load(run_id)
    assert [e.type for e in events] == [
        EventType.RUN_STARTED,
        EventType.MODEL_RESPONDED,
        EventType.TOOL_COMPLETED,
        EventType.MODEL_RESPONDED,
        EventType.RUN_COMPLETED,
    ]
    assert events[2].payload["ok"] is True and "Asia/Tokyo" in events[2].payload["content"]
    assert run.input_tokens == 200 and run.output_tokens == 40


async def test_unknown_city_goes_back_to_the_model_as_an_error(pool):
    store, run_id, _ = await new_run(pool, "time in Atlantis?")
    provider = ScriptedProvider(
        tool_response(("get_time", {"city": "Atlantis"})),
        text_response("I don't know Atlantis."),
    )
    await AgentLoop(store, provider, {"demo": build_demo_agent()}).run_to_completion(run_id)

    second_call_last_msg = provider.calls[1][-1]
    block = second_call_last_msg["content"][0]
    assert block["is_error"] is True and "not_found" in block["content"]


async def test_crash_and_resume_does_not_repeat_model_calls(pool):
    store, run_id, _ = await new_run(pool)
    first = ScriptedProvider(tool_response(("get_time", {"city": "Tokyo"})))
    loop1 = AgentLoop(store, first, {"demo": build_demo_agent()})

    # Two steps happen (model call + tool call), then the process "dies".
    assert await loop1.step(run_id) == StepOutcome.CONTINUE
    assert await loop1.step(run_id) == StepOutcome.CONTINUE
    del loop1

    # A completely new loop with a provider that only knows the FINAL answer. If the resumed
    # run asked the model for turn 1 again, this provider would return the wrong thing.
    second = ScriptedProvider(text_response("It's evening in Tokyo."))
    run = await AgentLoop(store, second, {"demo": build_demo_agent()}).resume(run_id)

    assert run.state == RunState.COMPLETED
    assert len(second.calls) == 1  # only the turn that hadn't happened yet
    # ...and that call carried the recorded tool result from before the crash.
    assert second.calls[0][-1]["content"][0]["type"] == "tool_result"


async def test_a_finished_run_is_not_advanced_again(pool):
    store, run_id, _ = await new_run(pool)
    provider = ScriptedProvider(text_response("hi"))
    loop = AgentLoop(store, provider, {"demo": build_demo_agent()})
    await loop.run_to_completion(run_id)
    assert await loop.step(run_id) == StepOutcome.DONE
    assert len(provider.calls) == 1


async def test_next_run_in_session_sees_earlier_exchange(pool):
    store, run_id, session = await new_run(pool, "my name is Chhawi")
    await AgentLoop(
        store, ScriptedProvider(text_response("Hi Chhawi!")), {"demo": build_demo_agent()}
    ).run_to_completion(run_id)

    run, _ = await store.load(run_id)
    run2 = await start_run(
        pool,
        store,
        session_id=session,
        user_id=run.user_id,
        agent="demo",
        text="what's my name?",
        model="fake",
        limits=build_demo_agent().limits,
    )
    _, events = await store.load(run2)
    assert events[0].payload["history"] == [
        {"role": "user", "content": "my name is Chhawi"},
        {"role": "assistant", "content": "Hi Chhawi!"},
    ]
