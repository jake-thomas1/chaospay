-- Merchants, payments and refunds.
-- Every amount is a bigint count of minor units (cents, paise, yen).

CREATE TABLE merchants (
    id             uuid PRIMARY KEY,
    name           text NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    api_key_hash   bytea NOT NULL UNIQUE CHECK (length(api_key_hash) = 32),
    webhook_url    text,
    -- Kept readable because HMAC signing needs the original value.
    webhook_secret text NOT NULL,
    created_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE payments (
    id              uuid PRIMARY KEY,
    merchant_id     uuid NOT NULL REFERENCES merchants (id),
    order_reference text NOT NULL CHECK (length(order_reference) BETWEEN 1 AND 100),
    -- 1 for the first payment made for an order, 2 for the second, and so on.
    order_attempt   integer NOT NULL CHECK (order_attempt > 0),
    amount          bigint NOT NULL CHECK (amount BETWEEN 1 AND 100000000000),
    currency        text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    payment_method  text NOT NULL,
    status          text NOT NULL,
    captured_amount bigint NOT NULL DEFAULT 0,
    refunded_amount bigint NOT NULL DEFAULT 0,
    version         integer NOT NULL DEFAULT 1,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at      timestamptz NOT NULL DEFAULT clock_timestamp(),
    -- The status and the amounts can never disagree.
    CONSTRAINT payments_status_matches_amounts CHECK (
        CASE status
            WHEN 'created'            THEN captured_amount = 0 AND refunded_amount = 0
            WHEN 'authorised'         THEN captured_amount = 0 AND refunded_amount = 0
            WHEN 'declined'           THEN captured_amount = 0 AND refunded_amount = 0
            WHEN 'captured'           THEN captured_amount = amount AND refunded_amount = 0
            WHEN 'partially_refunded' THEN captured_amount = amount
                                       AND refunded_amount > 0
                                       AND refunded_amount < captured_amount
            WHEN 'refunded'           THEN captured_amount = amount
                                       AND refunded_amount = captured_amount
            ELSE false
        END
    )
);

CREATE INDEX payments_by_order ON payments (merchant_id, order_reference);
CREATE INDEX payments_recent ON payments (created_at DESC);

CREATE TABLE refunds (
    id         uuid PRIMARY KEY,
    payment_id uuid NOT NULL REFERENCES payments (id),
    amount     bigint NOT NULL CHECK (amount > 0),
    created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX refunds_by_payment ON refunds (payment_id);

-- A second line of defence behind the state machine in Python: even a buggy or
-- hand-written UPDATE cannot move a payment along an illegal path.
CREATE FUNCTION enforce_payment_transition() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF (NEW.id, NEW.merchant_id, NEW.order_reference, NEW.amount, NEW.currency)
       IS DISTINCT FROM
       (OLD.id, OLD.merchant_id, OLD.order_reference, OLD.amount, OLD.currency) THEN
        RAISE EXCEPTION 'payment identity and amount are immutable'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.version <> OLD.version + 1 THEN
        RAISE EXCEPTION 'payment version must increase by exactly one'
            USING ERRCODE = 'check_violation';
    END IF;
    IF NOT (
        (OLD.status = 'created'            AND NEW.status IN ('authorised', 'declined')) OR
        (OLD.status = 'authorised'         AND NEW.status = 'captured') OR
        (OLD.status = 'captured'           AND NEW.status IN ('partially_refunded', 'refunded')) OR
        (OLD.status = 'partially_refunded' AND NEW.status IN ('partially_refunded', 'refunded'))
    ) THEN
        RAISE EXCEPTION 'illegal payment transition % -> %', OLD.status, NEW.status
            USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.refunded_amount < OLD.refunded_amount THEN
        RAISE EXCEPTION 'refunded amount cannot decrease' USING ERRCODE = 'check_violation';
    END IF;
    NEW.updated_at := clock_timestamp();
    RETURN NEW;
END $$;

CREATE TRIGGER payments_transition BEFORE UPDATE ON payments
    FOR EACH ROW EXECUTE FUNCTION enforce_payment_transition();
