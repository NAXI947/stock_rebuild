-- D4: asynchronous report enrichment decoupled from the trading publish transaction.
-- Never alters native_round_jobs columns; replay and rollback invariants stay intact.
CREATE TABLE IF NOT EXISTS report_enrichments (
    ns text NOT NULL,
    report_id text NOT NULL,
    render_version text NOT NULL DEFAULT 'report-enrichment-v1',
    status text NOT NULL CHECK (status IN ('PENDING', 'RUNNING', 'READY', 'FAILED')),
    lease_token uuid,
    lease_until timestamptz,
    retries integer NOT NULL DEFAULT 0,
    max_retries integer NOT NULL DEFAULT 3,
    frozen_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb,
    content jsonb,
    error_code text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    completed_at timestamptz,
    PRIMARY KEY (ns, report_id, render_version)
);
CREATE INDEX IF NOT EXISTS report_enrichments_pending_idx
    ON report_enrichments (ns, status, lease_until);
