-- Append-only double-entry ledger.
-- The database, not the application, guarantees that:
--   1. each transaction has at least two entries and debits equal credits,
--   2. nothing is ever changed or removed,
--   3. nothing is added to a transaction after it commits.

CREATE TABLE ledger_transactions (
    id          uuid PRIMARY KEY,
    merchant_id uuid NOT NULL REFERENCES merchants (id),
    payment_id  uuid NOT NULL REFERENCES payments (id),
    refund_id   uuid UNIQUE REFERENCES refunds (id),
    kind        text NOT NULL CHECK (kind IN ('authorise', 'capture', 'refund')),
    -- Stored once per transaction, so a transaction cannot mix currencies.
    currency    text NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    created_xid xid8 NOT NULL DEFAULT pg_current_xact_id(),
    created_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((kind = 'refund') = (refund_id IS NOT NULL))
);

-- A payment is authorised at most once and captured at most once, whatever the code does.
CREATE UNIQUE INDEX ledger_one_auth_and_capture
    ON ledger_transactions (payment_id, kind) WHERE kind IN ('authorise', 'capture');
CREATE INDEX ledger_transactions_by_payment ON ledger_transactions (payment_id);
CREATE INDEX ledger_transactions_by_merchant ON ledger_transactions (merchant_id, created_at);

CREATE TABLE ledger_entries (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id uuid NOT NULL REFERENCES ledger_transactions (id),
    account        text NOT NULL CHECK (account IN
                       ('customer_hold', 'pending_capture', 'gateway_cash', 'merchant_payable')),
    direction      text NOT NULL CHECK (direction IN ('debit', 'credit')),
    amount         bigint NOT NULL CHECK (amount > 0)
);

CREATE INDEX ledger_entries_by_transaction ON ledger_entries (transaction_id);

CREATE FUNCTION reject_ledger_change() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'the ledger is append-only: % on % is not allowed', TG_OP, TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$;

CREATE TRIGGER ledger_transactions_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
    ON ledger_transactions FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_change();
CREATE TRIGGER ledger_entries_append_only BEFORE UPDATE OR DELETE OR TRUNCATE
    ON ledger_entries FOR EACH STATEMENT EXECUTE FUNCTION reject_ledger_change();

CREATE FUNCTION set_ledger_xid() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    NEW.created_xid := pg_current_xact_id();  -- ignore any value supplied by the caller
    RETURN NEW;
END $$;

CREATE TRIGGER ledger_transactions_xid BEFORE INSERT ON ledger_transactions
    FOR EACH ROW EXECUTE FUNCTION set_ledger_xid();

CREATE FUNCTION reject_late_ledger_entry() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM ledger_transactions
        WHERE id = NEW.transaction_id AND created_xid = pg_current_xact_id()
    ) THEN
        RAISE EXCEPTION 'ledger transaction % is already closed', NEW.transaction_id
            USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

CREATE TRIGGER ledger_entries_same_transaction BEFORE INSERT ON ledger_entries
    FOR EACH ROW EXECUTE FUNCTION reject_late_ledger_entry();

-- Deferred, so it runs at COMMIT once all of a transaction's entries are present.
CREATE FUNCTION check_ledger_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    checked_id  uuid;
    entry_count bigint;
    net         numeric;
BEGIN
    IF TG_TABLE_NAME = 'ledger_entries' THEN
        checked_id := NEW.transaction_id;
    ELSE
        checked_id := NEW.id;
    END IF;
    SELECT count(*), coalesce(sum(CASE direction WHEN 'debit' THEN amount ELSE -amount END), 0)
      INTO entry_count, net
      FROM ledger_entries WHERE transaction_id = checked_id;
    IF entry_count < 2 OR net <> 0 THEN
        RAISE EXCEPTION 'ledger transaction % is unbalanced (% entries, net %)',
            checked_id, entry_count, net USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

-- On transactions: catches one that has no entries at all.
CREATE CONSTRAINT TRIGGER ledger_transactions_balanced AFTER INSERT ON ledger_transactions
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_ledger_balanced();
-- On entries: catches one added after SET CONSTRAINTS ... IMMEDIATE already ran the check above.
CREATE CONSTRAINT TRIGGER ledger_entries_balanced AFTER INSERT ON ledger_entries
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION check_ledger_balanced();
