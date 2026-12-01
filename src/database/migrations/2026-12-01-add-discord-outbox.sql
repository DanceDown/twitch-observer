-- Durable retry storage for prepared Discord channel notifications.
CREATE TABLE IF NOT EXISTS discord_outbox (
    message_id       BIGSERIAL PRIMARY KEY,
    discord_channel_id BIGINT NOT NULL,
    embed            JSONB NOT NULL,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    next_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    attempts         INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    failed           BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS idx_discord_outbox_pending_channel
    ON discord_outbox (discord_channel_id, message_id) WHERE failed = FALSE;
CREATE INDEX IF NOT EXISTS idx_discord_outbox_due
    ON discord_outbox (next_attempt_at, message_id) WHERE failed = FALSE;
