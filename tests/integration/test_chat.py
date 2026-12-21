"""ChatService: invite-only access and at-least-once delivery handled exactly once."""

from samva.agents.demo import build_demo_agent
from samva.channels.base import InboundMessage
from samva.chat import ChatService, allow
from samva.llm.fake import ScriptedProvider, text_response, tool_response
from samva.runtime.loop import AgentLoop
from samva.runtime.store import RunStore


def message(key="100", text="time in Tokyo?", user="42") -> InboundMessage:
    return InboundMessage(
        channel="telegram",
        message_key=key,
        user_external_id=user,
        chat_id=user,
        display_name="Chhawi",
        text=text,
    )


def service(pool, *responses) -> tuple[ChatService, ScriptedProvider]:
    store = RunStore(pool)
    provider = ScriptedProvider(*responses)
    agent = build_demo_agent()
    loop = AgentLoop(store, provider, {"demo": agent})
    return ChatService(pool, store, loop, agent, model="fake"), provider


async def test_unknown_users_are_told_their_id_and_nothing_runs(pool):
    chat, provider = service(pool)
    reply = await chat.handle(message(user="999"))
    assert "invite-only" in reply.text and "999" in reply.text
    assert provider.calls == []


async def test_allowed_user_gets_an_answer(pool):
    await allow(pool, "telegram", "42", "me")
    chat, _ = service(pool, text_response("It's 9pm in Tokyo."))
    reply = await chat.handle(message())
    assert reply.text == "It's 9pm in Tokyo." and reply.run_id is not None


async def test_redelivered_message_is_not_processed_twice(pool):
    await allow(pool, "telegram", "42", None)
    chat, provider = service(pool, text_response("It's 9pm in Tokyo."))
    assert (await chat.handle(message(key="100"))).text == "It's 9pm in Tokyo."
    assert await chat.handle(message(key="100")) is None  # same update_id again
    assert len(provider.calls) == 1
    assert await pool.fetchval("SELECT count(*) FROM runs") == 1


async def test_redelivery_resumes_an_unfinished_run(pool):
    """Crash after the run started: the redelivered message finishes that same run."""
    await allow(pool, "telegram", "42", None)
    chat, _ = service(pool, tool_response(("get_time", {"city": "Tokyo"})))
    # First delivery: the provider has no answer for turn 2, so the run errors mid-way and
    # stays RUNNING, like a crash.
    first = await chat.handle(message(key="100"))
    assert "something went wrong" in first.text

    chat2, provider2 = service(pool, text_response("It's 9pm in Tokyo."))
    second = await chat2.handle(message(key="100"))

    assert second.text == "It's 9pm in Tokyo." and second.run_id == first.run_id
    assert len(provider2.calls) == 1  # only the missing turn
    assert await pool.fetchval("SELECT count(*) FROM runs") == 1


async def test_new_starts_a_fresh_conversation(pool):
    await allow(pool, "telegram", "42", None)
    chat, provider = service(pool, text_response("Hi Chhawi!"), text_response("Who?"))
    await chat.handle(message(key="1", text="I'm Chhawi"))
    await chat.handle(message(key="2", text="/new"))
    await chat.handle(message(key="3", text="what's my name?"))
    # The third message's run started without the first exchange in its history.
    assert provider.calls[1] == [{"role": "user", "content": "what's my name?"}]
