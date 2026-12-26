CREATE TABLE IF NOT EXISTS stk_pen_exit_parameter_sets (
    ns text NOT NULL, version integer NOT NULL CHECK (version > 0),
    status text NOT NULL CHECK (status IN ('SCHEDULED','APPLIED','SUPERSEDED','CANCELLED')),
    parameters jsonb NOT NULL, sha256 text NOT NULL, reason text NOT NULL,
    operator text NOT NULL, submitted_at timestamptz NOT NULL, effective_date date NOT NULL,
    applied_at timestamptz, cancelled_at timestamptz, preview_id text NOT NULL,
    PRIMARY KEY(ns,version), UNIQUE(ns,preview_id)
);
CREATE UNIQUE INDEX IF NOT EXISTS stk_pen_one_version
    ON stk_pen_exit_parameter_sets(ns,status) WHERE status IN ('APPLIED','SCHEDULED');
ALTER TABLE stk_pen_sim_exits ADD COLUMN IF NOT EXISTS stock_version integer;
ALTER TABLE stk_pen_sim_exits ADD COLUMN IF NOT EXISTS stock_regime text;
