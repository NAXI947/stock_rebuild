CREATE TABLE IF NOT EXISTS v22_cutover_steps (
    ns text NOT NULL, batch text NOT NULL, step text NOT NULL,
    input_sha text NOT NULL, before_sha text NOT NULL, after_sha text NOT NULL,
    business_receipts bigint NOT NULL,
    changes jsonb NOT NULL, applied_revision bigint NOT NULL, reversed_revision bigint,
    PRIMARY KEY (ns, batch, step)
);
