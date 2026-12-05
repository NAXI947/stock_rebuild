SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

-- Versioned exit thresholds per simulated v2.2 account. A submitted set waits as SCHEDULED and the
-- worker applies it in that account's 09:00 premarket event on or after effective_date.
CREATE TABLE IF NOT EXISTS exit_parameter_sets (
    ns text NOT NULL,
    version integer NOT NULL CHECK (version >= 1),
    status text NOT NULL CHECK (status IN ('SCHEDULED','APPLIED','SUPERSEDED','CANCELLED')),
    parameters jsonb NOT NULL,
    sha256 text NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    reason text NOT NULL CHECK (length(reason) BETWEEN 1 AND 200),
    operator text NOT NULL,
    submitted_at timestamptz NOT NULL,
    effective_date date NOT NULL,
    applied_at timestamptz,
    cancelled_at timestamptz,
    PRIMARY KEY (ns, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS exit_parameter_sets_one_scheduled
    ON exit_parameter_sets (ns) WHERE status = 'SCHEDULED';