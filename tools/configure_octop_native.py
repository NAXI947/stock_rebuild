"""Create/update the scoped native OCTOP expert and five disabled cron jobs.

Uses the authenticated OCTOP API and the mounted native skill directory. Default mode is a redacted plan;
--apply writes configuration. --enable-cron is a separate final cutover step.
Never runs a job, sends a message, prints credentials, or modifies my-stock.
"""
import argparse
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from modules.strategy_hermes.stage2.research_contract import native_system_prompt, skill_body
from tools.octop_native_local import install_research_skill

SERVER = "stock-v4-rounds"
MCP_URL = "http://stock-v4-backend.internal:8001/mcp"
NAME = "板块轮动与ETF穿透"
MARKER = "stock-v4-native-rounds-v1"
WORKSPACE = "/data/.octop/stock-native-workspace"
SLOTS = ("09:35", "10:35", "13:05", "14:05", "14:30")
MAX_INPUT_LENGTH = 128000
# Upstream trae-cn/deepseek-v4.1-flash-max allows 64,000 output tokens; the plain flash ID is capped at 16,000.
MAX_OUTPUT_TOKENS = 32000
DEFAULT_MODEL_REF = "magpie_tel/trae-cn/deepseek-v4.1-flash-max"
MODEL_CALLS_PER_ROUND = 60
GRAPH_RECURSION_LIMIT = 768

def system_prompt():
    return native_system_prompt()


def cron_body(slot, enabled):
    hour, minute = slot.split(":")
    prompt = (f"执行北京时间 {slot} 板块轮动与ETF穿透本轮任务。调用 stock_hermes_prepare(slot='{slot}')，"
              "根据服务端state按系统流程等待、研判并提交。服务端负责交易日核验与幂等；SKIPPED直接报告原因。"
              "只使用stock-v4-rounds的三个工具，以PUBLISHED或SKIPPED真实回执为完成条件，失败如实反馈。"
              "decisions按JSON数组字符串提交，不在最终文字中替代提交。最终直接带出PUBLISHED.feedback研判简报，附QQ实际投递状态。")
    return dict(name=f"板块轮动·ETF穿透 {slot}", trigger=f"cron:{int(minute)} {int(hour)} * * mon-fri",
                prompt=prompt, fresh_thread=True, enabled=enabled, model=None, task_type="agent",
                mcp_servers=[SERVER])


def agent_body(model_ref, prompt):
    config = dict(stock_native_rounds=True, workspace_dir=WORKSPACE,
                  backend=dict(type="filesystem", root_dir=WORKSPACE, virtual_mode=True),
                  conversation_mode="agent", skills_disabled=[], acp={"tool_enabled": False},
                  memory={"memory_enabled": False, "extract_on_session_end": False})
    return dict(name=NAME, description=MARKER, system_prompt=prompt, default_model=model_ref,
                config=config, skill_package_ids=[], knowledge_base_ids=[], mcp_servers=[SERVER],
                # OCTOP counts middleware nodes in the graph budget.
                max_iters=GRAPH_RECURSION_LIMIT, max_input_length=MAX_INPUT_LENGTH,
                max_tokens=MAX_OUTPUT_TOKENS, is_shared=False)


class Client:
    def __init__(self, base, token):
        self.base, self.token = base.rstrip("/"), token

    def call(self, method, path, data=None):
        raw = json.dumps(data, ensure_ascii=False).encode() if data is not None else None
        request = Request(self.base + path, data=raw, method=method,
                          headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with urlopen(request, timeout=90) as response:
                payload = response.read(4 * 1024 * 1024)
                return json.loads(payload) if payload else None
        except HTTPError as exc:
            # Error bodies may echo headers/configuration. Keep them private.
            raise RuntimeError(f"OCTOP_API_{method}_{path}_{exc.code}") from None


def secret_file(path):
    value = path.read_text(encoding="utf-8").strip()
    if not value or "\n" in value or "\r" in value:
        raise ValueError("Credential file is empty or invalid")
    return value


def configure(args):
    prompt = system_prompt()
    plan = dict(expert=NAME, marker=MARKER, mcp_server=SERVER, mcp_url=MCP_URL,
                model=args.model_ref, workspace=WORKSPACE, cron_enabled=args.enable_cron,
                slots=list(SLOTS), prompt_sha256=sha256(prompt.encode()).hexdigest(),
                skill_sha256=sha256(skill_body().encode()).hexdigest(),
                graph_recursion_limit=GRAPH_RECURSION_LIMIT, model_calls_per_round=MODEL_CALLS_PER_ROUND,
                model_timeout_seconds=240,
                analysis_timeout_seconds=360, publication_reserve_seconds=170,
                commandcode_flash=dict(reasoning_effort="low", two_batches_from=10,
                                       three_batches_from=15, max_concurrent_calls=3),
                max_input_length=MAX_INPUT_LENGTH, max_tokens=MAX_OUTPUT_TOKENS)
    if args.bundle_file:
        bundle = dict(schema=MARKER, server=SERVER, mcp_url=MCP_URL, skill_sha256=plan["skill_sha256"],
                      skill_text=skill_body(),
                      agent=agent_body(args.model_ref, prompt), jobs=[cron_body(slot, False) for slot in SLOTS])
        args.bundle_file.parent.mkdir(parents=True, exist_ok=True)
        args.bundle_file.write_text(json.dumps(bundle, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    if not args.apply:
        return {"mode": "plan", **plan}
    if args.workspace_host_dir is None or not args.workspace_host_dir.is_dir():
        raise ValueError("--workspace-host-dir must point to the mounted OCTOP native workspace")
    api_token = secret_file(args.api_token_file) if args.api_token_file else os.environ.get("OCTOP_API_TOKEN", "")
    if not api_token:
        raise ValueError("OCTOP_API_TOKEN or --api-token-file is required")
    token = secret_file(args.mcp_token_file)
    client = Client(args.api_base, api_token)
    if client.call("GET", "/api/cron/settings").get("timezone") != "Asia/Shanghai":
        raise ValueError("OCTOP cron timezone must be Asia/Shanghai before creating the schedule")
    existing = client.call("GET", "/api/connectors/custom-mcp")["servers"]
    desired = dict(transport="streamable_http", url=MCP_URL,
                   headers={"Authorization": "Bearer " + token}, enabled=True, default_open=False, shared=False,
                   display_name="板块轮动受控接口")
    if existing.get(SERVER) != desired:
        client.call("PUT", "/api/connectors/custom-mcp", {"servers": {**existing, SERVER: desired}})
    probe = client.call("POST", "/api/connectors/custom-mcp/test", {"name": SERVER})
    if probe.get("ok") is not True and probe.get("status") not in ("ok", "connected", "success"):
        raise RuntimeError("OCTOP_MCP_PROBE_NOT_READY")
    agents = client.call("GET", "/api/agents")
    if isinstance(agents, dict):
        agents = agents.get("agents", agents.get("items", []))
    matches = [row for row in agents if row.get("description") == MARKER]
    if len(matches) > 1:
        raise ValueError("Multiple managed native experts found")
    body = agent_body(args.model_ref, prompt)
    if matches:
        agent_id = matches[0]["agent_id"]
        current = client.call("GET", f"/api/agents/{agent_id}")
        if current.get("config", {}).get("stock_native_rounds") is not True:
            raise ValueError("Managed expert marker found without native scope")
        for job in client.call("GET", f"/api/agents/{agent_id}/cron"):
            if job.get("name") in {cron_body(slot, False)["name"] for slot in SLOTS} and job.get("enabled"):
                client.call("PATCH", f"/api/agents/{agent_id}/cron/{job['id']}", {"enabled": False})
        client.call("PATCH", f"/api/agents/{agent_id}", body)
    else:
        agent_id = client.call("POST", "/api/agents", body)["agent_id"]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", agent_id):
        raise ValueError("Invalid created expert id")
    installed = client.call("GET", f"/api/agents/{agent_id}")
    if installed.get("system_prompt") != prompt:
        raise RuntimeError("OCTOP research system prompt readback differs")
    install_research_skill(args.workspace_host_dir, skill_body(), plan["skill_sha256"])
    jobs = client.call("GET", f"/api/agents/{agent_id}/cron")
    records = []
    for slot in SLOTS:
        body = cron_body(slot, False)
        found = [job for job in jobs if job.get("name") == body["name"]]
        if len(found) > 1:
            raise ValueError("Duplicate managed cron slot")
        if found:
            cron_id = found[0]["id"]
            row = client.call("PATCH", f"/api/agents/{agent_id}/cron/{cron_id}", body)
        else:
            row = client.call("POST", f"/api/agents/{agent_id}/cron", body)
        records.append({key: row.get(key) for key in ("id", "name", "trigger", "enabled", "task_type")})
    client.call("POST", f"/api/agents/{agent_id}/start")
    if args.enable_cron:
        try:
            for row in records:
                result = client.call("PATCH", f"/api/agents/{agent_id}/cron/{row['id']}", {"enabled": True})
                row["enabled"] = result["enabled"]
        except Exception:
            for row in records:
                client.call("PATCH", f"/api/agents/{agent_id}/cron/{row['id']}", {"enabled": False})
            raise
    result = {"mode": "applied", **plan, "agent_id": agent_id, "jobs": records}
    if args.result_file:
        args.result_file.parent.mkdir(parents=True, exist_ok=True)
        args.result_file.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--api-base", default="http://127.0.0.1:37437")
    parser.add_argument("--api-token-file", type=Path)
    parser.add_argument("--mcp-token-file", type=Path,
                        default=Path("/opt/1panel/apps/local/stock-system/data/octop-native.token"))
    parser.add_argument("--model-ref", default=DEFAULT_MODEL_REF,
                        help="Verified OCTOP provider/model reference (default: magpie_tel/trae-cn/deepseek-v4.1-flash-max)")
    parser.add_argument("--result-file", type=Path)
    parser.add_argument("--bundle-file", type=Path, help="Write credential-free bundle for the official local CLI runtime")
    parser.add_argument("--workspace-host-dir", type=Path, help="Host mount for the dedicated OCTOP native workspace")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--enable-cron", action="store_true", help="Enable only after disabling the old five-round clock")
    args = parser.parse_args()
    try:
        print(json.dumps(configure(args), ensure_ascii=False, indent=2))
    except Exception as exc:
        print(f"native configuration failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
