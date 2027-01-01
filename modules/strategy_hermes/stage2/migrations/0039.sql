-- D5: minute opportunity scans and isolated OCTOP light rounds (10:05/11:05/13:35/14:50).
-- Light rounds NEVER write round_tasks, events(kind='report'), rotation or trading orders.
CREATE TABLE IF NOT EXISTS opportunity_scans (
    ns text NOT NULL,
    scan_id text NOT NULL,
    trade_date date NOT NULL,
    source_minute text NOT NULL,
    source_at timestamptz NOT NULL,
    content_digest text NOT NULL,
    mapping_version text,
    market_median_return text,
    coverage jsonb NOT NULL DEFAULT '{}'::jsonb,
    items jsonb NOT NULL DEFAULT '[]'::jsonb,
    diff_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, scan_id)
);
CREATE INDEX IF NOT EXISTS opportunity_scans_day_min_idx
    ON opportunity_scans (ns, trade_date, source_minute);

CREATE TABLE IF NOT EXISTS native_light_round_jobs (
    ns text NOT NULL,
    run_id uuid NOT NULL,
    trade_date date NOT NULL,
    slot text NOT NULL CHECK (slot IN ('10:05', '11:05', '13:35', '14:50')),
    mode text NOT NULL CHECK (mode IN ('INTER_ROUND_WATCH', 'EXIT_SIGNAL_WATCH')),
    state text NOT NULL CHECK (state IN ('QUEUED', 'PREPARING', 'READY', 'SUBMITTED', 'RECORDED', 'FAILED', 'SKIPPED')),
    lease_token uuid,
    expires_at timestamptz NOT NULL DEFAULT (clock_timestamp() + interval '5 minutes'),
    scan_id text,
    context jsonb,
    observations jsonb,
    observation_hash text,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, run_id),
    UNIQUE (ns, trade_date, slot)
);
