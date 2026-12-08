SET LOCAL search_path TO stock_v4_stage2, pg_catalog;

-- OCTOP v2.2.1: minute breadth (kaipanla 018/041, scope.purpose intraday-breadth/intraday-boards)
-- adds about 1,500 batches per trading day. Latest-batch readers filter by provider and endpoint.
CREATE INDEX IF NOT EXISTS supplier_market_batches_endpoint_collected
    ON supplier_market_batches (provider, endpoint, collected_at DESC);
