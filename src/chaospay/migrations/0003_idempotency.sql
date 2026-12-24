-- One row per idempotency key, written in the same database transaction as the
-- work it protects. A concurrent request with the same key blocks on the primary
-- key until the first one commits, and then finds the finished response here.

CREATE TABLE idempotency_keys (
    merchant_id   uuid NOT NULL REFERENCES merchants (id),
    key           text NOT NULL CHECK (length(key) BETWEEN 1 AND 255),
    request_hash  bytea NOT NULL CHECK (length(request_hash) = 32),
    -- NULL only while the transaction that inserted the row is still running.
    status_code   integer,
    -- Text rather than jsonb, so a replay is byte-for-byte the original response.
    response_body text,
    created_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (merchant_id, key)
);

CREATE INDEX idempotency_keys_by_age ON idempotency_keys (created_at);
