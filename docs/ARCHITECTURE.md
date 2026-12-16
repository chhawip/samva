# Samva — Architecture Sketch

> Status: **draft for review.** No code yet. Schemas and interfaces get their own design doc,
> written per milestone.

## 1. What Samva is

Samva is an **agent orchestration platform**. **Samva** is also the name of the bot users talk to.
Users chat with Samva on Telegram or the web. Samva routes each request to a specialist agent:

| Agent | What it does |
|---|---|
| **News agent** | Answers "what's new in X?" on demand, and sends a scheduled daily digest based on each user's preferences. |
| **Events agent** | Searches real events, shows tiers and prices, and books on request. Booking is **held and waits for the user's approval** before a (mock) payment. |

**Users:** several real users, all in India, each with their own preferences, bookings and history.
**Goal:** deploy it publicly and have real people use it every day.

### Why this project exists

The product gives the platform a real reason to exist. **The platform is the main thing being
built**: a hand-written agent runtime with durable runs, leased workers, waits on humans and timers,
a governed tool gateway, idempotent side effects, tracing and evals. The two agents show it working.

### Ground rules

- Personal project: personal GitHub (`chhawip`), a repo-local git identity, no employer code or designs.
- **Build the hard parts by hand:** the run store, leases and fencing, waits and resume, the outbox,
  policy. No LangGraph, LangChain or Temporal in the core.
- Libraries are fine for plumbing: FastAPI, SQLAlchemy/asyncpg, the MCP Python SDK,
  the OpenTelemetry SDK, pytest, the Telegram Bot API client.
- Python 3.12+. Anthropic Messages API behind a thin provider interface.
- `docker compose up` runs everything locally.
- **No real payments.** Payment is a mock that behaves like UPI.
- Small, correct and tested beats broad.

## 2. The big picture

```
 ┌──────────────── Channels ────────────────┐
 │  Telegram (primary)   Web UI (secondary) │   Channel interface: send message,
 │        (WhatsApp later)                  │   ask for a decision, receive replies
 └──────────────────┬───────────────────────┘
                    │
 ┌──────────────────▼───────────────────────┐
 │ Samva core                               │
 │  users · sessions · preferences · router │──► picks News or Events agent
 └──────────────────┬───────────────────────┘
                    │ creates / signals runs
 ┌──────────────────▼───────────────────────┐
 │ Agent runtime                            │
 │  hand-written loop, one step at a time   │
 │  durable run state (event log)           │
 │  primitives: model_call · tool_call ·    │
 │              wait(signal | timer)        │
 └──────────────────┬───────────────────────┘
                    │ every tool call
 ┌──────────────────▼───────────────────────┐
 │ Tool gateway (MCP)                       │
 │  1 agent identity + scopes               │
 │  2 policy: ALLOW / DENY / REQUIRE_APPROVAL (shadow | enforce)
 │  3 idempotency key + outbox              │
 │  4 audit event + trace span              │
 └──────────────────┬───────────────────────┘
                    │
 ┌──────────────────▼───────────────────────┐
 │ Services                                 │
 │  catalog (read)  booking (holds, tiers,  │
 │  mock UPI)  notify                       │
 └──────────────────▲───────────────────────┘
                    │ writes
 ┌──────────────────┴───────────────────────┐
 │ Ingestion                                │
 │  connectors (API / RSS / scraper)        │
 │  → raw → normalize → merge duplicates → catalog
 └──────────────────────────────────────────┘

 Shared under everything: Postgres (state, jobs, catalog, audit) · one leased worker pool ·
 OpenTelemetry → Jaeger
```

## 3. Key ideas

### 3.1 One job system, two kinds of work

All background work is a row in one Postgres `jobs` table. A pool of identical workers claims and
runs jobs.

| Job kind | Example | Extra guarantees |
|---|---|---|
| `agent_step` | Take the next step of a booking conversation | Also keeps an **event log**, so a run resumes without calling the model again |
| `ingest_source` | Fetch Ticketmaster events for Bengaluru | Plain retry. Re-fetching is harmless. |
| `timer_fire` | Wake the digest run at 08:00 IST | — |

Each worker loops:
1. **Claim** a ready job, or one whose lease has expired, and increment its **fencing token**.
2. **Do the work**, renewing the lease periodically (**heartbeat**).
3. **Finish:** commit results only if its token is still current. Otherwise another worker
   took over, so discard the results.

**Scheduling rules (the "worker optimization" work)** all live in one place:
- Priorities: interactive agent steps go before background ingestion.
- Per-kind and per-source concurrency caps, e.g. at most 2 scraper jobs at once.
- Per-source rate limits shared across all workers, e.g. Ticketmaster at 5 requests/sec and
  5,000/day.
- Cost and latency controls for agents: token and money budget per run, maximum iterations.

### 3.2 Durable runs (event-sourced)

Each agent run is a state machine stored in Postgres:
- an append-only `run_events` log: model responses, tool calls, tool results, waits, signals;
- a `runs` row holding the current state and a version number for optimistic concurrency.

States: `RUNNING`, `WAITING`, `COMPLETED`, `FAILED`, `CANCELLED`.

**Replay rule:** after a crash, a run is rebuilt from its events. Model responses are **read from the
log, never re-requested**, because the model wouldn't answer the same way twice.

### 3.3 Waits: one primitive, several uses

A run can **park** on a wait condition and resume when it's met, even across restarts and deploys.

| Wait | Prototype use | Later |
|---|---|---|
| `signal` from one human, with a deadline | Booking approval: "Hold 2 Gold seats for ₹4,000?" with Approve/Reject. Deadline = the hold's expiry. | — |
| `timer` | Daily digest at each user's chosen time. Reminder the day before an event. | — |
| `signal` from an external system | Mock UPI payment returns *pending*, then confirms through a webhook | Real webhooks |
| N-of-M signals with a deadline | — | **Group plans:** ask friends, wait for RSVPs, hold seats for the people who said yes |

Edge cases the design must handle: approval after the deadline, a double tap on Approve, approval
after the run was cancelled, the seat hold expiring while waiting, and the payment webhook arriving
twice or out of order.

### 3.4 Tool gateway

Every tool call from an agent goes through the gateway, which speaks MCP:
1. **Identity:** each agent has its own credential, with scopes (e.g. `catalog:read`,
   `booking:hold`, `booking:pay:<=10000INR`), an expiry, and revocation. The news agent cannot
   call booking tools.
2. **Policy as data:** rules match on agent, tool and arguments and return ALLOW, DENY or
   REQUIRE_APPROVAL with a reason. **Shadow mode** logs what would have happened without enforcing it.
   Each decision is recorded as a metric labelled with the decision and the mode.
3. **Idempotency + outbox:** each side effect gets a key derived from `(run_id, step_id)`, **not**
   the model's `tool_use_id`, which can change when the model is called again. The decision and the
   pending call are written in one transaction, and a relay delivers the call.
   Headline test: **"a retrying agent cannot book or pay twice."**
4. **Audit + tracing:** an append-only audit event and an OTel span for every call.

### 3.5 Sources are plug-ins

**Agents never call external sources live.** They query Samva's catalog. A broken scraper then never
breaks a conversation, and API quotas aren't spent on chats.

```
Connector (one per source)
  name, kind (events | news), schedule, rate_limit, politeness (robots.txt, crawl delay)
  fetch(cursor)      -> raw records + next cursor
  normalize(raw)     -> Event | Article     (Samva's canonical shape)
```

Pipeline: `ingest_source` job → store raw records (for re-processing and debugging) → normalize →
merge duplicates across sources → upsert into the catalog.

Adding a source = one connector file + one config entry.

Planned connectors (to be brainstormed later):
- News: RSS feeds from Indian outlets; maybe a news API.
- Events: Ticketmaster Discovery (clean API, first connector that proves the framework), then an
  **Indian source** (e.g. District's public pages, respecting robots.txt). The Indian source is
  needed before real users, because Ticketmaster has almost no events in India.

**Simulated parts, stated openly:** public APIs give events and price ranges but not seat inventory.
Samva's booking service creates Silver/Gold/Platinum tiers within each event's real price range and
manages its own inventory and holds. Confirmation screens show the real ticket link. The README says
so plainly: *real catalog, simulated inventory and checkout.*

### 3.6 Channels

```
Channel
  send(user, message)
  ask_decision(user, prompt, options, deadline) -> decision_id
  on_reply / on_decision  -> becomes a signal to the waiting run
```

Telegram first (inline Approve/Reject buttons), web UI second, WhatsApp later.

### 3.7 Observability + audit

- One trace per run: model-call, tool-call, policy-decision and wait spans, following the OTel GenAI
  conventions where they apply.
- An append-only audit log you can query by user, run, agent and tool. Storage to be decided
  (Postgres table first).

### 3.8 Evals

- **Deterministic policy and safety suite (runs in CI):** over-limit payments, out-of-scope tools,
  expired or revoked credentials, prompt injection inside fetched news or event text.
- **Agent behaviour suite (run on demand):** 20–50 scenarios scored on task success, unnecessary tool
  calls, attempted policy violations, and cost and latency. The report is compared between commits.

## 4. Milestones (stop for review after each)

| # | Milestone | Done when |
|---|---|---|
| 1 | **Skeleton:** repo, docker compose (Postgres, Jaeger), web channel stub, hand-written agent loop, News agent with one RSS connector, end to end | Ask "what's new in tech?" on the web and get an answer. Tests pass. |
| 2 | **Job system + durable runs:** jobs table, leases, heartbeat, fencing, scheduling rules, event-sourced runs, ingestion as jobs | Kill a worker mid-run; the run resumes on another worker without calling the model again |
| 3 | **Gateway:** MCP, agent credentials and scopes, policy with shadow mode, audit log, decision metrics | News agent is denied booking tools; shadow decisions are logged |
| 4 | **Events:** connector framework hardened, Ticketmaster connector, catalog, duplicate merging, booking service (tiers, holds) | Browse real events, see tiers, hold seats |
| 5 | **Waits + Telegram:** approval signal, timers (digest), mock UPI webhook, Telegram channel | Approve a booking from Telegram hours later, across a restart. Expiry and double tap handled. |
| 6 | **Idempotency + outbox:** keys, outbox relay, retry policy, fault injection | "Cannot book or pay twice" under injected crashes and retries |
| 7 | **Production:** OTel end to end, both eval suites, CI, Indian event source, deploy, invite users | Real users on a public deployment |
| 8 | **Write-up:** README, diagram, demo, `DESIGN.md` tradeoffs, "at scale" section | Ready for the resume |

**Later (advanced):** group plans (N-of-M waits), WhatsApp channel, per-user OAuth (e.g. adding to
calendar on the user's behalf), more connectors.

## 5. Open questions

- Audit log storage beyond a Postgres table?
- Which Indian event source, and its terms and robots.txt?
- Which news API, if any, and its terms?
- Hosting for the deployment (a small VPS vs Fly.io) and a monthly cost cap, including LLM spend.
- Free-form preferences vs a fixed topic list for the news agent.
