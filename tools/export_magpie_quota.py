"""Export a sanitized 5-hour rolling quota snapshot from Magpie local state.

Pure stdlib; emits no account names, emails, API keys, or token fragments.
Magpie stores window ``used`` as a percentage (0..100); this exporter divides
by 100 to produce ``rolling_5h_ratio`` (0..1) consumed by OCTOP's guard.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import tempfile

DEFAULT_MAGPIE_DIR = Path("/var/lib/magpie/.config/magpie")
DEFAULT_PROVIDER = "commandcode-plan"
DEFAULT_WINDOW = "5 hours"
ACTIVE_LOOKBACK_HOURS = 24


def _parse_iso(value):
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def build_quota_snapshot(
    quotas,
    served=None,
    *,
    provider=DEFAULT_PROVIDER,
    window_name=DEFAULT_WINDOW,
    now=None,
    active_lookback_hours=ACTIVE_LOOKBACK_HOURS,
):
    """Build a sanitized rolling 5-hour quota summary from Magpie JSON dicts."""
    clock = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    prefix = f"{provider}/"
    served_prefix = f"{provider}@"
    cutoff = clock - timedelta(hours=active_lookback_hours)

    served_times = {}
    if isinstance(served, dict):
        for raw_key, raw_ts in served.items():
            if not isinstance(raw_key, str) or not raw_key.startswith(served_prefix):
                continue
            ts = _parse_iso(raw_ts)
            if ts is not None:
                suffix = raw_key.removeprefix(served_prefix)
                served_times[suffix] = ts

    candidates = []
    for raw_key, entry in (quotas or {}).items():
        if not isinstance(raw_key, str) or not raw_key.startswith(prefix) or not isinstance(entry, dict):
            continue
        quota = entry.get("quota")
        if not isinstance(quota, dict):
            continue
        windows = quota.get("windows") or ()
        win = next((w for w in windows if isinstance(w, dict) and w.get("name") == window_name), None)
        if not isinstance(win, dict) or win.get("used") is None:
            continue
        try:
            used_pct = float(win["used"])
        except (TypeError, ValueError):
            continue
        if used_pct < 0 or used_pct != used_pct:  # reject negative/NaN
            continue
        suffix = raw_key.removeprefix(prefix)
        served_at = served_times.get(suffix)
        read_at = _parse_iso(quota.get("readAt")) or _parse_iso(entry.get("at"))
        resets_at = win.get("resetsAt") if isinstance(win.get("resetsAt"), str) else None
        candidates.append(
            {
                "used_pct": min(100.0, used_pct),
                "served_at": served_at,
                "read_at": read_at,
                "resets_at": resets_at,
            }
        )

    if not candidates:
        raise ValueError(f"no {window_name!r} quota window found for provider {provider!r}")

    recent_active = [c for c in candidates if c["served_at"] is not None and c["served_at"] >= cutoff]
    if recent_active:
        pool = recent_active
    else:
        with_served = [c for c in candidates if c["served_at"] is not None]
        if with_served:
            latest_served = max(with_served, key=lambda c: c["served_at"])
            pool = [latest_served]
        else:
            pool = [max(candidates, key=lambda c: c["read_at"] or datetime.min.replace(tzinfo=timezone.utc))]

    # Prefer active keys whose quota readAt did not lag behind their last served call.
    lag_threshold = timedelta(seconds=120)
    fresh_pool = [
        c for c in pool
        if c["read_at"] is not None
        and (c["served_at"] is None or c["served_at"] <= c["read_at"] + lag_threshold)
    ]
    select_pool = fresh_pool or pool
    chosen = min(select_pool, key=lambda c: c["used_pct"])
    max_used_pct = max(c["used_pct"] for c in pool)
    source_read_at = chosen["read_at"].isoformat() if chosen["read_at"] is not None else None
    last_served_at = chosen["served_at"].isoformat() if chosen["served_at"] is not None else None

    return {
        "schema_version": "stock-native-quota-v1",
        "provider": provider,
        "window_name": window_name,
        "rolling_5h_ratio": round(chosen["used_pct"] / 100.0, 6),
        "used_percent": round(chosen["used_pct"], 4),
        "max_used_percent": round(max_used_pct, 4),
        "active_keys_count": len(pool),
        "resets_at": chosen["resets_at"],
        "source_read_at": source_read_at,
        "last_served_at": last_served_at,
        "exported_at": clock.isoformat(),
    }


def write_atomic_json(path, payload):
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    data = (json.dumps(payload, ensure_ascii=False, sort_keys=True) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{target.name}.", dir=str(target.parent))
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(tmp_name, 0o644)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--magpie-dir", type=Path, default=DEFAULT_MAGPIE_DIR)
    parser.add_argument("--provider", default=DEFAULT_PROVIDER)
    parser.add_argument("--window", default=DEFAULT_WINDOW)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()

    quotas = json.loads((args.magpie_dir / "quotas.json").read_text(encoding="utf-8"))
    served_path = args.magpie_dir / "served.json"
    served = json.loads(served_path.read_text(encoding="utf-8")) if served_path.exists() else {}
    snapshot = build_quota_snapshot(quotas, served, provider=args.provider, window_name=args.window)
    write_atomic_json(args.output, snapshot)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
