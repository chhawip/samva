"""A tiny demo agent with one local tool, used to prove the runtime end to end.

The real agents (events, news) arrive with the MCP gateway; this one exists so the loop,
the log and resume can be exercised against the real model first.
"""

from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

from samva.runtime.loop import AgentSpec
from samva.runtime.tools import Err, Ok, ToolContext, ToolRegistry, ToolResult, ToolSpec

CITY_TIMEZONES = {
    "bengaluru": "Asia/Kolkata",
    "bangalore": "Asia/Kolkata",
    "mumbai": "Asia/Kolkata",
    "delhi": "Asia/Kolkata",
    "chennai": "Asia/Kolkata",
    "kolkata": "Asia/Kolkata",
    "hyderabad": "Asia/Kolkata",
    "london": "Europe/London",
    "new york": "America/New_York",
    "san francisco": "America/Los_Angeles",
    "tokyo": "Asia/Tokyo",
    "singapore": "Asia/Singapore",
    "dubai": "Asia/Dubai",
    "sydney": "Australia/Sydney",
}

GET_TIME = ToolSpec(
    name="get_time",
    description=(
        "Get the current local date and time in a city. Supported cities: "
        + ", ".join(sorted({c.title() for c in CITY_TIMEZONES}))
        + "."
    ),
    input_schema={
        "type": "object",
        "properties": {"city": {"type": "string", "description": "City name, e.g. 'Tokyo'"}},
        "required": ["city"],
        "additionalProperties": False,
    },
    strict=True,
)


async def get_time(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    tz = CITY_TIMEZONES.get(args["city"].strip().lower())
    if tz is None:
        return Err("not_found", f"unknown city {args['city']!r}; see the tool description")
    now = datetime.now(ZoneInfo(tz))
    return Ok(
        {"city": args["city"], "timezone": tz, "local_time": now.isoformat(timespec="minutes")}
    )


SYSTEM_PROMPT = """You are Samva, a helpful assistant.
Use the get_time tool whenever the user asks about the current time or date somewhere.
If a tool returns an error, explain it briefly and suggest what the user can do.
Keep answers short. Your replies are shown in a chat app as plain text: do not use Markdown
(no **bold**, no headings, no tables); simple dashes for lists are fine."""


def build_demo_agent() -> AgentSpec:
    tools = ToolRegistry()
    tools.register(GET_TIME, get_time)
    return AgentSpec(name="demo", system_prompt=SYSTEM_PROMPT, tools=tools)
