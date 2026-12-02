CREATE TABLE IF NOT EXISTS actual_fee_rules (
  ns TEXT PRIMARY KEY,
  updated_at TIMESTAMPTZ NOT NULL DEFAULT clock_timestamp(),
  body JSONB NOT NULL
);
