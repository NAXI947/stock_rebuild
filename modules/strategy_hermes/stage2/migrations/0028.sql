SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

-- The round's discovery record (including news-led candidates), copied at projection time so the
-- validation page no longer reads whole report payloads.
ALTER TABLE candidate_rounds ADD COLUMN IF NOT EXISTS discovery jsonb;