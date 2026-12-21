# Samva

An agent orchestration platform with a **hand-written durable runtime**. Samva is also the name
of the bot users talk to. The plan: a governed MCP tool gateway, human-approval waits on
Telegram, an events-booking agent and a news agent with RAG. See
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

> **Status: early.** This README describes only what is built today.

## What works now

- **Agent loop over an event log.** Every model response (stored verbatim) and every tool result
  is appended to a Postgres `run_events` log. The next step is decided by a pure function of
  that log (`runtime/decide.py`), so there is no hidden in-memory state.
- **Crash-safe resume.** Kill the process mid-run, start a new one, and the run continues from
  the log. Model calls that already happened are never repeated.
- **Optimistic concurrency.** An event is appended only if the run is still at the version the
  writer last saw. Ten concurrent writers → exactly one wins (tested).
- **Structured tool errors.** Unknown tools, invalid arguments, timeouts and exceptions come back
  to the model as `is_error` results instead of crashing the run.
- **Budgets.** Per-run limits on model turns and tokens.
- **Anthropic Messages API** behind a `ModelProvider` interface (`claude-opus-5-5` by default),
  with prompt caching and server-side refusal fallback. A scripted fake provider is used in tests.

## Run it

Requires Docker and [uv](https://docs.astral.sh/uv/).

```bash
cp .env.example .env          # add ANTHROPIC_API_KEY
docker compose up -d postgres
uv run samva chat             # ask: "what time is it in Tokyo and Mumbai?"
```

Crash and resume:

```bash
uv run samva chat --crash-after 2    # dies after the first tool call
uv run samva resume <run_id>         # a new process finishes the run
uv run samva show <run_id>           # print the event log
```

Tests (integration tests use a real Postgres from docker compose):

```bash
uv run pytest
```

## Layout

```
src/samva/
  runtime/   events.py  decide.py (pure state machine)  store.py (event log)  loop.py  tools.py
  llm/       provider.py  anthropic.py  fake.py
  agents/    demo.py (one local tool: get_time)
  sessions.py  db.py (pool + migration runner)  cli.py
migrations/  numbered SQL files
tests/       unit/ (no I/O)  integration/ (Postgres)
```
