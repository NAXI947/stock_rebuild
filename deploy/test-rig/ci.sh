#!/bin/bash
# Mirror of .github/workflows/verify-build.yml on the test server: fresh database, migration upgrade test,
# full suite, ETF acceptance and frontend checks.
# usage: ci.sh [label]     results: $RIG/logs/<label>-suite.log (label defaults to the short commit)
# Test another checkout with SRC=/path/to/checkout ci.sh. The run drops and recreates the test database and
# flushes the test Redis, so one run at a time.
set -euo pipefail
export RIG=${RIG:-/opt/workspace/ci-rig}
export SRC=${SRC:-/opt/workspace/stock-v4-source}
export PG=${PG:-octop221-pg}
REDIS=${REDIS:-octop221-redis}
LABEL=${1:-$(git -C "$SRC" rev-parse --short HEAD)}
exec 9>"$RIG/.lock"
flock -n 9 || { echo "another ci.sh run is in progress"; exit 2; }
mkdir -p "$RIG/logs" "$RIG/tmp"
docker exec "$PG" psql -U stock_v4_test -p 54320 -d postgres -qc "DROP DATABASE IF EXISTS stock_v4_test WITH (FORCE)" -c "CREATE DATABASE stock_v4_test" >/dev/null
docker exec "$REDIS" redis-cli -p 63794 FLUSHALL >/dev/null
rm -rf "$RIG/tmp/stage1"; mkdir -p "$RIG/tmp/stage1"; chown 10001:10001 "$RIG/tmp" "$RIG/tmp/stage1"
cd "$RIG"
echo "== source $SRC @ $(git -C "$SRC" rev-parse --short HEAD) ($(git -C "$SRC" status --porcelain | wc -l) uncommitted)"
echo "== migration"; MIG=1 ./t.sh -m unittest discover -s tests -p test_migration_upgrade.py -q 2>&1 | tail -1
echo "== suite"; ./t.sh -m unittest discover -s tests -q > "logs/$LABEL-suite.log" 2>&1
grep -E "^(Ran|OK|FAILED|FAIL:|ERROR:)" "logs/$LABEL-suite.log"
echo "== acceptance"
./t.sh -c "import sys; sys.path.insert(0, 'tests'); import unittest; unittest.main(module='tools.etf_v32_acceptance', argv=['x', '-q'])" 2>&1 | tail -1
echo "== web"
docker run --rm -v "$SRC":/src:ro -w /src node:22-alpine sh -ec "
  for f in web/app.js web/research-validation.js web/strategy-policy.js web/rule-configuration.js web/data-updates.js web/etf-mapping.js web/etf-collection.js web/admin-charts.js web/market-collection.js web/exit-thresholds.js web/stock-exit-thresholds.js web/stock-penetration.js web/template-layout.js; do node --check \$f || exit 1; done
  node --test tests/test_data_coverage_ui.mjs tests/test_etf_mapping_ui.mjs tests/test_etf_collection_ui.mjs tests/test_market_collection_ui.mjs tests/test_left_right_ui.mjs tests/test_exit_thresholds_ui.mjs tests/test_backtest_trades_ui.mjs tests/test_stock_penetration_ui.mjs tests/test_validation_ui.mjs tests/test_research_validation_ui.mjs tests/test_strategy_policy_ui.mjs tests/test_rule_configuration_ui.mjs tests/test_policy_pages_ui.mjs"
