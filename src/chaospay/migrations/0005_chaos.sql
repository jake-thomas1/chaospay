-- Seeded fault injection.

ALTER TABLE merchants
    ADD COLUMN chaos_profile jsonb NOT NULL DEFAULT '{}',
    ADD COLUMN chaos_seed    bigint NOT NULL DEFAULT 0;

-- An out-of-order webhook waits here until a later event for the same payment has
-- been delivered, or until this time passes.
ALTER TABLE webhook_deliveries ADD COLUMN held_until timestamptz;

-- How many times each operation was tried per order. Fault decisions use this
-- count, not wall-clock time or request order, so they repeat from run to run.
CREATE TABLE chaos_counters (
    merchant_id uuid NOT NULL REFERENCES merchants (id),
    scope       text NOT NULL,
    count       integer NOT NULL,
    PRIMARY KEY (merchant_id, scope)
);

-- Every fault that was injected, so a test report can explain itself.
CREATE TABLE chaos_log (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    merchant_id     uuid NOT NULL REFERENCES merchants (id),
    order_reference text NOT NULL,
    fault           text NOT NULL,
    target          text NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX chaos_log_by_order ON chaos_log (merchant_id, order_reference);
