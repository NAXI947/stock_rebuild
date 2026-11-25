ALTER TABLE supplier_etf_catalog
    ALTER COLUMN index_code DROP NOT NULL,
    ADD COLUMN display_name text,
    ADD COLUMN display_name_batch_id text REFERENCES supplier_batches;

UPDATE supplier_etf_catalog
SET display_name = regexp_replace(reference_data->>'csname', '^[[:space:]]+|[[:space:]]+$', '', 'g'),
    display_name_batch_id = batch_id
WHERE jsonb_typeof(reference_data->'csname') = 'string'
    AND reference_data->>'csname' ~ '[^[:space:]]';

CREATE INDEX supplier_etf_batch_latest
    ON supplier_batches (collected_at DESC, batch_id DESC) WHERE api = 'etf_basic';
