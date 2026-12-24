-- True for deliveries that must arrive in event order. Late, held-back, duplicate,
-- lost and replayed deliveries are out of sequence on purpose and block nothing.
ALTER TABLE webhook_deliveries ADD COLUMN in_sequence boolean NOT NULL DEFAULT false;

-- Results sent in by the command-line runner, shown on the dashboard.
CREATE TABLE test_suites (
    id          uuid PRIMARY KEY,
    shop_name   text NOT NULL CHECK (length(shop_name) BETWEEN 1 AND 100),
    seed        bigint NOT NULL,
    status      text NOT NULL DEFAULT 'running'
                    CHECK (status IN ('running', 'passed', 'failed', 'error')),
    started_at  timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    CHECK ((status = 'running') = (finished_at IS NULL))
);

CREATE INDEX test_suites_recent ON test_suites (started_at DESC);

CREATE TABLE test_results (
    suite_id    uuid NOT NULL REFERENCES test_suites (id),
    scenario    text NOT NULL,
    position    integer NOT NULL,
    merchant_id uuid NOT NULL REFERENCES merchants (id),
    verdict     text NOT NULL CHECK (verdict IN ('passed', 'failed', 'error')),
    report      jsonb NOT NULL,
    PRIMARY KEY (suite_id, scenario)
);
