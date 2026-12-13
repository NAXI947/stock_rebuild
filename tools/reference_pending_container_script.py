"""Emit a script that runs tools/clean_reference_pending.py inside the worker container."""
import argparse
import json
from pathlib import Path

TEMPLATE = '''import json, os, types
from datetime import datetime
from pathlib import Path
SRC = {source}
mode = os.environ.get("CLEAN_MODE", "DRY")
if mode not in ("DRY", "PUBLISH"):
    raise SystemExit("CLEAN_MODE must be DRY or PUBLISH")
tool = types.ModuleType("clean_reference_pending")
exec(compile(SRC, "clean_reference_pending.py", "exec"), tool.__dict__)
settings = tool.Settings.from_values(os.environ)
ledger = tool.PostgresLedger(settings, "LIVE" if settings.env == "production" else "FROZEN")
result = tool.reconcile_reference_state(
    ledger,
    Path(os.environ.get("APP_MAPPING_FILE", "/app/data/etf-mapping.json")),
    datetime.now(tool.CHINA),
    dry_run=mode == "DRY",
)
print(json.dumps(dict(result, env=settings.env, namespace=ledger.ns), ensure_ascii=False))
'''


def container_script():
    source = Path(__file__).with_name("clean_reference_pending.py").read_text(encoding="utf-8")
    return TEMPLATE.format(source=json.dumps(source, ensure_ascii=False))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    print(container_script(), end="")


if __name__ == "__main__":
    main()
