-- Transactional outbox, webhook deliveries and the log of every attempt.

-- Written in the same transaction as the payment change it describes, so an event
-- exists if and only if the change committed. Also serves as the payment timeline.
CREATE TABLE outbox_events (
    id              uuid PRIMARY KEY,
    merchant_id     uuid NOT NULL REFERENCES merchants (id),
    payment_id      uuid NOT NULL REFERENCES payments (id),
    payment_version integer NOT NULL,
    type            text NOT NULL,
    -- Text, because the signature covers these exact bytes.
    payload         text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    dispatched_at   timestamptz,
    UNIQUE (payment_id, payment_version)
);

CREATE INDEX outbox_undispatched ON outbox_events (created_at) WHERE dispatched_at IS NULL;

CREATE TABLE webhook_deliveries (
    id              uuid PRIMARY KEY,
    event_id        uuid NOT NULL REFERENCES outbox_events (id),
    merchant_id     uuid NOT NULL REFERENCES merchants (id),
    url             text NOT NULL,
    reason          text NOT NULL CHECK (reason IN ('original', 'duplicate', 'replay')),
    replay_of       uuid REFERENCES webhook_deliveries (id),
    status          text NOT NULL DEFAULT 'pending'
                        CHECK (status IN ('pending', 'in_flight', 'delivered', 'dead', 'lost')),
    attempt_count   integer NOT NULL DEFAULT 0,
    max_attempts    integer NOT NULL CHECK (max_attempts > 0),
    next_attempt_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    lease_token     uuid,
    lease_until     timestamptz,
    last_error      text,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at    timestamptz,
    CHECK ((status = 'in_flight') = (lease_token IS NOT NULL)),
    CHECK ((status = 'in_flight') = (lease_until IS NOT NULL)),
    CHECK ((reason = 'replay') = (replay_of IS NOT NULL))
);

CREATE INDEX deliveries_due ON webhook_deliveries (next_attempt_at) WHERE status = 'pending';
CREATE INDEX deliveries_leased ON webhook_deliveries (lease_until) WHERE status = 'in_flight';
CREATE INDEX deliveries_by_event ON webhook_deliveries (event_id);
CREATE INDEX deliveries_by_status ON webhook_deliveries (status, created_at DESC);
CREATE INDEX deliveries_by_merchant ON webhook_deliveries (merchant_id, created_at DESC);

CREATE TABLE webhook_attempts (
    delivery_id      uuid NOT NULL REFERENCES webhook_deliveries (id),
    attempt          integer NOT NULL,
    -- 'abandoned' means the worker died or stalled before it could record a result.
    outcome          text NOT NULL DEFAULT 'in_flight'
                         CHECK (outcome IN ('in_flight', 'succeeded', 'failed', 'abandoned')),
    started_at       timestamptz NOT NULL DEFAULT clock_timestamp(),
    duration_ms      integer,
    response_status  integer,
    response_snippet text,
    error            text,
    PRIMARY KEY (delivery_id, attempt)
);
