"""Publication-time check that an explicit buy priority agrees with its own rationale and carrier facts.

The check only demotes: a flagged sector loses its rank and joins the tail of the buy order, where the
account may still buy it. It never removes an ETF from the account's choices.

Applies only to rounds frozen with ``VERSION`` in ``input_meta.octop.buy_priority_guard_version``.
Historical reports keep their committed order and replay unchanged.
"""
from decimal import Decimal

from .penetration import number

VERSION = "priority-demotion-v1"
ENTRY_PHASES = frozenset(("NEW", "STRENGTHEN"))
HALF = Decimal("0.5")
# Conclusions the skill forbids for a priority. Matched in the model's own qualitative rationale.
CONTRADICTION_TERMS = (
    "修复性", "而非主线", "非主线增强", "中军回落", "权重回落", "载体未同步", "未同步",
    "成分加权仍回落", "成分加权回落", "纯度偏低", "执行资料未齐", "明显领先", "透支", "分化",
)
# A term directly preceded by one of these is a denial ("未见透支"), not a conclusion.
NEGATIONS = ("未见", "未现", "未有", "并无", "没有", "并非", "无", "未", "不")


def contradiction(text):
    """Return the first forbidden conclusion stated (not denied) in ``text``."""
    if not isinstance(text, str):
        return None
    for term in CONTRADICTION_TERMS:
        start = text.find(term)
        while start >= 0:
            before = text[max(0, start - 2):start]
            if not any(before.endswith(word) for word in NEGATIONS):
                return term
            start = text.find(term, start + 1)
    return None


def sector_reason(phase, decision, explanation):
    """Sector-wide reason for demoting an entry sector to the tail of the buy order."""
    if phase not in ENTRY_PHASES:
        return None
    if "buy_priority" not in decision:
        return "PRIORITY_NOT_GIVEN"
    if not isinstance(explanation, dict) or explanation.get("source") != "AI_WITH_FACTS":
        return "RESEARCH_MISSING"
    term = contradiction(explanation.get("qualitative_rationale"))
    return "RATIONALE_CONTRADICTION:" + term if term else None


def etf_reason(context, code):
    """Carrier facts frozen in this round's ETF options; missing facts are never flagged."""
    products = {row.get("etf"): row for row in (context.get("etf_options") or {}).get("products", ())
                if isinstance(row, dict)}
    product = products.get(code)
    if product is None:
        return None
    board = number((context.get("facts") or {}).get("board_return_ratio"))
    matched = number(product.get("matched_weighted_ret"))
    rising = number(product.get("rising_exposure_share"))
    if board is not None and matched is not None and board != 0 and matched != 0 and (board > 0) != (matched > 0):
        return "CARRIER_DIVERGENT"
    if rising is not None and rising < HALF:
        return "CARRIER_BREADTH_LOW"
    return None


def evaluate(phase, decision, explanation, context, choices):
    """Return ``{"sector": reason|None, "etfs": {code: reason}}`` when anything is flagged."""
    if not choices or phase not in ENTRY_PHASES:
        return None
    sector = sector_reason(phase, decision or {}, explanation)
    etfs = {code: reason for code in choices if (reason := etf_reason(context, code))}
    if not sector and not etfs:
        return None
    return dict(sector=sector, etfs=etfs)


def demotion(guard, sid, codes):
    """Reason to demote one sector given its admitted codes, plus carrier notes for those codes.

    A sector is demoted for a sector-wide reason, or when every admitted ETF has a carrier flag.
    A flag on only some of its ETFs is recorded and leaves the rank unchanged.
    """
    entry = (guard or {}).get(sid)
    if not entry or not codes:
        return None, {}
    notes = {code: entry["etfs"][code] for code in codes if code in entry.get("etfs", {})}
    if entry.get("sector"):
        return entry["sector"], notes
    if notes and len(notes) == len(codes):
        reasons = sorted(set(notes.values()))
        return reasons[0] if len(reasons) == 1 else "CARRIER_FLAGS", notes
    return None, notes
