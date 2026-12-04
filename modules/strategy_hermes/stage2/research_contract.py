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


def compact_instructions():
    """READY text for the current contract. The full skill is the expert system prompt, installed with readback."""
    return (f"按系统提示中的技能 a-share-hotspot-scout（version: {CONTRACT}，sha256={skill_sha256()}）研判本轮。"
            f"本轮契约：numeric_contract={CONTRACT}；etf_selection_contract=explicit-etfs-v1；"
            f"buy_priority_contract={BUY_PRIORITY_CONTRACT}。顺位只决定买入先后：未给顺位、或顺位与理由及载体事实不一致的板块，"
            "由程序排到队尾并记录原因，仍可能买入；确定不买时 etf_choices 留空。")
