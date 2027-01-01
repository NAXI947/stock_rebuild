"""Generate or apply OCTOP Web UI cron tasks for D5 inter-round light observations.

Default mode is read-only (prints or writes a JSON bundle). Passing --apply installs
the dedicated OCTOP expert (`轮间机会与退出观察`) and four disabled cron jobs via
the authenticated OCTOP API; --enable-cron enables them after verification.
Never touches formal 5-round experts or grants formal trading tools.
"""
import argparse
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from modules.strategy_hermes.stage2.light_rounds import LIGHT_SLOTS, lead_minutes_to_next_formal, slot_mode

TIMEZONE = "Asia/Shanghai"
NAME = "轮间机会与退出观察"
MARKER = "stock-v4-light-rounds-v1"
SERVER = "stock-v4-rounds"
MCP_URL = "http://stock-v4-backend.internal:8001/mcp"
WORKSPACE = "/data/.octop/stock-native-workspace"
DEFAULT_MODEL_REF = "magpie_tel/group/never-stuck"
MAX_INPUT_LENGTH = 128000
MAX_OUTPUT_TOKENS = 16000
GRAPH_RECURSION_LIMIT = 256
CRON_MAP = {
    "10:05": "5 10 * * mon-fri",
    "11:05": "5 11 * * mon-fri",
    "13:35": "35 13 * * mon-fri",
    "14:50": "50 14 * * mon-fri",
}


def system_prompt():
    return (
        "你是轮间机会与退出观察专家（D5），仅使用 stock-v4-rounds 的三个轻轮工具："
        "stock_hermes_light_prepare、stock_hermes_light_submit、stock_hermes_light_status。\n"
        "执行步骤：\n"
        "1. 按任务指令中的 slot（10:05/11:05/13:35/14:50）调用 stock_hermes_light_prepare(slot)。\n"
        "2. 若返回 state='SKIPPED'（例如 NON_TRADING_DAY 或 OUTSIDE_LIGHT_WINDOW）或 state='PAUSED'，直接如实汇报原因并结束。\n"
        "3. 若返回 state='READY'，读取 context.focus_sectors 与 diff_summary，整理 JSON 数组字符串 observations，"
        "每项仅允许字段：{\"sector_id\": \"kaipanla:...\", \"signal_note\": \"<=300字定性观察\", "
        "\"has_tradeable_etf\": true/false/null, \"watch_etf\": \"ETF代码或null\", \"risk_flag\": \"NONE|WEAKENING|RISK_WATCH\"}。\n"
        "4. 调用 stock_hermes_light_submit(run_id, observations) 并查询状态确认 state='RECORDED'。\n"
        "硬边界：\n"
        "- 严禁调用正式五轮工具（stock_hermes_prepare/submit/status）。\n"
        "- 严禁输出或提交 buy_priority、etf_choices、order_action、buy_authorized、allocate 等任何买卖授权字段。\n"
        "- 14:50 固定为 EXIT_SIGNAL_WATCH，只观察持仓转弱与尾盘风险信号。\n"
        "- 所有输出仅作研究预热与风险观察参考，不产生买卖授权。"
    )


def _prompt_for_slot(slot, mode):
    if mode == "EXIT_SIGNAL_WATCH":
        return (
            f"执行轮间退出信号观察 {slot}，北京时间{slot}。"
            f"调用 stock_hermes_light_prepare(slot='{slot}') 取得当前机会扫描与焦点板块。"
            "本轮固定为退出信号观察（EXIT_SIGNAL_WATCH），只输出风险与转弱观察，"
            "严禁提出买卖授权字段或调用正式五轮工具。"
            "完成后调用 stock_hermes_light_submit(run_id, observations) 并查询状态确认 RECORDED。"
        )
    return (
        f"执行轮间机会观察 {slot}，北京时间{slot}。"
        f"调用 stock_hermes_light_prepare(slot='{slot}') 取得当前机会扫描与焦点板块。"
        "本轮为研究预热与影子对照（INTER_ROUND_WATCH），严禁调用 stock_hermes_prepare/submit 或修改正式持仓。"
        "完成后调用 stock_hermes_light_submit(run_id, observations) 并查询状态确认 RECORDED。"
    )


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
                "prompt": _prompt_for_slot(slot, mode),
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


def agent_body(model_ref, prompt):
    config = dict(
        stock_native_rounds=True,
        workspace_dir=WORKSPACE,
        backend=dict(type="filesystem", root_dir=WORKSPACE, virtual_mode=True),
        conversation_mode="craft",
        skills_disabled=["a-share-hotspot-scout"],
        acp={"tool_enabled": False},
        memory={"memory_enabled": False, "extract_on_session_end": False},
        enable_trajectory=True,
    )
    return dict(
        name=NAME,
        description=MARKER,
        system_prompt=prompt,
        default_model=model_ref,
        config=config,
        skill_package_ids=[],
        knowledge_base_ids=[],
        mcp_servers=[SERVER],
        max_iters=GRAPH_RECURSION_LIMIT,
        max_input_length=MAX_INPUT_LENGTH,
        max_tokens=MAX_OUTPUT_TOKENS,
        is_shared=False,
    )


def cron_body(task, enabled):
    return dict(
        name=task["name"],
        trigger="cron:" + task["cron"],
        prompt=task["prompt"],
        fresh_thread=True,
        enabled=enabled,
        model=None,
        task_type="agent",
        mcp_servers=[SERVER],
    )


def apply_octop(args, bundle):
    from tools.configure_octop_native import Client, secret_file
    from tools.configure_octop_news import login

    if args.api_token_file:
        token = secret_file(args.api_token_file)
    elif os.environ.get("OCTOP_API_TOKEN"):
        token = os.environ["OCTOP_API_TOKEN"]
    else:
        token = login(args.api_base)
    client = Client(args.api_base, token)
    if client.call("GET", "/api/cron/settings").get("timezone") != TIMEZONE:
        raise ValueError("OCTOP cron timezone must be Asia/Shanghai")
    servers = client.call("GET", "/api/connectors/custom-mcp")["servers"]
    if (servers.get(SERVER) or {}).get("url") != MCP_URL:
        raise ValueError("stock-v4-rounds MCP server must be configured before applying light rounds")
    model_ref = args.model_ref or DEFAULT_MODEL_REF
    prompt = system_prompt()
    body = agent_body(model_ref, prompt)
    agents = client.call("GET", "/api/agents")
    agents = agents if isinstance(agents, list) else agents.get("agents", agents.get("items", []))
    matches = [row for row in agents if row.get("description") == MARKER]
    if len(matches) > 1:
        raise ValueError("Multiple managed light experts found")
    if matches:
        agent_id = matches[0]["agent_id"]
        for job in client.call("GET", f"/api/agents/{agent_id}/cron"):
            if job.get("name") in {t["name"] for t in bundle["tasks"]} and job.get("enabled") and not args.enable_cron:
                client.call("PATCH", f"/api/agents/{agent_id}/cron/{job['id']}", {"enabled": False})
        client.call("PATCH", f"/api/agents/{agent_id}", body)
    else:
        agent_id = client.call("POST", "/api/agents", body)["agent_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", agent_id):
        raise ValueError("Invalid created expert id")
    installed = client.call("GET", f"/api/agents/{agent_id}")
    if installed.get("system_prompt") != prompt or installed.get("default_model") != model_ref:
        raise RuntimeError("OCTOP light expert readback differs")
    if installed.get("config", {}).get("stock_native_rounds") is not True:
        raise RuntimeError("OCTOP light expert lost native guard scope")
    jobs = client.call("GET", f"/api/agents/{agent_id}/cron")
    records = []
    for task in bundle["tasks"]:
        desired = cron_body(task, False)
        found = [job for job in jobs if job.get("name") == desired["name"]]
        if len(found) > 1:
            raise ValueError("Duplicate managed light cron slot")
        if found:
            desired["enabled"] = bool(found[0].get("enabled")) and args.enable_cron
            row = client.call("PATCH", f"/api/agents/{agent_id}/cron/{found[0]['id']}", desired)
        else:
            row = client.call("POST", f"/api/agents/{agent_id}/cron", desired)
        records.append({key: row.get(key) for key in ("id", "name", "trigger", "enabled", "task_type")})
    client.call("POST", f"/api/agents/{agent_id}/start")
    if args.enable_cron:
        for row in records:
            row["enabled"] = client.call("PATCH", f"/api/agents/{agent_id}/cron/{row['id']}", {"enabled": True})["enabled"]
    final = {job["id"]: job for job in client.call("GET", f"/api/agents/{agent_id}/cron")}
    expected_prompts = {t["name"]: t["prompt"] for t in bundle["tasks"]}
    for row in records:
        if final.get(row["id"], {}).get("prompt") != expected_prompts[row["name"]]:
            raise RuntimeError("OCTOP light cron readback differs")
    return {"mode": "applied", "agent_id": agent_id, "model_ref": model_ref, "jobs": records, "bundle": bundle}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model-ref", default="")
    parser.add_argument("--bundle-file", type=Path, default=None)
    parser.add_argument("--result-file", type=Path, default=None)
    parser.add_argument("--api-base", default="http://127.0.0.1:37437")
    parser.add_argument("--api-token-file", type=Path, default=None)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--enable-cron", action="store_true")
    args = parser.parse_args(argv)
    bundle = build_bundle(model_ref=args.model_ref or (DEFAULT_MODEL_REF if args.apply else ""))
    if args.check or args.apply:
        validate_bundle(bundle)
    if args.apply:
        output = apply_octop(args, bundle)
        text = json.dumps(output, ensure_ascii=False, indent=2)
        if args.result_file:
            args.result_file.parent.mkdir(parents=True, exist_ok=True)
            args.result_file.write_text(text + "\n", encoding="utf-8")
    else:
        text = json.dumps(bundle, ensure_ascii=False, indent=2)
    if args.bundle_file:
        args.bundle_file.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.result_file or not args.apply:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
