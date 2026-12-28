-- 1. 扩展 strategy_policies，显式记录策略格式校验器版本（兼容既有 etf-policy-1 记录）
ALTER TABLE strategy_policies
    ADD COLUMN IF NOT EXISTS validator text NOT NULL DEFAULT 'etf-policy-1';

-- 2. 模块运行时策略表（单活 APPLIED / 单待回执 PENDING_ACK / 单预约 SCHEDULED）
CREATE TABLE IF NOT EXISTS module_runtime_policies (
    ns              text        NOT NULL,
    module_key      text        NOT NULL CHECK (module_key IN ('stock_penetration','stock_dual','news_discovery','qq_push')),
    version         integer     NOT NULL,
    status          text        NOT NULL CHECK (status IN ('APPLIED','SCHEDULED','SUPERSEDED','CANCELLED','PENDING_ACK','ACK_FAILED')),
    apply_mode      text        NOT NULL CHECK (apply_mode IN ('IMMEDIATE','PREMARKET')),
    config          jsonb       NOT NULL,
    digest          text        NOT NULL,
    preview_id      text        NOT NULL,
    claimed_by      text,
    attempt_id      text,
    lease_until     timestamptz,
    deferred        text,
    reason          text        NOT NULL,
    operator        text        NOT NULL DEFAULT 'workspace',
    submitted_at    timestamptz NOT NULL DEFAULT clock_timestamp(),
    effective_date  date,
    applied_at      timestamptz,
    cancelled_at    timestamptz,
    UNIQUE (ns, module_key, preview_id),
    PRIMARY KEY (ns, module_key, version)
);

CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_applied
    ON module_runtime_policies (ns, module_key)
    WHERE status = 'APPLIED';
CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_pending_ack
    ON module_runtime_policies (ns, module_key)
    WHERE status = 'PENDING_ACK';
CREATE UNIQUE INDEX IF NOT EXISTS module_policy_one_scheduled
    ON module_runtime_policies (ns, module_key)
    WHERE status = 'SCHEDULED';

-- 3. Worker 执行回执表（记录成功、失败及被丢弃的迟到回执）
CREATE TABLE IF NOT EXISTS module_runtime_receipts (
    ns              text        NOT NULL,
    module_key      text        NOT NULL,
    version         integer     NOT NULL,
    attempt_id      text        NOT NULL,
    worker_boot_id  text        NOT NULL,
    lane_state      text        NOT NULL CHECK (lane_state IN ('STOPPED','STARTING','ACTIVE','DRAINING','DRAINING_STUCK','INFRA_UNAVAILABLE')),
    outcome         text        NOT NULL CHECK (outcome IN ('APPLIED','ACK_FAILED','STALE_IGNORED')),
    detail          jsonb       NOT NULL DEFAULT '{}'::jsonb,
    acked_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (ns, module_key, version, attempt_id, worker_boot_id),
    FOREIGN KEY (ns, module_key, version)
        REFERENCES module_runtime_policies (ns, module_key, version)
);

-- Current executor health is separate from immutable receipt history.
CREATE TABLE IF NOT EXISTS module_lane_state (
    ns text NOT NULL, module_key text NOT NULL, worker_boot_id text NOT NULL,
    ready boolean NOT NULL, lane_state text NOT NULL, busy_since timestamptz,
    heartbeat timestamptz NOT NULL DEFAULT clock_timestamp(), PRIMARY KEY(ns,module_key)
);
CREATE TABLE IF NOT EXISTS module_late_results (
    ns text NOT NULL, module_key text NOT NULL, version integer NOT NULL,
    attempt_id text NOT NULL, worker_boot_id text NOT NULL,
    outcome text NOT NULL DEFAULT 'STALE_IGNORED', observed_at timestamptz DEFAULT clock_timestamp()
);
CREATE TABLE IF NOT EXISTS round_news_policy (
    ns text NOT NULL, trade_date date NOT NULL, version integer NOT NULL,
    mode text NOT NULL CHECK(mode IN ('off','shadow','on')), PRIMARY KEY(ns,trade_date)
);
CREATE TABLE IF NOT EXISTS module_bootstrap (
    ns text PRIMARY KEY, strategy_revision jsonb, qq_enabled boolean, qq_changed timestamptz, created_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Serialize even a late producer with the policy flip. Never touch Redis delivery.
CREATE OR REPLACE FUNCTION gate_qq_delivery() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    allowed boolean;
    activation timestamptz;
BEGIN
    IF NEW.target = 'octop' AND NEW.state = 'PENDING' THEN
        SELECT qq_enabled, qq_changed INTO allowed, activation FROM module_bootstrap
        WHERE ns=NEW.ns FOR SHARE;
        IF FOUND AND (NOT allowed OR
             (TG_OP='INSERT' AND transaction_timestamp() < activation)) THEN
            NEW.state := 'FAILED';
            NEW.error_code := 'SKIPPED_BY_POLICY';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE TRIGGER outbox_qq_gate BEFORE INSERT OR UPDATE OF state ON outbox
FOR EACH ROW EXECUTE FUNCTION gate_qq_delivery();
CREATE INDEX IF NOT EXISTS journal_opening_date ON strategy_journal(ns,at) WHERE opening IS NOT NULL;
