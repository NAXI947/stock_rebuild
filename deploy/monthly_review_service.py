"""Launch the independent review collector using the local worker's installed image."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys


NAME = "stock-v4-monthly-review"
SRC = Path(__file__).resolve().parents[1]
ENV_KEYS = ("DATABASE_URL", "REDIS_URL", "REDIS_KEY_PREFIX", "AUTO_RUN_NAMESPACE",
            "MODEL_EVALUATION_RULE", "REGIME_MODE", "APP_ENV")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", default="stock-v4-worker")
    parser.add_argument("--state", type=Path, default=Path("/opt/1panel/apps/local/stock-system/monthly-review/data"))
    parser.add_argument("action", choices=("test", "once", "start"))
    parser.add_argument("args", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    raw = subprocess.check_output(["docker", "inspect", args.worker])
    worker = json.loads(raw)[0]
    container = ["docker", "run", "--pull", "never", "--read-only", "--cap-drop=ALL",
                 "--security-opt=no-new-privileges", "--pids-limit=50", "--memory=450m", "--cpus=0.75",
                 "--tmpfs", "/app/tmp/system:rw,noexec,nosuid,size=24m,uid=10001,gid=10001,mode=0700",
                 "--user", "10001:10001", "--workdir", "/review-src", "-e", "PYTHONPATH=/review-src:/app",
                 "-e", "SQLITE_TMPDIR=/app/tmp/system",
                 "--mount", "type=bind,source=" + str(SRC) + ",target=/review-src,readonly"]
    if args.action == "test":
        return subprocess.call(container + ["--rm", "--network=none", worker["Image"], "python", "-B", "-m",
                                "unittest", "discover", "-s", "tests", "-p", "test_monthly*.py", "-v"])
    configs = dict(x.split("=", 1) for x in worker["Config"]["Env"])
    if configs.get("APP_ENV") != "production":
        raise RuntimeError("expected production source")
    env = dict(os.environ)
    for key in ENV_KEYS:
        env[key] = configs[key]
        container.extend(["-e", key])
    networks = list(worker["NetworkSettings"]["Networks"])
    if len(networks) != 1:
        raise RuntimeError("expected one worker network")
    container += ["--network", networks[0]]
    feed = Path(next(m["Source"] for m in worker["Mounts"] if m["Destination"] == "/app/automation"))
    for file in ("etf-statistics.json", "tickflow.json"):
        if not (feed / file).is_file():
            raise FileNotFoundError(file)
        container += ["--mount", "type=bind,source=" + str(feed / file) + ",target=/app/automation/" + file + ",readonly"]
    if not args.state.is_absolute():
        raise ValueError("absolute state directory required")
    if not args.state.exists():
        args.state.mkdir(mode=0o750, parents=True)
        os.chown(args.state, 10001, 10001)
    container += ["--mount", "type=bind,source=" + str(args.state) + ",target=/review-data"]
    if args.action == "start":
        if args.args:
            raise ValueError("start takes no additional commands")
        health = ("python -B -c \"import sqlite3,time,datetime; "
                  "c=sqlite3.connect('file:/review-data/review.sqlite3?mode=ro',uri=True); "
                  "r=c.execute('SELECT stamp FROM review_tasks WHERE task=?',('last_healthy',)).fetchone(); "
                  "raise SystemExit(0 if r and time.time()-datetime.datetime.fromisoformat(r[0]).timestamp()<300 else 1)\"")
        container += ["-d", "--name", NAME, "--restart=unless-stopped",
                      "--log-opt=max-size=5m", "--log-opt=max-file=3", "--health-cmd", health,
                      "--health-interval=20s", "--health-timeout=5s", "--health-start-period=30s", "--health-retries=3"]
        cmd = ["serve"]
    else:
        if not args.args or args.args[0] not in ("collect", "status", "export"):
            raise ValueError("once requires collect, status or export")
        container += ["--rm"]
        cmd = args.args
    return subprocess.call(container + [worker["Image"], "python", "-B", "-m", "tools.monthly_review", *cmd], env=env)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:
        # docker inspect may contain credentials. Never emit the configuration or an exception payload.
        print("review launcher failed:", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
