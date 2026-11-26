-- Find the oldest undelivered report or execution receipt for a single QQ account.
CREATE INDEX IF NOT EXISTS outbox_qq_execution_head ON outbox (ns, id)
    WHERE target='octop' AND state IN ('PENDING','SENDING')
      AND (starts_with(event_key,'report:') OR starts_with(event_key,'v22-execution:'));
