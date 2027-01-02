-- Research projections never own a trading foreign key.
ALTER TABLE native_light_round_jobs
 ADD COLUMN evidence_version text NOT NULL DEFAULT 'v1' CHECK (evidence_version IN ('v1','v2')),
 ALTER COLUMN expires_at SET DEFAULT (clock_timestamp()+interval '10 minutes');

CREATE TABLE shared_minute_demands (
 ns text NOT NULL, trade_date date NOT NULL, symbol text NOT NULL,
 asset text NOT NULL CHECK(asset IN ('ETF','STOCK')), consumer text NOT NULL,
 state text NOT NULL DEFAULT 'PENDING', attempts integer NOT NULL DEFAULT 0,
 next_attempt timestamptz NOT NULL DEFAULT now(), lease uuid, last_error text,
 PRIMARY KEY(ns,trade_date,symbol,consumer)
);
CREATE INDEX shared_minutes_due ON shared_minute_demands(ns,next_attempt) WHERE state='PENDING';
CREATE TABLE shared_minute_batches (
 ns text NOT NULL, trade_date date NOT NULL, request_key text NOT NULL, body jsonb NOT NULL,
 created_at timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(ns,trade_date,request_key)
);
CREATE TABLE research_round_metrics (
 ns text NOT NULL, kind text NOT NULL, run_id uuid NOT NULL, trade_date date NOT NULL,
 slot text NOT NULL, body jsonb NOT NULL, PRIMARY KEY(ns,kind,run_id)
);
CREATE TABLE research_review_links (
 ns text NOT NULL, formal_run_id uuid NOT NULL, light_run_id uuid NOT NULL,
 sector_id text NOT NULL, body jsonb NOT NULL, PRIMARY KEY(ns,formal_run_id,light_run_id,sector_id)
);
CREATE TABLE research_forecasts (
 id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY, ns text NOT NULL, kind text NOT NULL,
 run_id uuid NOT NULL, trade_date date NOT NULL, slot text NOT NULL, sector_id text NOT NULL,
 target_kind text NOT NULL, target_key text NOT NULL, schema_version text NOT NULL,
 submitted_at timestamptz NOT NULL, regime text NOT NULL, body jsonb NOT NULL,
 UNIQUE(ns,kind,run_id,sector_id,target_kind,target_key,schema_version)
);
CREATE INDEX research_by_day ON research_forecasts(ns,trade_date,slot,regime);
CREATE TABLE research_outcomes (
 forecast_id bigint REFERENCES research_forecasts(id), window_code text NOT NULL, evaluation_version text NOT NULL,
 state text NOT NULL, due_at timestamptz, revision integer NOT NULL DEFAULT 1, body jsonb NOT NULL,
 updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(forecast_id,window_code,evaluation_version)
);
CREATE INDEX research_due ON research_outcomes(state,due_at);
CREATE TABLE research_outcome_revisions (
 forecast_id bigint NOT NULL, window_code text NOT NULL, evaluation_version text NOT NULL,
 revision integer NOT NULL, state text NOT NULL, body jsonb NOT NULL,
 recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
 PRIMARY KEY(forecast_id,window_code,evaluation_version,revision)
);
CREATE FUNCTION research_track_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 INSERT INTO research_outcome_revisions(forecast_id,window_code,evaluation_version,revision,state,body)
 VALUES(NEW.forecast_id,NEW.window_code,NEW.evaluation_version,NEW.revision,NEW.state,NEW.body);
 RETURN NEW;
END $$;
CREATE TRIGGER research_track AFTER INSERT OR UPDATE ON research_outcomes
 FOR EACH ROW EXECUTE FUNCTION research_track_revision();
