-- D0: persist 10-stage publish timing without altering native_round_jobs columns
-- (keeps old-image INSERT and migration row-equality invariants intact).
CREATE TABLE IF NOT EXISTS native_round_publish_metrics (
    ns text NOT NULL,
    run_id uuid NOT NULL,
    trade_date date NOT NULL,
    slot text NOT NULL,
    attempt integer NOT NULL DEFAULT 1,
    submit_mode text,
    submitted_at timestamptz,
    publish_claimed_at timestamptz,
    published_at timestamptz,
    queue_busy_count integer NOT NULL DEFAULT 0,
    report_id text,
    result_state text,
    error_code text,
    publish_seconds jsonb NOT NULL DEFAULT '{}'::jsonb,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, run_id)
);
CREATE INDEX IF NOT EXISTS native_round_publish_metrics_day
    ON native_round_publish_metrics (ns, trade_date, slot);
