-- Inbound messages from channels (Telegram first).

-- Every inbound message is recorded here BEFORE it is processed. Channels deliver
-- at-least-once (Telegram re-sends updates we didn't acknowledge, e.g. after a crash), so this
-- table is what makes processing idempotent: a repeat either resumes the run it already started
-- or is ignored.
CREATE TABLE channel_inbox (
    channel      text NOT NULL,
    message_key  text NOT NULL,          -- Telegram: update_id
    run_id       uuid REFERENCES runs (id),
    received_at  timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, message_key)
);

-- Who may use Samva on each channel. The bot is public on Telegram and runs on the owner's
-- API key, so it is invite-only.
CREATE TABLE channel_allowlist (
    channel      text NOT NULL,
    external_id  text NOT NULL,          -- Telegram: numeric user id
    note         text,
    added_at     timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (channel, external_id)
);
