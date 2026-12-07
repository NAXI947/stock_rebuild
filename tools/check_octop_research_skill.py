"""Read-only check of the OCTOP research skill: the edited file, the last-good copy and recent rounds.

Run on the execution server host: python3 tools/check_octop_research_skill.py [--log-lines N]
The checks mirror deploy/octop_native_guard.py; nothing is written.
"""
import argparse
from hashlib import sha256
from pathlib import Path
import re
import sys

OCTOP = Path("/opt/1panel/apps/octop/octop/data/.octop")
WORKSPACE = OCTOP / "stock-native-workspace/.octop"
SKILL = WORKSPACE / "skills/a-share-hotspot-scout/SKILL.md"
LAST_GOOD = WORKSPACE / "stock-native-skill.last-good.md"
LOG = OCTOP / "logs/octop.log"
MARKER = "<<STOCK_NATIVE_RESEARCH_SKILL>>"
REQUIRED = ("stock_hermes_submit", "etf_choices", "evidence_refs")
MIN_BYTES, MAX_BYTES = 2_000, 64_000
LINE = re.compile(r"STOCK_NATIVE_SKILL(?:_FALLBACK|_UNAVAILABLE|_NOT_INJECTED)?\b")


def problems(data):
    found = []
    if not MIN_BYTES <= len(data) <= MAX_BYTES:
        found.append(f"大小 {len(data)} 字节，不在 {MIN_BYTES}~{MAX_BYTES}")
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return found + ["不是 UTF-8"]
    missing = [term for term in REQUIRED if term not in text]
    if missing:
        found.append("缺少关键词 " + "、".join(missing))
    if MARKER in text:
        found.append("含守卫标记")
    if text.startswith("---\n"):
        found.append("带 YAML 文件头（会被当作普通技能列出，建议删除）")
    return found


def describe(path):
    if not path.exists():
        return None, f"{path.name}: 不存在"
    data = path.read_bytes()
    issues = problems(data)
    state = "通过" if not issues else "；".join(issues)
    return data, f"{path.name}: sha256={sha256(data).hexdigest()} bytes={len(data)} 检查={state}"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--log-lines", type=int, default=5)
    args = parser.parse_args(argv)
    skill, line = describe(SKILL)
    print(line)
    saved, line = describe(LAST_GOOD)
    print(line)
    if skill is not None and saved is not None:
        print("当前技能与上次可用版本", "一致" if skill == saved else "不同（下一轮研判通过检查后会更新上次可用版本）")
    if LOG.exists():
        rows = [row.rstrip() for row in LOG.read_text(encoding="utf-8", errors="replace").splitlines() if LINE.search(row)]
        print(f"最近 {min(args.log_lines, len(rows))} 条守卫记录（日志时间为 UTC，北京时间加 8 小时）：")
        for row in rows[-args.log_lines:]:
            print("  " + row)
    ok = skill is not None and not problems(skill)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
