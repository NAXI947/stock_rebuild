-- D2: 首仓买点机会登记与逐帧规则检查明细（独立表，不修改既有表结构）
CREATE TABLE IF NOT EXISTS entry_opportunities (
    ns text NOT NULL,
    opportunity_id text NOT NULL,
    trade_date date NOT NULL,
    report_id text,
    order_id text,
    etf text NOT NULL,
    sector_id text,
    entry_path text NOT NULL,
    slot text,
    regime text,
    buy_priority integer,
    anchor_price text,
    cap_price text,
    policy_version integer,
    baseline_id text,
    guard_mode text NOT NULL,
    final_state text NOT NULL,
    final_reason text,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    body jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (ns, opportunity_id)
);

CREATE INDEX IF NOT EXISTS entry_opportunities_day_etf_idx
    ON entry_opportunities (ns, trade_date, etf);

CREATE TABLE IF NOT EXISTS entry_checks (
    ns text NOT NULL,
    opportunity_id text NOT NULL,
    variant_id text NOT NULL,
    rule_id text NOT NULL,
    event_id text NOT NULL,
    checked_at timestamptz NOT NULL,
    verdict text NOT NULL,
    reason text,
    body jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (ns, opportunity_id, variant_id, rule_id, event_id)
);

CREATE INDEX IF NOT EXISTS entry_checks_checked_at_idx
    ON entry_checks (ns, checked_at);
