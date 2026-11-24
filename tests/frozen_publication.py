"""Exercise publication with an explicitly supplied frozen input and clock."""
from modules.strategy_hermes.stage2.etf_representativeness import freeze_policy
from modules.strategy_hermes.stage2.penetration import freeze_pair_facts
from modules.strategy_hermes.stage2.native_rounds import _request
from modules.strategy_hermes.stage2.worker import RequestBudget, due_round, publish_round


def frozen_context(mapping, at):
    policy = freeze_policy(mapping, at)
    return dict(etf_policy=policy, etf_pair_facts=freeze_pair_facts(mapping, at, mapping["sectors"], policy))


def publish_sample(ledger, now, days, mapping, market, analyst):
    slot = due_round(now, days)
    if slot is None:
        return "NO_DUE_ROUND"
    day, slot, planned = slot
    claim = ledger.claim_round(day, slot, planned)
    if claim is None:
        return "ROUND_ALREADY_CLAIMED"
    budget = RequestBudget(ledger, claim)
    try:
        request = _request(ledger, claim, market)
        if hasattr(analyst, "prepare"):
            context = analyst.prepare(request, budget)
            envelope = analyst(context, budget)
        else:
            context = frozen_context(mapping, planned)
            envelope = budget.call("hermes", lambda timeout: analyst(request, budget, timeout), attempts=2, timeout=35)
        return publish_round(ledger, claim, envelope, days, mapping, market, prepared=context)
    except Exception as exc:
        ledger.fail_round(claim, type(exc).__name__)
        raise
