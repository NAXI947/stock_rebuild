-- Paper trading only. No foreign keys into broker, v22 accounts or tracking instructions.
CREATE TABLE IF NOT EXISTS stk_dual_accounts (
    ns text NOT NULL, experiment text NOT NULL, track text NOT NULL CHECK (track IN ('PURE','FUSED')),
    revision bigint NOT NULL DEFAULT 0, body jsonb NOT NULL, updated_at timestamptz NOT NULL,
    PRIMARY KEY (ns, experiment, track)
);
CREATE TABLE IF NOT EXISTS stk_dual_frames (
    ns text NOT NULL, experiment text NOT NULL, frame_key text NOT NULL,
    report_fk bigint, day date NOT NULL, decision_at timestamptz NOT NULL,
    regime text NOT NULL, summary jsonb NOT NULL, ranks jsonb NOT NULL,
    PRIMARY KEY(ns,experiment,frame_key),
    FOREIGN KEY(ns,report_fk) REFERENCES stk_pen_reports(ns,id)
);
CREATE INDEX IF NOT EXISTS stk_dual_frame_time ON stk_dual_frames(ns,experiment,decision_at DESC);
CREATE INDEX IF NOT EXISTS stk_dual_frame_report ON stk_dual_frames(ns,experiment,report_fk,decision_at DESC);
CREATE TABLE IF NOT EXISTS stk_dual_events (
    ns text NOT NULL, experiment text NOT NULL, track text NOT NULL, frame_key text NOT NULL,
    seq integer NOT NULL, occurred_at timestamptz NOT NULL, body jsonb NOT NULL,
    PRIMARY KEY(ns,experiment,track,frame_key,seq),
    FOREIGN KEY(ns,experiment,track) REFERENCES stk_dual_accounts(ns,experiment,track),
    FOREIGN KEY(ns,experiment,frame_key) REFERENCES stk_dual_frames(ns,experiment,frame_key)
);
CREATE INDEX IF NOT EXISTS stk_dual_event_time ON stk_dual_events(ns,experiment,occurred_at DESC);
CREATE TABLE IF NOT EXISTS stk_dual_daily (
    ns text NOT NULL, experiment text NOT NULL, track text NOT NULL, day date NOT NULL,
    observed_at timestamptz NOT NULL, body jsonb NOT NULL,
    PRIMARY KEY(ns,experiment,track,day),
    FOREIGN KEY(ns,experiment,track) REFERENCES stk_dual_accounts(ns,experiment,track)
);
CREATE INDEX IF NOT EXISTS stk_pen_observation_lookup ON stk_pen_observations
    (ns,trade_date,dataset,symbol,source_at DESC,available_at DESC);
CREATE INDEX IF NOT EXISTS stk_dual_request_time ON collection_requests(started_at DESC)
    WHERE source='tickflow:dual:DEPTH';
CREATE INDEX IF NOT EXISTS stk_dual_stock_feed ON supplier_market_batches(collected_at DESC)
    WHERE provider='tickflow' AND endpoint='stock_quotes';
CREATE INDEX IF NOT EXISTS stk_dual_report_frames ON stk_dual_frames(ns,experiment,day,decision_at DESC)
    WHERE report_fk IS NOT NULL;
CREATE INDEX IF NOT EXISTS stk_dual_lookup ON stk_pen_reports(ns,trade_date,mode,planned_at DESC);
