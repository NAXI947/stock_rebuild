-- Never backfill account bodies or historical receipts.
CREATE TABLE IF NOT EXISTS strategy_policies (
    ns text NOT NULL, version bigint NOT NULL, status text NOT NULL
        CHECK(status IN ('SCHEDULED','CANCELLED','APPLIED','SUPERSEDED')),
    policy jsonb NOT NULL, digest text NOT NULL, preview_id text NOT NULL, revision text NOT NULL,
    reason text NOT NULL, operator text NOT NULL, submitted_at timestamptz NOT NULL,
    effective_date date NOT NULL, effective_at timestamptz, applied_at timestamptz,
    cancelled_at timestamptz, deferred text,
    PRIMARY KEY(ns,version), UNIQUE(ns,preview_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS strategy_policy_status ON strategy_policies(ns,status)
    WHERE status IN ('APPLIED','SCHEDULED');
CREATE TABLE IF NOT EXISTS strategy_shadows (
    ns text NOT NULL, event_id text NOT NULL, rule_id text NOT NULL, etf text NOT NULL,
    occurred_at timestamptz NOT NULL, digest text NOT NULL, body jsonb NOT NULL,
    PRIMARY KEY(ns,event_id,rule_id,etf)
);
CREATE INDEX IF NOT EXISTS strategy_shadow_time ON strategy_shadows(ns,occurred_at,rule_id);
CREATE TABLE IF NOT EXISTS strategy_journal (
    ns text NOT NULL, seq bigint GENERATED ALWAYS AS IDENTITY, event_id text NOT NULL,
    at timestamptz NOT NULL, kind text NOT NULL, event jsonb NOT NULL, opening jsonb,
    recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(), state_digest text,
    PRIMARY KEY(ns,seq), UNIQUE(ns,event_id)
);
CREATE INDEX IF NOT EXISTS strategy_journal_day ON strategy_journal(ns,at,seq);
CREATE TABLE IF NOT EXISTS strategy_simulations (
    ns text NOT NULL, id text NOT NULL, owner text NOT NULL, request_key text NOT NULL,
    status text NOT NULL CHECK(status IN
        ('QUEUED','RUNNING','SUCCEEDED','FAILED','CANCEL_REQUESTED','CANCELLED')),
    spec jsonb NOT NULL, result jsonb, error text, lease text, lease_until timestamptz,
    attempts int NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY(ns,id), UNIQUE(ns,owner,request_key)
);
CREATE INDEX IF NOT EXISTS strategy_simulation_queue ON strategy_simulations(ns,status,created_at);
