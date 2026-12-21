"""ToolRegistry turns every kind of failure into a structured Err instead of crashing."""

import asyncio
import uuid

from samva.runtime.tools import Err, Ok, ToolContext, ToolRegistry, ToolSpec

CTX = ToolContext(run_id=uuid.uuid4(), user_id=uuid.uuid4(), step_id="1.0")
SPEC = ToolSpec(
    name="echo",
    description="echo",
    input_schema={
        "type": "object",
        "properties": {"x": {"type": "integer"}},
        "required": ["x"],
        "additionalProperties": False,
    },
)


def registry(fn, **kw) -> ToolRegistry:
    r = ToolRegistry(**kw)
    r.register(SPEC, fn)
    return r


async def echo(args, ctx):
    return Ok(args)


async def test_ok():
    assert await registry(echo).execute("echo", {"x": 1}, CTX) == Ok({"x": 1})


async def test_unknown_tool():
    result = await registry(echo).execute("nope", {}, CTX)
    assert isinstance(result, Err) and result.code == "unknown_tool"


async def test_invalid_arguments_never_reach_the_tool():
    called = False

    async def spy(args, ctx):
        nonlocal called
        called = True
        return Ok(None)

    result = await registry(spy).execute("echo", {"x": "not a number"}, CTX)
    assert isinstance(result, Err) and result.code == "invalid_arguments"
    assert not called


async def test_a_raising_tool_becomes_internal_error():
    async def boom(args, ctx):
        raise RuntimeError("db down")

    result = await registry(boom).execute("echo", {"x": 1}, CTX)
    assert result == Err("internal", "RuntimeError: db down")


async def test_a_slow_tool_times_out_and_is_retryable():
    async def slow(args, ctx):
        await asyncio.sleep(1)

    result = await registry(slow, timeout_s=0.01).execute("echo", {"x": 1}, CTX)
    assert isinstance(result, Err) and result.code == "timeout" and result.retryable


def test_results_are_trimmed_before_logging():
    r = registry(echo, max_result_chars=10)
    assert r.render(Ok("x" * 50)).endswith("…[truncated]")
