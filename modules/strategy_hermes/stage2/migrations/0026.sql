-- 2026-12-03: LEFT/RIGHT sector return moves to Tushare SW2021; Kaipanla 046
-- members remain only for the hot-sector page join. Project each complete saved
-- member batch to compact symbols once, instead of re-reading full quote pages.
CREATE TABLE kaipanla_board_member_sets (
    plate_id text NOT NULL CHECK (plate_id ~ '^[0-9]{6}$'),
    member_date date NOT NULL,
    reported_total integer NOT NULL CHECK (reported_total BETWEEN 1 AND 10000),
    source_batches jsonb NOT NULL,
    available_at timestamptz NOT NULL,
    PRIMARY KEY (plate_id, member_date)
);
-- The member foreign key is added after the one-time backfill below, which
-- validates it in a single pass instead of a per-row trigger check.
CREATE TABLE kaipanla_board_members (
    plate_id text NOT NULL,
    member_date date NOT NULL,
    symbol text NOT NULL CHECK (symbol ~ '^[0-9]{6}$'),
    PRIMARY KEY (plate_id, member_date, symbol)
);
CREATE INDEX supplier_market_batches_kaipanla_046 ON supplier_market_batches
    ((scope->>'Date'), (scope->>'PlateID')) WHERE provider='kaipanla' AND endpoint='046';

-- The data coverage calendar also counts the saved SW2021 industry daily rows
-- (the LEFT sector input). Same projection as 0013 with sw_daily added.
CREATE OR REPLACE FUNCTION maintain_data_coverage() RETURNS trigger LANGUAGE plpgsql
SET search_path = stock_v4_stage2, pg_catalog AS $$
DECLARE
    projection text;
    changes text;
    changed record;
BEGIN
    -- Each projection only reads the statement's transition relation. Both
    -- sides of an UPDATE participate, including moved dates/namespaces.
    CASE TG_TABLE_NAME
    WHEN 'supplier_daily_bars' THEN
        projection := 'SELECT ''''::text scope, ''daily''::text dataset, r.trade_date business_date,
            count(*) n, NULL::bigint ready, max(b.collected_at) source_at
            FROM %I r JOIN supplier_batches b USING(batch_id) GROUP BY r.trade_date';
    WHEN 'supplier_lr_features' THEN
        projection := 'SELECT ''''::text scope, r.api dataset, r.trade_date business_date,
            count(*) n, NULL::bigint ready, max(b.collected_at) source_at
            FROM %I r JOIN supplier_market_batches b USING(batch_id)
            WHERE r.api IN (''adj_factor'',''daily_basic'',''cyq_perf'',''weekly'') GROUP BY r.api,r.trade_date';
    WHEN 'supplier_reference_rows' THEN
        projection := 'SELECT ''''::text scope, r.dataset, r.business_date,
            count(*) n, NULL::bigint ready, max(r.observed_at) source_at
            FROM %I r WHERE r.dataset IN (''stock_basic'',''trade_cal'',''index_member_all'',''sw_daily'',''dc_member'',''share_float'',''fina_indicator'')
            GROUP BY r.dataset,r.business_date';
    WHEN 'left_right_assessments' THEN
        projection := 'SELECT r.ns scope, ''daily_assessment''::text dataset, r.trade_date business_date,
            count(*) n, count(*) FILTER (WHERE r.status=''READY'') ready, max(r.published_at) source_at
            FROM %I r GROUP BY r.ns,r.trade_date';
    ELSE
        RAISE EXCEPTION 'unsupported coverage source';
    END CASE;
    changes := '';
    IF TG_OP IN ('INSERT','UPDATE') THEN
        changes := format(projection, 'inserted');
    END IF;
    IF TG_OP IN ('DELETE','UPDATE') THEN
        IF changes<>'' THEN changes := changes || ' UNION ALL '; END IF;
        changes := changes || 'SELECT scope,dataset,business_date,-n n,-ready ready,NULL::timestamptz source_at FROM ('
            || format(projection, 'deleted') || ') previous';
    END IF;
    FOR changed IN EXECUTE 'SELECT scope,dataset,business_date,sum(n)::bigint n,sum(ready)::bigint ready,
          max(source_at) source_at FROM (' || changes || ') incoming
          GROUP BY scope,dataset,business_date ORDER BY scope,dataset,business_date'
    LOOP
        INSERT INTO data_coverage AS coverage
            (scope,dataset,business_date,row_count,ready_count,source_at)
        VALUES (changed.scope,changed.dataset,changed.business_date,greatest(changed.n,0),
            CASE WHEN changed.ready IS NOT NULL THEN least(greatest(changed.ready,0),greatest(changed.n,0)) END,
            changed.source_at)
        ON CONFLICT(scope,dataset,business_date) DO UPDATE SET
            row_count=coverage.row_count+changed.n,
            ready_count=CASE WHEN changed.ready IS NOT NULL THEN coalesce(coverage.ready_count,0)+changed.ready END,
            -- Retain the actual latest observation incorporated for this day;
            -- a calendar GET never changes this timestamp.
            source_at=CASE WHEN coverage.row_count+changed.n=0 THEN NULL
                ELSE greatest(coverage.source_at,changed.source_at) END,
            updated_at=clock_timestamp(),
            details=CASE WHEN coverage.row_count+changed.n>0 THEN '{}'::jsonb ELSE coverage.details END
        WHERE changed.n<>0 OR coalesce(changed.ready,0)<>0
            OR changed.source_at>coverage.source_at
            OR coverage.source_at IS NULL AND changed.source_at IS NOT NULL;
    END LOOP;
    RETURN NULL;
END;
$$;
INSERT INTO data_coverage(scope,dataset,business_date,row_count,source_at)
SELECT '', r.dataset, r.business_date, count(*), max(r.observed_at)
FROM supplier_reference_rows r WHERE r.dataset='sw_daily'
GROUP BY r.dataset,r.business_date
ON CONFLICT (scope,dataset,business_date) DO NOTHING;

-- A set is projected only when its latest page revisions start at offset 0, are
-- contiguous and non-empty, agree on one reported total, carry the member date
-- as their only trade day, and contain that many unique six-digit symbols.
CREATE FUNCTION project_kaipanla_board_members(target_date text) RETURNS integer
LANGUAGE plpgsql AS $$
DECLARE
    projected integer;
BEGIN
    DROP TABLE IF EXISTS pg_temp.kaipanla_projection_pages;
    DROP TABLE IF EXISTS pg_temp.kaipanla_projection_sets;
    CREATE TEMP TABLE kaipanla_projection_pages AS
    -- Choose the latest revision of each page from its small scope first; the
    -- large quote body is then read only for the chosen pages (metadata and the
    -- first column of each member row).
    WITH latest AS (
        SELECT DISTINCT ON (scope->>'PlateID', scope->>'Date', (scope->>'Index')::integer) batch_id
        FROM supplier_market_batches
        WHERE provider='kaipanla' AND endpoint='046'
          AND (target_date IS NULL OR scope->>'Date'=target_date)
          AND scope->>'PlateID' ~ '^[0-9]{6}$'
          AND scope->>'Date' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
          AND scope->>'Index' ~ '^[0-9]{1,5}$'
        ORDER BY scope->>'PlateID', scope->>'Date', (scope->>'Index')::integer,
                 collected_at DESC, batch_id DESC
    ), extracted AS (
        -- jsonb_to_record decompresses each stored body once.
        SELECT b.scope->>'PlateID' AS plate_id, (b.scope->>'Date')::date AS member_date,
            (b.scope->>'Index')::integer AS page_offset, b.batch_id, b.collected_at,
            page.trade_days, page.reported_total, page.rows
        FROM latest JOIN supplier_market_batches b USING (batch_id)
        CROSS JOIN LATERAL jsonb_to_record(CASE WHEN jsonb_typeof(b.body)='object' THEN b.body ELSE '{}'::jsonb END)
            AS page(trade_days jsonb, reported_total jsonb, rows jsonb)
    ), coded AS (
        SELECT plate_id, member_date, page_offset, batch_id, collected_at,
            CASE WHEN jsonb_typeof(rows)='array' THEN jsonb_path_query_array(rows, '$[*][0]') ELSE '[]'::jsonb END AS symbols,
            trade_days = jsonb_build_array(member_date::text) AS dated,
            CASE WHEN jsonb_typeof(reported_total)='number' THEN (reported_total #>> '{}')::numeric END AS total
        FROM extracted
    )
    SELECT plate_id, member_date, page_offset, batch_id, collected_at, dated, total, symbols,
        jsonb_array_length(symbols) AS size,
        coalesce(sum(jsonb_array_length(symbols)) OVER (
            PARTITION BY plate_id, member_date ORDER BY page_offset
            ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS expected_offset,
        NOT EXISTS (SELECT 1 FROM jsonb_array_elements(symbols) s(value)
                    WHERE jsonb_typeof(s.value) <> 'string' OR s.value #>> '{}' !~ '^[0-9]{6}$') AS valid_symbols
    FROM coded;

    CREATE TEMP TABLE kaipanla_projection_sets AS
    SELECT plate_id, member_date, max(total)::integer AS reported_total,
        jsonb_agg(batch_id ORDER BY page_offset) AS source_batches, max(collected_at) AS available_at
    FROM kaipanla_projection_pages
    GROUP BY plate_id, member_date
    HAVING bool_and(dated AND valid_symbols AND total IS NOT NULL AND size > 0 AND page_offset = expected_offset)
       AND count(DISTINCT total) = 1 AND max(total) BETWEEN 1 AND 10000
       AND max(total) = max(total)::integer AND sum(size) = max(total);

    -- One grouped pass (not a per-set correlated count) rejects repeated symbols.
    DELETE FROM kaipanla_projection_sets s USING (
        SELECT p.plate_id, p.member_date, count(DISTINCT value) AS unique_symbols
        FROM kaipanla_projection_pages p, jsonb_array_elements_text(p.symbols) value
        GROUP BY p.plate_id, p.member_date
    ) u
    WHERE u.plate_id = s.plate_id AND u.member_date = s.member_date AND u.unique_symbols <> s.reported_total;
    DELETE FROM kaipanla_projection_sets s USING kaipanla_board_member_sets e
    WHERE e.plate_id = s.plate_id AND e.member_date = s.member_date
      AND e.source_batches = s.source_batches AND e.available_at = s.available_at;
    DELETE FROM kaipanla_board_member_sets e USING kaipanla_projection_sets s
    WHERE e.plate_id = s.plate_id AND e.member_date = s.member_date;
    INSERT INTO kaipanla_board_member_sets(plate_id, member_date, reported_total, source_batches, available_at)
    SELECT plate_id, member_date, reported_total, source_batches, available_at FROM kaipanla_projection_sets;
    INSERT INTO kaipanla_board_members(plate_id, member_date, symbol)
    SELECT DISTINCT p.plate_id, p.member_date, value
    FROM kaipanla_projection_pages p
    JOIN kaipanla_projection_sets s ON s.plate_id = p.plate_id AND s.member_date = p.member_date,
    jsonb_array_elements_text(p.symbols) value;
    SELECT count(*) INTO projected FROM kaipanla_projection_sets;
    DROP TABLE kaipanla_projection_pages;
    DROP TABLE kaipanla_projection_sets;
    RETURN projected;
END;
$$;

-- Backfill one member date at a time; each date is a few seconds of work and
-- bounded sorts, instead of one market-history-wide statement.
SET LOCAL statement_timeout TO '900s';
DO $$
DECLARE
    member_day text;
BEGIN
    FOR member_day IN
        SELECT DISTINCT scope->>'Date' FROM supplier_market_batches
        WHERE provider='kaipanla' AND endpoint='046' AND scope->>'Date' ~ '^[0-9]{4}-[0-9]{2}-[0-9]{2}$'
        ORDER BY 1
    LOOP
        PERFORM project_kaipanla_board_members(member_day);
    END LOOP;
END;
$$;
ALTER TABLE kaipanla_board_members ADD CONSTRAINT kaipanla_board_members_set_fkey
    FOREIGN KEY (plate_id, member_date)
    REFERENCES kaipanla_board_member_sets(plate_id, member_date) ON DELETE CASCADE;
