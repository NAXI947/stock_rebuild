#!/bin/bash
# usage: t.sh <python args...>
# Runs python in the CI-equivalent backend image against a source tree (read-only), inside the network
# namespace of the isolated test PostgreSQL container, where PostgreSQL and Redis listen on 127.0.0.1.
# Override with RIG, SRC, IMAGE, PG. Set MIG=1 for the migration upgrade test.
set -u
RIG=${RIG:-/opt/workspace/ci-rig}
SRC=${SRC:-/opt/workspace/stock-v4-source}
IMAGE=${IMAGE:-octop221-backend:prod-efc0e3e}
PG=${PG:-octop221-pg}
exec docker run --rm --network "container:$PG" --entrypoint python ${MIG:+-e STAGE2_MIGRATION_ENV_FILE=/work-env/test.env} \
  -v "$SRC":/src:ro -v "$RIG/tmp":/work -v "$RIG/test.env":/work-env/test.env:ro -w /src \
  -e STAGE2_TEST_ENV_FILE=/work-env/test.env \
  -e STAGE1_TEST_ROOT=/work/stage1 -e TMPDIR=/work -e HOME=/work \
  -e APP_ENV=test -e DISABLE_EXTERNAL_PROVIDER_HTTP=true -e ENABLE_OFFICIAL_COLLECTION=false \
  -e ETF_REPRESENTATIVENESS_MODE=V3_ENFORCE -e HERMES_TRIGGER_MODE=octop -e ENABLE_QQ_PUSH=false \
  -e ENABLE_AGENT_WRITE_TOOLS=false -e ENABLE_HERMES_SCHEDULE=false \
  -e OCTOP_DECISION_ACCEPTANCE_FILE=/src/tests/fixtures/octop_direction_frozen_ci.json \
  "$IMAGE" -B "$@"