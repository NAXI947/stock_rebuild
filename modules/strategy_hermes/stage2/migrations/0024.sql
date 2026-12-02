SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

CREATE TABLE IF NOT EXISTS report_summaries (
    ns text NOT NULL,
    id text NOT NULL,
    at text NOT NULL,
    body jsonb NOT NULL,
    rotation_window jsonb,
    PRIMARY KEY (ns, id)
);
CREATE INDEX IF NOT EXISTS report_summaries_chronology
    ON report_summaries (ns, at DESC, id DESC);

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
        INSERT INTO stock_v4_stage2.report_summaries (ns, id, at, body, rotation_window)
        VALUES (
            NEW.ns,
            NEW.id,
            NEW.at,
            NEW.payload - 'input_meta'::text,
            NEW.payload #> '{input_meta,rotation_window}'
        )
        ON CONFLICT (ns, id) DO UPDATE SET
            at = EXCLUDED.at,
            body = EXCLUDED.body,
            rotation_window = EXCLUDED.rotation_window;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS events_sync_report_summary ON events;
CREATE TRIGGER events_sync_report_summary
    AFTER INSERT OR UPDATE OF at, payload OR DELETE ON events
    FOR EACH ROW
    EXECUTE FUNCTION stock_v4_stage2.sync_report_summary();

SET LOCAL statement_timeout TO '180s';
INSERT INTO report_summaries (ns, id, at, body, rotation_window)
SELECT ns, id, at, payload - 'input_meta'::text, payload #> '{input_meta,rotation_window}'
FROM events
WHERE kind = 'report'
ON CONFLICT (ns, id) DO UPDATE SET
    at = EXCLUDED.at,
    body = EXCLUDED.body,
    rotation_window = EXCLUDED.rotation_window;
