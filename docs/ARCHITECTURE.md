# Samva — Architecture

> Status: **plan of record, 18 Dec 2026.** Sections marked *(planned)* are not implemented yet.
> The README only claims what is actually built.
>
> **Built so far:** step 1, the skeleton: durable agent loop over a Postgres event log,
> optimistic concurrency, crash/resume, Anthropic provider, CLI chat with a demo tool.

## 1. What Samva is

Samva is an **agent orchestration platform**, and **Samva** is also the name of the bot users talk to.
Users chat with Samva on **Telegram** (web UI later). Samva routes each request to a specialist agent:

| Agent | What it does | Why it exists in the project |
|---|---|---|
| **Events agent** (basic) | Finds events, shows Silver/Gold/Platinum tiers and prices, holds seats, and books **only after the user approves on Telegram** (mock payment). | The end-to-end demo of tool calling → policy check → **human-approval wait** → result. |
| **News agent** | Answers "what's new in X?" with cited articles, and sends a scheduled daily digest. | The showcase for **RAG** (hybrid search with citations) and **durable timers**. |

Users: several real users, all in India, each with their own preferences, bookings and history.

### What this project proves

The product exists to give the platform real work. Skills, in priority order:

1. **LLM APIs and tool calling:** tool schemas, structured outputs, retries and timeouts, idempotency, per-tool auth.
2. **MCP:** a governed tool gateway with agent identity, scopes, policy (allow / deny / require approval) and an audit log.
3. **Agent orchestration:** a hand-written durable runtime with an agent loop, state, memory and context management, and waits, signals and timers for human-in-the-loop.
4. **RAG:** pgvector, ingestion and embeddings, hybrid search (full text + vector), reranking, citations and grounding, tenant isolation.
5. **Evals:** a golden dataset, tool-call accuracy, policy-violation checks, LLM-as-judge where sensible, regression tests in CI.
6. **Observability:** OpenTelemetry traces; cost, latency and token tracking.
7. **Backend platform:** async Python with FastAPI, Postgres, Docker. Kubernetes basics if time allows.
8. **Frameworks, by understanding rather than use:** Samva builds by hand what LangGraph (agent
   loop, checkpointing, interrupts) and Temporal (durable execution, signals, timers, task
   queues) provide. `DESIGN.md` will compare the hand-built parts with what each framework
   would have given and what it would have taken away. Neither framework is used in the code.

### Ground rules

- Personal GitHub (`chhawip`), repo-local git identity, no employer code or internal designs.
- **The core is hand-written:** the run store, agent loop, waits, leases, policy and idempotency.
  LangGraph and Temporal are compared in writing only, never used in the code.
- Python 3.12+, **uv** for dependencies, **asyncpg with plain SQL** (no ORM), FastAPI,
  the official MCP Python SDK, the OpenTelemetry SDK, pytest.
- Anthropic Messages API behind a thin `ModelProvider` interface. Default model `claude-opus-5-5`,
  set in config.
- `docker compose up` runs everything: Postgres (with pgvector), the app processes and Jaeger.
- **No real payments.** Payment is a mock.
- Small, correct and tested beats broad.

## 2. The big picture

```
 Telegram (now) · CLI chat (dev/tests) · Web UI (later) · WhatsApp (later)
        │  Channel interface: send · ask_decision (inline buttons) · on_reply / on_decision
        ▼
 ┌──────────────────────────────────────────────────────────────────┐
 │ Samva core: users · sessions · preferences · router → agent      │
 └──────────────────────────────┬───────────────────────────────────┘
                                │ creates runs · delivers signals
 ┌──────────────────────────────▼───────────────────────────────────┐
 │ Agent runtime (hand-written)                                     │
 │  agent loop, one step at a time · run state = event log          │
 │  waits: approval signal · timer · deadline                       │
 │  workers claim runnable runs from a jobs table (lease + fencing) │
 └──────────────────────────────┬───────────────────────────────────┘
                                │ MCP client (bearer token = agent credential)
 ┌──────────────────────────────▼───────────────────────────────────┐
 │ Tool gateway = MCP server                                        │
 │  1 authenticate agent → scopes      2 policy → ALLOW/DENY/APPROVAL│
 │  3 approvals bound to exact args    4 idempotency key → service  │
 │  5 audit event + OTel span                                       │
 └──────────────────────────────┬───────────────────────────────────┘
                                ▼
 Services: events catalog · booking (tiers, holds, mock pay) · news search (RAG)
        ▲
 Ingestion: connectors (fixture / API / RSS / scraper) → raw → normalize → catalog
 Shared: Postgres + pgvector · OpenTelemetry → Jaeger
```

## 3. Components

### 3.1 Agent loop and durable runs

Each run is an **event-sourced state machine** in Postgres:
- `run_events`: an append-only log. Model responses are stored **verbatim, thinking blocks included**,
  along with tool results, waits and signals.
- `runs`: current state plus a `version` number. Each append is one transaction: insert event
  `seq = version + 1` and `UPDATE … WHERE version = expected`. If two writers race, one gets
  `ConcurrencyConflict`.
- States: `RUNNING`, `WAITING`, `COMPLETED`, `FAILED`, `CANCELLED`.

`next_action(events)` is a **pure function**. It reads the log and returns the next single action:
call the model, call a tool, start a wait, complete, or fail. **Replay rule:** after a crash, a run
is rebuilt from its log, and model responses are never requested again.

Loop hygiene:
- Limits on model turns and token/cost budget per run.
- Malformed tool calls go back to the model as structured errors (`is_error: true`).
- `refusal` and `max_tokens` stop reasons are handled.
- Tool results are trimmed **before** they're recorded. History is never edited afterwards, because
  current models require earlier turns to be sent back unchanged.
- Tool definitions and the system prompt are fixed and placed first, so prompt caching works.

**Workers:** a `jobs` table and identical worker processes. A worker claims a runnable run
(`FOR UPDATE SKIP LOCKED`), holds a **lease** it renews with heartbeats, and gets a **fencing token**.
If a worker dies, its lease expires and another worker picks the run up. The same jobs table runs
ingestion and timers.

### 3.2 Tool gateway (MCP)

The gateway is an **MCP server** (streamable HTTP). The runtime is an **MCP client**.

1. **Agent identity:** each agent has its own credential: a hashed API key with **scopes**, an
   **expiry** and **revocation**. `tools/list` only returns the tools the agent's scopes allow.
   Example scopes: news `{news:search}`; events `{events:read, booking:hold, booking:confirm}`.
2. **User context (tenant isolation):** every call carries the run's `user_id`. Services check
   ownership, so a run for user A can never confirm user B's hold.
3. **Policy as data** (YAML, loaded at start):

   ```yaml
   - id: confirm-needs-approval
     match: { tool: booking.confirm }
     decision: REQUIRE_APPROVAL
     reason: "Spending the user's money needs their approval"
   - id: confirm-over-limit
     match: { tool: booking.confirm, args: { amount_inr: { gt: 20000 } } }
     decision: DENY
     reason: "Over the per-booking limit"
   - id: default
     decision: ALLOW
   mode: enforce        # or shadow: evaluate + log, but always allow
   ```

   The most restrictive matching rule wins (DENY > REQUIRE_APPROVAL > ALLOW). Every decision is
   recorded with its rule id, decision and mode, and counted as a metric.
4. **Approvals bound to the exact call:** REQUIRE_APPROVAL creates an `approval_requests` row with a
   hash of the tool name and arguments, the user, a deadline and status `PENDING`. On resume, the
   runtime re-sends the same call with the `approval_id`. The gateway runs it only if the approval
   is `APPROVED`, the hash matches, and it hasn't been used yet. An approval can't be reused for a
   different amount.
5. **Idempotency:** each side-effecting call carries `idempotency_key = hash(run_id, step_id)`.
   `step_id` is our own deterministic id (`turn.index`), not the model's `tool_use_id`, which can
   change. The booking service stores the key with a unique constraint, so a retry returns the
   original result.
6. **Audit:** an append-only `audit_events` row for every call (agent, user, tool, args hash,
   decision, outcome, latency), queryable by run, user, agent or tool.

### 3.3 Events agent: basic version for the human-in-the-loop demo

**Catalog:** a **seeded demo catalog** of Indian events (Bengaluru, Mumbai, Delhi), loaded through
the same `Connector` interface every real source will use (`FixtureConnector`). Real connectors
(Ticketmaster, an Indian source) plug in later without changing the agent. The README says plainly:
*demo catalog, simulated inventory and checkout.*

**Tools** (all via the gateway):

| Tool | Scope | Policy | Notes |
|---|---|---|---|
| `events.search(city, query?, date_from?, date_to?)` | `events:read` | ALLOW | |
| `events.get(event_id)` | `events:read` | ALLOW | Tiers with price and seats left |
| `booking.hold(event_id, tier, quantity)` | `booking:hold` | ALLOW | Holds seats for 10 min. Idempotent. Fails cleanly if sold out. |
| `booking.confirm(hold_id)` | `booking:confirm` | **REQUIRE_APPROVAL** (DENY over limit) | Mock payment, then booking is `CONFIRMED` |
| `booking.release(hold_id)` | `booking:hold` | ALLOW | |

**The flow:**

```
User (Telegram): "Any concerts in Bengaluru this weekend?"
  → events.search → events.get → agent shows options with tiers and prices
User: "Book 2 Gold for the Saturday one"
  → booking.hold → hold H1, ₹8,000, expires 18:42
  → booking.confirm(H1) → gateway: REQUIRE_APPROVAL → approval A1 (deadline = hold expiry)
  → run parks: state WAITING, wait {approval A1, deadline 18:42}; worker releases the run
Telegram: "Confirm 2× Gold, ₹8,000? Hold expires 18:42."  [Approve] [Reject]
User taps Approve (hours of process restarts in between are fine)
  → A1: PENDING → APPROVED (conditional update; a second tap is a no-op: "already approved")
  → signal recorded on the run → job queued → a worker resumes the run
  → booking.confirm(H1, approval A1) re-sent → gateway checks approval + hash → executes
  → booking CONFIRMED (idempotency key makes a retry safe) → agent replies with confirmation
```

Edge cases, each with a test:
- **Reject** → the tool result is `{error: approval_rejected}`; the model tells the user and the
  hold is released.
- **Deadline passes** → a timer job fires, the approval becomes `EXPIRED`, the tool result is
  `{error: approval_expired}`, and the hold is released.
- **Double tap** → exactly one transition; the second tap gets "already handled."
- **Approve after the run was cancelled** → rejected with "run no longer active."
- **Crash mid-confirm, then retry** → the idempotency key stops a second booking.
  Headline test: **"a retrying agent cannot book twice."**

### 3.4 News agent and RAG *(planned, Jan)*

- **Ingestion:** RSS connectors for Indian outlets → `raw_records` → normalized `articles` → chunks
  with embeddings in **pgvector**. Ingestion runs as jobs on the same worker pool, with per-source
  rate limits and conditional GET.
- **Hybrid search:** Postgres full-text search (`tsvector`) plus vector similarity, merged with
  reciprocal rank fusion, then **reranked**. The embedding and rerank provider is still to be decided:
  a hosted API or a small local model.
- **Grounding:** answers cite article links. The agent says when nothing relevant was found.
  Evals check citations.
- **Tenant isolation:** preferences and history are scoped per user, and every query filters by
  `user_id`.
- **Daily digest:** a durable **timer** per user (their chosen time, IST) starts a digest run that
  sends a Telegram message.

### 3.5 Sources are plug-ins

```
Connector
  name, kind (events | news), schedule, rate_limit, politeness (robots.txt, crawl delay)
  fetch(source)        -> raw records + new state (cursor, etag)
  normalize(raw)       -> Event | Article | None
```

Adding a source = one connector file + one config entry. **Agents never call sources live.** They
query Samva's catalog, so a broken scraper can't break a conversation.

### 3.6 Channels

```
Channel
  send(user, message)
  ask_decision(user, prompt, options, deadline) -> decision_id    # Telegram inline buttons
  on_message / on_decision                                        # → new run, or signal to a waiting run
```

**Telegram** uses long polling, so it works locally with no public URL. A **CLI channel** is used
for local development and tests. The web UI and WhatsApp come later.

### 3.7 Observability

- **One trace per run** across runtime → gateway → service, with spans for each model call,
  policy decision, tool call and wait. It follows the OTel GenAI semantic conventions where they
  apply. Viewed in **Jaeger**.
- **Per run:** tokens in and out, cost, latency, number of model turns and tool calls, stored on the
  run and exported as metrics.

### 3.8 Evals *(planned, Jan)*

- **Deterministic suite, runs in CI:** replays risky tool requests against the gateway: over-limit
  bookings, out-of-scope tools, expired or revoked credentials, reuse of an approval for different
  arguments, prompt injection inside event or article text.
- **Golden dataset, run on demand:** 20–50 scenarios scored on task success, **tool-call accuracy**
  (right tool, right arguments), unnecessary calls, attempted policy violations, cost and latency.
  **LLM-as-judge** only for grounding and answer quality in news answers. The JSON/Markdown report
  is compared between commits.

### 3.9 Framework comparison *(planned, written only)*

A section of `DESIGN.md` mapping Samva's hand-built parts to their framework equivalents:
the event log and `next_action` ↔ LangGraph's graph and checkpointer; waits and signals ↔
LangGraph `interrupt()` and Temporal signals; jobs, leases and timers ↔ Temporal task queues and
durable timers. For each, what the framework would save and what it would cost (control, replay
transparency, an extra service to run).

## 4. Data model (overview)

| Area | Tables |
|---|---|
| Users | `users`, `channel_identities`, `user_preferences`, `sessions` |
| Runtime | `runs`, `run_events`, `jobs`, `waits` |
| Gateway | `agents`, `agent_credentials`, `approval_requests`, `audit_events` |
| Events | `sources`, `raw_records`, `events`, `event_tiers`, `holds`, `bookings` |
| News *(Jan)* | `articles`, `article_chunks` (pgvector) |

Detailed schemas live in the milestone design docs.

## 5. Timeline

Dates are targets, not hard deadlines.

| When | Deliverable | Skills proved |
|---|---|---|
| **Before 25 Dec** (target) | **Demoable core:** runtime + MCP gateway + events agent end to end on Telegram. Tool call → policy → approval wait → resume → result, with a Jaeger trace. Pushed with a README that matches reality. | 1, 2, 3, 6, 7 |
| 25 Dec – 3 Jan | Travel. No work. | — |
| **January** | News agent with **RAG** (pgvector, hybrid search, rerank, citations), daily digest timer, **evals** (golden set + CI suite), framework comparison write-up. | 4, 5, 8 |
| **~11 Jan** | Resume rebuild: Samva Projects section matches the repo. | — |
| After | Deploy to friends, real event connectors (Ticketmaster + an Indian source), web UI, group plans (N-of-M waits), WhatsApp, Kubernetes basics. | 7 |

### Core build order (what gets cut first is at the bottom)

1. Skeleton: uv, compose (Postgres + pgvector, Jaeger), migrations, `ModelProvider` (Anthropic + scripted fake), run store + event log, agent loop, unit tests.
2. MCP gateway: agent credentials and scopes, policy engine (enforce + shadow), audit log.
3. Events: fixture connector + catalog, booking service (tiers, holds, mock confirm, idempotency keys).
4. Waits: approval requests bound to arguments, park/resume, deadline timer, jobs table with leases and fencing.
5. Telegram channel with inline Approve/Reject buttons; CLI channel for tests.
6. OTel traces end to end + per-run cost and token tracking.
7. README, architecture diagram, demo GIF, CI running the tests.

**If time runs short, cut from the bottom:** demo GIF first, then fold Telegram back to CLI-only
approvals (the wait mechanism is identical).

## 6. Open questions

- Embeddings and rerank provider for January (hosted API vs a local model).
- Which Indian event source, and its terms and robots.txt.
- Hosting for the post-January deployment, and a monthly LLM spend cap.
