"""Version and text shared by the worker and OCTOP configuration."""
from pathlib import Path

CONTRACT = "scoped-facts-v2"
BUY_PRIORITY_CONTRACT = "eligible-entries-v1"
BOARD_FACTS = ("sector_return", "sector_change", "sector_breadth")
SKILL_PATH = Path(__file__).resolve().parents[3] / "skills/a-share-hotspot-scout/SKILL.md"


def skill_text():
    return SKILL_PATH.read_bytes().decode("utf-8")


def skill_sha256():
    from hashlib import sha256
    return sha256(SKILL_PATH.read_bytes()).hexdigest()


# The expert's stored system prompt is only this marker. The OCTOP guard replaces it on every research
# model call with the workspace skill edited in OCTOP (expert -> skill list -> a-share-hotspot-scout).
SYSTEM_PROMPT_MARKER = "<<STOCK_NATIVE_RESEARCH_SKILL>>"


def native_system_prompt():
    return (SYSTEM_PROMPT_MARKER + "\n本专家的研判规则在 OCTOP「编辑专家 → 技能列表 → a-share-hotspot-scout」中维护，"
            "每次研判调用模型前由守卫读取该技能全文替换本行；技能缺失或损坏时使用上一份通过检查的版本。\n")


def skill_body():
    """Skill text as installed in the OCTOP workspace: without front matter, so no skill listing is produced."""
    text = skill_text()
    if text.startswith("---\n"):
        text = text.split("---\n", 2)[2].lstrip("\n")
    return text


def compact_instructions():
    """READY text for the current contract. The full skill is the expert system prompt, installed with readback."""
    return (f"按系统提示中的技能 a-share-hotspot-scout（version: {CONTRACT}）研判本轮。"
            f"本轮契约：numeric_contract={CONTRACT}；etf_selection_contract=explicit-etfs-v1；"
            f"buy_priority_contract={BUY_PRIORITY_CONTRACT}。顺位只决定买入先后：未给顺位、或顺位与理由及载体事实不一致的板块，"
            "由程序排到队尾并记录原因，仍可能买入；确定不买时 etf_choices 留空。")
