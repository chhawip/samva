"""Command-line entry point.

samva migrate                     apply database migrations
samva chat [--crash-after N]      chat with the demo agent in the terminal
samva resume RUN_ID               continue a run (e.g. after a crash)
samva show RUN_ID                 print a run's event log
samva telegram                    run the Telegram bot (long polling)
samva allow TELEGRAM_USER_ID      let a Telegram user talk to the bot
"""

import argparse
import asyncio
import contextlib
import json
import logging
import os
import sys
from uuid import UUID

from samva.agents.demo import build_demo_agent
from samva.config import Settings, load_settings
from samva.db import create_pool, migrate
from samva.runtime.decide import Action, CallModel, CallTool, Complete, Fail
from samva.runtime.events import EventType, RunState
from samva.runtime.loop import AgentLoop, StepOutcome
from samva.runtime.store import RunStore
from samva.sessions import create_session, get_or_create_user, start_run

DIM, RESET = "\033[2m", "\033[0m"


def _print_action(run_id: UUID, action: Action) -> None:
    match action:
        case CallModel(turn=turn):
            print(f"{DIM}  · model call (turn {turn}){RESET}")
        case CallTool(name=name, args=args, step_id=sid):
            print(f"{DIM}  · tool {name}({json.dumps(args)})  [step {sid}]{RESET}")
        case Complete():
            print(f"{DIM}  · run completed{RESET}")
        case Fail(reason=reason, detail=detail):
            print(f"{DIM}  · run failed: {reason} {detail}{RESET}")


def _log_action(run_id: UUID, action: Action) -> None:
    logging.getLogger("samva.run").info("run %s: %s", run_id, type(action).__name__)


def _build_loop(settings: Settings, store: RunStore, observer=_print_action) -> AgentLoop:
    from samva.llm.anthropic import AnthropicProvider

    if not settings.anthropic_api_key:
        sys.exit("ANTHROPIC_API_KEY is not set (put it in .env)")
    provider = AnthropicProvider(
        model=settings.model,
        effort=settings.effort,
        refusal_fallback=settings.refusal_fallback,
        api_key=settings.anthropic_api_key,
    )
    return AgentLoop(store, provider, {"demo": build_demo_agent()}, observer=observer)


async def _print_outcome(store: RunStore, run_id: UUID) -> None:
    run, events = await store.load(run_id)
    last = events[-1]
    if run.state == RunState.COMPLETED:
        print(f"\nsamva> {last.payload['answer']}\n")
    elif run.state == RunState.FAILED:
        print(f"\nsamva> (run failed: {last.payload['reason']} {last.payload['detail']})\n")
    print(
        f"{DIM}  run {run_id} · {len(events)} events · "
        f"tokens in/out {run.input_tokens}/{run.output_tokens}{RESET}\n"
    )


async def cmd_chat(settings: Settings, crash_after: int | None) -> None:
    pool = await create_pool(settings.database_url)
    await migrate(pool)
    store = RunStore(pool)
    loop = _build_loop(settings, store)
    user_id = await get_or_create_user(
        pool, channel="cli", external_id=os.environ.get("USER", "local"), display_name="CLI user"
    )
    session_id = await create_session(pool, user_id=user_id, channel="cli")
    agent = build_demo_agent()
    print("Samva (demo agent). Ask e.g. 'what time is it in Tokyo and Mumbai?'  Ctrl-D to quit.\n")

    while True:
        try:
            text = (await asyncio.to_thread(input, "you> ")).strip()
        except EOFError:
            break
        if not text:
            continue
        run_id = await start_run(
            pool,
            store,
            session_id=session_id,
            user_id=user_id,
            agent="demo",
            text=text,
            model=settings.model,
            limits=agent.limits,
        )
        steps = 0
        while await loop.step(run_id) == StepOutcome.CONTINUE:
            steps += 1
            if crash_after is not None and steps >= crash_after:
                print(f"\n💥 simulated crash after {steps} steps (process killed, no cleanup)")
                print(f"   resume with:  uv run samva resume {run_id}\n", flush=True)
                # os._exit skips Python's cleanup, including flushing stdout, hence flush=True.
                os._exit(137)  # hard exit, like a SIGKILL: nothing gets a chance to tidy up
        await _print_outcome(store, run_id)
    await pool.close()


async def cmd_resume(settings: Settings, run_id: UUID) -> None:
    pool = await create_pool(settings.database_url)
    store = RunStore(pool)
    run, events = await store.load(run_id)
    print(f"resuming run {run_id}: state {run.state}, {len(events)} events already recorded")
    loop = _build_loop(settings, store)
    await loop.resume(run_id)
    await _print_outcome(store, run_id)
    await pool.close()


async def cmd_show(settings: Settings, run_id: UUID) -> None:
    pool = await create_pool(settings.database_url)
    run, events = await RunStore(pool).load(run_id)
    print(f"run {run.id}  agent={run.agent}  state={run.state}  version={run.version}")
    for e in events:
        p = e.payload
        if e.type == EventType.RUN_STARTED:
            summary = f"input={p['input']!r}"
        elif e.type == EventType.MODEL_RESPONDED:
            kinds = [b["type"] for b in p["content"]]
            summary = f"turn={p['turn']} stop={p['stop_reason']} blocks={kinds} usage={p['usage']}"
        elif e.type == EventType.TOOL_COMPLETED:
            summary = f"step={p['step_id']} {p['name']} ok={p['ok']} → {p['content'][:80]}"
        else:
            summary = json.dumps(p)[:120]
        print(f"  {e.seq:>3}  {e.type.value:<16} {summary}")
    await pool.close()


async def cmd_migrate(settings: Settings) -> None:
    pool = await create_pool(settings.database_url)
    applied = await migrate(pool)
    print("applied: " + (", ".join(applied) if applied else "nothing (up to date)"))
    await pool.close()


async def cmd_telegram(settings: Settings) -> None:
    from samva.channels.telegram import TelegramClient, TelegramError, TelegramPoller
    from samva.chat import ChatService

    if not settings.telegram_bot_token:
        sys.exit("TELEGRAM_BOT_TOKEN is not set (put it in .env)")
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)  # its request logs include the token

    pool = await create_pool(settings.database_url)
    await migrate(pool)
    store = RunStore(pool)
    agent = build_demo_agent()
    chat = ChatService(
        pool, store, _build_loop(settings, store, _log_action), agent, settings.model
    )
    client = TelegramClient(settings.telegram_bot_token)
    try:
        me = await client.get_me()
    except TelegramError as e:
        sys.exit(f"Telegram rejected the bot token: {e}")
    allowed = await pool.fetchval(
        "SELECT count(*) FROM channel_allowlist WHERE channel = 'telegram'"
    )
    print(f"Samva is listening as @{me['username']} (t.me/{me['username']}).")
    print(f"{allowed} Telegram user(s) allowed. Unknown users are told their id; add them with")
    print("  uv run samva allow <telegram_user_id>\nCtrl-C to stop.\n", flush=True)
    try:
        await TelegramPoller(client, chat).run_forever()
    finally:
        await client.aclose()
        await pool.close()


async def cmd_allow(settings: Settings, user_id: str, note: str | None) -> None:
    from samva.chat import allow

    pool = await create_pool(settings.database_url)
    await migrate(pool)
    await allow(pool, "telegram", user_id, note)
    print(f"Telegram user {user_id} can now talk to Samva.")
    await pool.close()


def main() -> None:
    parser = argparse.ArgumentParser(prog="samva")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("migrate")
    chat = sub.add_parser("chat")
    chat.add_argument("--crash-after", type=int, help="simulate a crash after N steps of a run")
    sub.add_parser("resume").add_argument("run_id", type=UUID)
    sub.add_parser("show").add_argument("run_id", type=UUID)
    sub.add_parser("telegram")
    allow_p = sub.add_parser("allow")
    allow_p.add_argument("telegram_user_id")
    allow_p.add_argument("--note", help="who this is, e.g. 'Riya'")
    args = parser.parse_args()

    settings = load_settings()
    match args.cmd:
        case "migrate":
            asyncio.run(cmd_migrate(settings))
        case "chat":
            asyncio.run(cmd_chat(settings, args.crash_after))
        case "resume":
            asyncio.run(cmd_resume(settings, args.run_id))
        case "show":
            asyncio.run(cmd_show(settings, args.run_id))
        case "telegram":
            with contextlib.suppress(KeyboardInterrupt):
                asyncio.run(cmd_telegram(settings))
        case "allow":
            asyncio.run(cmd_allow(settings, args.telegram_user_id, args.note))


if __name__ == "__main__":
    main()
