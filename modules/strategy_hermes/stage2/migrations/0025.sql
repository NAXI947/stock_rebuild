SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

ALTER TABLE report_summaries
    ADD COLUMN IF NOT EXISTS market_evidence jsonb,
    ADD COLUMN IF NOT EXISTS market_scope jsonb,
    ADD COLUMN IF NOT EXISTS source_observed_at text,
    ADD COLUMN IF NOT EXISTS recommended_etfs jsonb;

CREATE OR REPLACE FUNCTION stock_v4_stage2.extract_report_recommended_etfs(payload jsonb)
RETURNS jsonb
LANGUAGE sql
IMMUTABLE
AS $$
    SELECT COALESCE(
        (SELECT jsonb_agg(DISTINCT code ORDER BY code)
         FROM (
             SELECT jsonb_object_keys(
                 CASE WHEN jsonb_typeof(payload->'candidates') = 'object'
                      THEN payload->'candidates'
                      ELSE '{}'::jsonb END
             ) AS code
             UNION
             SELECT jsonb_array_elements_text(
                 CASE WHEN jsonb_typeof(s.value->'representatives') = 'array'
                      THEN s.value->'representatives'
                      ELSE '[]'::jsonb END
             ) AS code
             FROM jsonb_each(
                 CASE
                     WHEN jsonb_typeof(payload #> '{input_meta,etf_recommendations,sectors}') = 'object'
                         THEN payload #> '{input_meta,etf_recommendations,sectors}'
                     WHEN jsonb_typeof(payload #> '{input_meta,penetration,sectors}') = 'object'
                         THEN payload #> '{input_meta,penetration,sectors}'
                     ELSE '{}'::jsonb
                 END
             ) s
         ) codes),
        '[]'::jsonb
    );
$$;

CREATE OR REPLACE FUNCTION stock_v4_stage2.sync_report_summary()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = stock_v4_stage2, pg_catalog
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.kind = 'report' THEN
            DELETE FROM stock_v4_stage2.report_summaries
            WHERE ns = OLD.ns AND id = OLD.id;
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.kind = 'report' THEN
        INSERT INTO stock_v4_stage2.report_summaries (
            ns, id, at, body, rotation_window,
            market_evidence, market_scope, source_observed_at, recommended_etfs
        )
        VALUES (
            NEW.ns,
            NEW.id,
            NEW.at,
            NEW.payload - 'input_meta'::text,
            NEW.payload #> '{input_meta,rotation_window}',
            NEW.payload #> '{input_meta,octop,market_evidence}',
            NEW.payload #> '{input_meta,market_scope}',
            NEW.payload #>> '{input_meta,source_observed_at}',
            stock_v4_stage2.extract_report_recommended_etfs(NEW.payload)
        )
        ON CONFLICT (ns, id) DO UPDATE SET
            at = EXCLUDED.at,
            body = EXCLUDED.body,
            rotation_window = EXCLUDED.rotation_window,
            market_evidence = EXCLUDED.market_evidence,
            market_scope = EXCLUDED.market_scope,
            source_observed_at = EXCLUDED.source_observed_at,
            recommended_etfs = EXCLUDED.recommended_etfs;
    END IF;
    RETURN NEW;
END;
$$;

SET LOCAL statement_timeout TO '180s';
INSERT INTO report_summaries (
    ns, id, at, body, rotation_window,
    market_evidence, market_scope, source_observed_at, recommended_etfs
)
SELECT
    ns,
    id,
    at,
    payload - 'input_meta'::text,
    payload #> '{input_meta,rotation_window}',
    payload #> '{input_meta,octop,market_evidence}',
    payload #> '{input_meta,market_scope}',
    payload #>> '{input_meta,source_observed_at}',
    stock_v4_stage2.extract_report_recommended_etfs(payload)
FROM events
WHERE kind = 'report'
ON CONFLICT (ns, id) DO UPDATE SET
    at = EXCLUDED.at,
    body = EXCLUDED.body,
    rotation_window = EXCLUDED.rotation_window,
    market_evidence = EXCLUDED.market_evidence,
    market_scope = EXCLUDED.market_scope,
    source_observed_at = EXCLUDED.source_observed_at,
    recommended_etfs = EXCLUDED.recommended_etfs;
