-- Users, conversations, and durable run state.

CREATE TABLE users (
    id            uuid PRIMARY KEY,
    display_name  text NOT NULL,
    timezone      text NOT NULL DEFAULT 'Asia/Kolkata',
    created_at    timestamptz NOT NULL DEFAULT now()
);

-- How a user is known on each channel (CLI now, Telegram next).
CREATE TABLE channel_identities (
    channel      text NOT NULL,
    external_id  text NOT NULL,
    user_id      uuid NOT NULL REFERENCES users (id),
    PRIMARY KEY (channel, external_id)
);

-- One conversation thread.
CREATE TABLE sessions (
    id          uuid PRIMARY KEY,
    user_id     uuid NOT NULL REFERENCES users (id),
    channel     text NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

-- Current state of each run. The event log below is the source of truth; this row is a
-- summary that also carries the version used for optimistic concurrency.
CREATE TABLE runs (
    id             uuid PRIMARY KEY,
    session_id     uuid NOT NULL REFERENCES sessions (id),
    user_id        uuid NOT NULL REFERENCES users (id),
    agent          text NOT NULL,
    state          text NOT NULL
                   CHECK (state IN ('RUNNING', 'WAITING', 'COMPLETED', 'FAILED', 'CANCELLED')),
    version        int  NOT NULL,   -- = seq of the latest event
    input_tokens   bigint NOT NULL DEFAULT 0,
    output_tokens  bigint NOT NULL DEFAULT 0,
    created_at     timestamptz NOT NULL DEFAULT now(),
    updated_at     timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX runs_session_idx ON runs (session_id, created_at);

-- Append-only log of everything that happened in a run. Never updated, never deleted.
CREATE TABLE run_events (
    run_id      uuid NOT NULL REFERENCES runs (id),
    seq         int  NOT NULL,      -- 1, 2, 3 ... without gaps
    type        text NOT NULL,
    payload     jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (run_id, seq)
);
