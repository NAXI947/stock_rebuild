"""Generate OCTOP Web UI cron task bundle for D5 inter-round light observations.

Default mode is read-only (prints or writes a JSON bundle); never mutates the
running OCTOP database directly. Tasks live on OCTOP so status, logs, errors
and model switches remain managed in the OCTOP Web console.
"""
import argparse
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.strategy_hermes.stage2.light_rounds import LIGHT_SLOTS, lead_minutes_to_next_formal, slot_mode

TIMEZONE = "Asia/Shanghai"
CRON_MAP = {
    "10:05": "5 10 * * 1-5",
    "11:05": "5 11 * * 1-5",
    "13:35": "35 13 * * 1-5",
    "14:50": "50 14 * * 1-5",
}


def build_bundle(*, model_ref="", quota_prefix="light:", reference_day="2026-12-31"):
    tasks = []
    for slot in LIGHT_SLOTS:
        mode = slot_mode(slot)
        lead = lead_minutes_to_next_formal(reference_day, slot)
        title = (
            f"轮间退出信号观察 {slot}"
            if mode == "EXIT_SIGNAL_WATCH"
            else f"轮间机会观察 {slot}"
        )
        prompt = (
            f"调用 stock_hermes_light_prepare(slot=\"{slot}\") 取得当前机会扫描与焦点板块。"
            + (
                "本轮固定为退出信号观察（EXIT_SIGNAL_WATCH），只输出风险与转弱观察，严禁提出买入授权或调用正式五轮工具。"
                if mode == "EXIT_SIGNAL_WATCH"
                else "本轮为研究预热与影子对照（INTER_ROUND_WATCH），严禁调用 stock_hermes_prepare/submit 或修改正式持仓。"
            )
            + "完成后调用 stock_hermes_light_submit(run_id, observations) 并查询状态确认 RECORDED。"
        )
        tasks.append(
            {
                "name": title,
                "task_key": f"{quota_prefix}{slot}",
                "slot": slot,
                "mode": mode,
                "cron": CRON_MAP[slot],
                "timezone": TIMEZONE,
                "model_ref": model_ref or None,
                "lead_trading_minutes_to_next_formal": lead,
                "tools_allowed": [
                    "stock_hermes_light_prepare",
                    "stock_hermes_light_submit",
                    "stock_hermes_light_status",
                ],
                "quota_class": "light",
                "skip_on_quota_warn": True,
                "trade_authorized": False,
                "prompt": prompt,
            }
        )
    return {
        "schema": "octop-light-rounds-bundle-v1",
        "timezone": TIMEZONE,
        "scheduler_owner": "OCTOP",
        "quota_warn_env": "STOCK_NATIVE_QUOTA_RATIO",
        "tasks": tasks,
    }


def validate_bundle(bundle):
    if bundle.get("scheduler_owner") != "OCTOP":
        raise ValueError("light rounds must remain scheduled on OCTOP")
    tasks = bundle.get("tasks") or []
    slots = [t.get("slot") for t in tasks]
    if slots != list(LIGHT_SLOTS):
        raise ValueError(f"expected slots {list(LIGHT_SLOTS)}, got {slots}")
    for t in tasks:
        if t.get("trade_authorized") is not False:
            raise ValueError("light tasks must never authorize trading")
        if t.get("slot") == "14:50" and t.get("mode") != "EXIT_SIGNAL_WATCH":
            raise ValueError("14:50 must be EXIT_SIGNAL_WATCH")
        if any(name.startswith("stock_hermes_prepare") or name.startswith("stock_hermes_submit")
               for name in (t.get("tools_allowed") or [])):
            raise ValueError("light tasks must not grant formal round tools")
        if not str(t.get("task_key") or "").startswith("light:"):
            raise ValueError("light tasks must use light:* prefix for D1c quota fuse")
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-ref", default="")
    parser.add_argument("--bundle-file", type=Path, default=None)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args(argv)
    bundle = build_bundle(model_ref=args.model_ref)
    if args.check:
        validate_bundle(bundle)
    text = json.dumps(bundle, ensure_ascii=False, indent=2)
    if args.bundle_file:
        args.bundle_file.write_text(text, encoding="utf-8")
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
