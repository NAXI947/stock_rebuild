SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

-- News plan P1: every chosen or READY ETF of an entry sector per committed round, and its later outcome.
-- Rows are projected after the close from committed reports; the publication path is unchanged.
CREATE TABLE IF NOT EXISTS candidate_rounds (
    ns text NOT NULL,
    report_id text NOT NULL,
    engine text NOT NULL,
    trade_date date NOT NULL,
    slot text NOT NULL,
    published_at timestamptz NOT NULL,
    version text NOT NULL,
    candidates integer NOT NULL CHECK (candidates >= 0),
    projected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, report_id, engine)
);

CREATE TABLE IF NOT EXISTS candidate_scores (
    ns text NOT NULL,
    report_id text NOT NULL,
    engine text NOT NULL,
    sector_id text NOT NULL,
    etf text NOT NULL,
    trade_date date NOT NULL,
    slot text NOT NULL,
    published_at timestamptz NOT NULL,
    phase text NOT NULL,
    selected boolean NOT NULL,
    queued boolean NOT NULL,
    queue_position integer,
    valid_rank integer,
    submitted_rank integer,
    warning text,
    demotion text,
    demotion_source text CHECK (demotion_source IN ('RECORDED', 'SHADOW')),
    reference_price numeric,
    quote_observed_at timestamptz,
    features jsonb NOT NULL,
    PRIMARY KEY (ns, report_id, engine, sector_id, etf),
    FOREIGN KEY (ns, report_id, engine) REFERENCES candidate_rounds (ns, report_id, engine)
);
CREATE INDEX IF NOT EXISTS candidate_scores_day ON candidate_scores (ns, engine, trade_date);

CREATE TABLE IF NOT EXISTS candidate_outcomes (
    ns text NOT NULL,
    report_id text NOT NULL,
    engine text NOT NULL,
    sector_id text NOT NULL,
    etf text NOT NULL,
    label_version text NOT NULL,
    status text NOT NULL CHECK (status IN ('PARTIAL', 'COMPLETE', 'NO_BAR')),
    sessions integer NOT NULL,
    r_t1_open numeric,
    r_t1_close numeric,
    r_3d_max numeric,
    r_3d_min numeric,
    r_last_close numeric,
    touch_first text CHECK (touch_first IN ('TARGET', 'STOP', 'BOTH', 'TIMEOUT')),
    touch_session integer,
    account_status text,
    labeled_at timestamptz NOT NULL,
    PRIMARY KEY (ns, report_id, engine, sector_id, etf, label_version),
    FOREIGN KEY (ns, report_id, engine, sector_id, etf)
        REFERENCES candidate_scores (ns, report_id, engine, sector_id, etf)
);
