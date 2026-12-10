"""Create/update OCTOP's news-window expert, its six disabled cron jobs and the provider thinking switch.

Default mode prints a credential-free plan. --apply writes through the authenticated OCTOP API and reads
everything back. --enable-cron is a separate step taken after the P2 acceptance. Never runs a job, sends a
message, prints credentials, or modifies my-stock or the round/maintenance experts.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from tools.configure_octop_native import Client, MCP_URL, SERVER, WORKSPACE, secret_file

NAME = "热点新闻研判"
MARKER = "stock-v4-news-windows-v1"
SKILL = ROOT / "skills" / "news-event-scorer" / "SKILL.md"
# 2026-12-10: the sapis.cn providers were disabled; all experts share the Magpie -> Trae CN model.
PROVIDER = "magpie_tel"
MODEL = "trae-cn/deepseek-v4.1-flash-max"
WINDOWS = {"N0": "08:50", "N1": "09:28", "N2": "10:28", "N3": "12:58", "N4": "13:58", "N5": "14:23"}
MAX_INPUT_LENGTH = 128000
MAX_OUTPUT_TOKENS = 16000
GRAPH_RECURSION_LIMIT = 768
REASONING = {"supported": True, "toggle": True, "default_mode": "disabled", "adapter": "thinking"}


def system_prompt():
    return SKILL.read_text(encoding="utf-8")


def cron_body(window, enabled):
    hour, minute = WINDOWS[window].split(":")
    prompt = (f"执行热点新闻研判 {window}，北京时间{WINDOWS[window]}。调用 stock_news_prepare(window='{window}')，"
              "按服务端state等待或打分：READY 时按 instructions 给当前 part 打分并调用 stock_news_submit，"
              "返回下一 part 时继续，直到 PUBLISHED；SKIPPED直接报告原因。只使用stock-v4-rounds的三个新闻工具，"
              "以PUBLISHED或SKIPPED真实回执为完成条件，失败如实反馈。scores按JSON数组字符串提交。最终带出PUBLISHED.feedback。")
    return dict(name=f"热点新闻研判 {window} {WINDOWS[window]}", trigger=f"cron:{int(minute)} {int(hour)} * * mon-fri",
                prompt=prompt, fresh_thread=True, enabled=enabled, model=None, task_type="agent",
                mcp_servers=[SERVER])


def agent_body(prompt):
    config = dict(stock_native_rounds=True, workspace_dir=WORKSPACE,
                  backend=dict(type="filesystem", root_dir=WORKSPACE, virtual_mode=True),
                  conversation_mode="agent", skills_disabled=["a-share-hotspot-scout"], acp={"tool_enabled": False},
                  memory={"memory_enabled": False, "extract_on_session_end": False}, enable_trajectory=True)
    return dict(name=NAME, description=MARKER, system_prompt=prompt, default_model=f"{PROVIDER}/{MODEL}",
                config=config, skill_package_ids=[], knowledge_base_ids=[], mcp_servers=[SERVER],
                max_iters=GRAPH_RECURSION_LIMIT, max_input_length=MAX_INPUT_LENGTH, max_tokens=MAX_OUTPUT_TOKENS,
                is_shared=False)


def provider_models(models):
    """Only the scoring model gets thinking disabled and explicit limits; other entries are unchanged."""
    result, found = [], False
    for row in models:
        row = dict(row)
        if row.get("id") == MODEL:
            found = True
            row.update(enabled=True, reasoning_config=REASONING, max_tokens=row.get("max_tokens") or MAX_OUTPUT_TOKENS,
                       context_window=row.get("context_window") or 200000)
            row.pop("reasoning", None)
        result.append(row)
    if not found:
        raise ValueError("news scoring model is not listed by the provider")
    return result


def plan():
    prompt = system_prompt()
    return dict(expert=NAME, marker=MARKER, model=f"{PROVIDER}/{MODEL}", mcp_server=SERVER, mcp_url=MCP_URL,
                windows=WINDOWS, prompt_sha256=sha256(prompt.encode()).hexdigest(), reasoning=REASONING,
                max_input_length=MAX_INPUT_LENGTH, max_tokens=MAX_OUTPUT_TOKENS, model_calls_per_window=8)


def login(base):
    """Admin login with the container's own credentials; the token is kept in memory only."""
    from urllib.request import Request, urlopen
    body = json.dumps(dict(username=os.environ["OCTOP_ADMIN_USERNAME"],
                           password=os.environ["OCTOP_DEFAULT_PASSWORD"])).encode()
    with urlopen(Request(base.rstrip("/") + "/api/auth/login", data=body,
                         headers={"Content-Type": "application/json"}), timeout=30) as response:
        data = json.loads(response.read())
    token = data.get("access_token") or data.get("token") or (data.get("data") or {}).get("access_token")
    if not isinstance(token, str) or not token:
        raise RuntimeError("OCTOP_LOGIN_FAILED")
    return token


def configure(args):
    result = plan()
    if not args.apply:
        return {"mode": "plan", **result}
    if args.api_token_file:
        token = secret_file(args.api_token_file)
    elif os.environ.get("OCTOP_API_TOKEN"):
        token = os.environ["OCTOP_API_TOKEN"]
    else:
        token = login(args.api_base)
    client = Client(args.api_base, token)
    if client.call("GET", "/api/cron/settings").get("timezone") != "Asia/Shanghai":
        raise ValueError("OCTOP cron timezone must be Asia/Shanghai")
    servers = client.call("GET", "/api/connectors/custom-mcp")["servers"]
    if (servers.get(SERVER) or {}).get("url") != MCP_URL:
        raise ValueError("stock-v4-rounds MCP server must be configured by configure_octop_native first")
    providers = client.call("GET", "/api/admin/providers")
    providers = providers if isinstance(providers, list) else providers.get("providers", [])
    provider = [row for row in providers if row.get("name") == PROVIDER]
    if len(provider) != 1:
        raise ValueError("news provider not found exactly once")
    provider = provider[0]
    client.call("PATCH", f"/api/admin/providers/{provider['id']}", {"models": provider_models(provider["models"])})
    readback = [row for row in client.call("GET", "/api/providers") if row.get("name") == PROVIDER][0]
    model = next(row for row in readback["models"] if row.get("id") == MODEL)
    capability = model.get("reasoning_config") or {}
    if capability.get("default_mode") != "disabled" or capability.get("adapter") != "thinking":
        raise RuntimeError("OCTOP provider reasoning readback differs")
    agents = client.call("GET", "/api/agents")
    agents = agents if isinstance(agents, list) else agents.get("agents", agents.get("items", []))
    matches = [row for row in agents if row.get("description") == MARKER]
    if len(matches) > 1:
        raise ValueError("Multiple managed news experts found")
    prompt = system_prompt()
    body = agent_body(prompt)
    if matches:
        agent_id = matches[0]["agent_id"]
        for job in client.call("GET", f"/api/agents/{agent_id}/cron"):
            if job.get("name") in {cron_body(w, False)["name"] for w in WINDOWS} and job.get("enabled") and not args.enable_cron:
                client.call("PATCH", f"/api/agents/{agent_id}/cron/{job['id']}", {"enabled": False})
        client.call("PATCH", f"/api/agents/{agent_id}", body)
    else:
        agent_id = client.call("POST", "/api/agents", body)["agent_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", agent_id):
        raise ValueError("Invalid created expert id")
    installed = client.call("GET", f"/api/agents/{agent_id}")
    if installed.get("system_prompt") != prompt or installed.get("default_model") != body["default_model"]:
        raise RuntimeError("OCTOP news expert readback differs")
    if installed.get("config", {}).get("stock_native_rounds") is not True:
        raise RuntimeError("OCTOP news expert lost the native guard scope")
    jobs = client.call("GET", f"/api/agents/{agent_id}/cron")
    records = []
    for window in WINDOWS:
        desired = cron_body(window, False)
        found = [job for job in jobs if job.get("name") == desired["name"]]
        if len(found) > 1:
            raise ValueError("Duplicate managed news cron window")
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
    for row in records:
        if final.get(row["id"], {}).get("prompt") != cron_body(next(w for w in WINDOWS if row["name"].endswith(WINDOWS[w])), False)["prompt"]:
            raise RuntimeError("OCTOP news cron readback differs")
    output = {"mode": "applied", **result, "agent_id": agent_id, "jobs": records,
              "provider_reasoning": capability}
    if args.result_file:
        args.result_file.parent.mkdir(parents=True, exist_ok=True)
        args.result_file.write_text(json.dumps(output, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return output


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base", default="http://127.0.0.1:37437")
    parser.add_argument("--api-token-file", type=Path)
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--enable-cron", action="store_true", help="Enable the six windows after P2 acceptance")
    args = parser.parse_args()
    try:
        print(json.dumps(configure(args), ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f"news configuration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())