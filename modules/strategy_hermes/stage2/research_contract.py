"""Version and text shared by the worker and OCTOP configuration."""
from pathlib import Path

CONTRACT = "scoped-facts-v2"
BUY_PRIORITY_CONTRACT = "eligible-entries-v1"
BOARD_FACTS = ("sector_return", "sector_change", "sector_breadth")
SKILL_PATH = Path(__file__).resolve().parents[3] / "skills/a-share-hotspot-scout/SKILL.md"


def skill_text():
    return SKILL_PATH.read_bytes().decode("utf-8")
