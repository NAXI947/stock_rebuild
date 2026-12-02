CREATE TABLE IF NOT EXISTS qmt_live_snapshots (
    ns text NOT NULL,
    account_alias text NOT NULL,
    snapshot_at timestamptz NOT NULL,
    reported_at timestamptz NOT NULL,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    body jsonb NOT NULL,
    PRIMARY KEY (ns, account_alias)
);
CREATE INDEX IF NOT EXISTS qmt_live_snapshots_time ON qmt_live_snapshots(ns, snapshot_at DESC);
