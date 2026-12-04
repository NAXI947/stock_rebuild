SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

-- News plan P2: OCTOP-triggered news windows, scored items and per-sector news heat.
-- Heat is stored and displayed only; no round, order or exit reads these tables in P2.
-- Rows older than 180 days are removed by the worker news lane (docs/news-pipeline.md).
CREATE TABLE IF NOT EXISTS news_windows (
    ns text NOT NULL,
    window_id uuid NOT NULL,
    trade_date date NOT NULL,
    window_name text NOT NULL CHECK (window_name IN ('N0', 'N1', 'N2', 'N3', 'N4', 'N5')),
    state text NOT NULL CHECK (state IN ('QUEUED', 'COLLECTING', 'READY', 'PUBLISHED', 'FAILED')),
    since timestamptz NOT NULL,
    cutoff timestamptz,
    deadline timestamptz NOT NULL,
    parts integer NOT NULL DEFAULT 0 CHECK (parts >= 0),
    parts_done integer NOT NULL DEFAULT 0 CHECK (parts_done >= 0),
    scoring text CHECK (scoring IN ('MODEL', 'PROGRAM_ONLY', 'EMPTY')),
    error_code text,
    stats jsonb NOT NULL DEFAULT '{}'::jsonb,
    payload jsonb,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    collected_at timestamptz,
    published_at timestamptz,
    PRIMARY KEY (ns, window_id),
    UNIQUE (ns, trade_date, window_name)
);
CREATE INDEX IF NOT EXISTS news_windows_state ON news_windows (ns, state, created_at);

CREATE TABLE IF NOT EXISTS news_items (
    ns text NOT NULL,
    item_id text NOT NULL,
    source text NOT NULL CHECK (source IN ('kpl096', 'kpl095', 'kpl097', 'mx')),
    window_id uuid NOT NULL,
    published_at timestamptz NOT NULL,
    fetched_at timestamptz NOT NULL,
    title text NOT NULL,
    content text NOT NULL,
    stocks jsonb NOT NULL,
    candidates jsonb NOT NULL,
    hot_val bigint,
    batch_id text,
    PRIMARY KEY (ns, item_id),
    FOREIGN KEY (ns, window_id) REFERENCES news_windows (ns, window_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS news_items_published ON news_items (ns, published_at);

CREATE TABLE IF NOT EXISTS news_scores (
    ns text NOT NULL,
    item_id text NOT NULL,
    window_id uuid NOT NULL,
    status text NOT NULL CHECK (status IN ('SCORED', 'UNSCORED', 'REJECTED')),
    polarity text CHECK (polarity IN ('+', '-', '0')),
    strength integer CHECK (strength BETWEEN 1 AND 5),
    novelty text CHECK (novelty IN ('F', 'U', 'S')),
    horizon text CHECK (horizon IN ('I', 'D', 'W')),
    event_type text,
    sectors jsonb NOT NULL DEFAULT '[]'::jsonb,
    reason text,
    prompt_version text NOT NULL,
    scored_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, item_id),
    FOREIGN KEY (ns, item_id) REFERENCES news_items (ns, item_id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS sector_news_heat (
    ns text NOT NULL,
    window_id uuid NOT NULL,
    trade_date date NOT NULL,
    window_name text NOT NULL,
    sector_id text NOT NULL,
    name text,
    heat_pos numeric NOT NULL,
    heat_neg numeric NOT NULL,
    heat_rank integer,
    heat_change numeric,
    items integer NOT NULL,
    news_refs jsonb NOT NULL,
    params_version text NOT NULL,
    computed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, window_id, sector_id),
    FOREIGN KEY (ns, window_id) REFERENCES news_windows (ns, window_id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS sector_news_heat_day ON sector_news_heat (ns, trade_date, window_name);

-- System-side MX usage only; the shared key's manual use by my-stock is not visible here.
CREATE TABLE IF NOT EXISTS mx_daily_usage (
    ns text NOT NULL,
    usage_date date NOT NULL,
    requests integer NOT NULL DEFAULT 0 CHECK (requests >= 0),
    ok integer NOT NULL DEFAULT 0 CHECK (ok >= 0),
    failures integer NOT NULL DEFAULT 0 CHECK (failures >= 0),
    disabled_reason text,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, usage_date)
);