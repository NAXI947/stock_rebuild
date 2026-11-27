"""Isolate P2 with the two real 512480 reports, two saved sides and an already-authorized overnight exit."""
import argparse
from copy import deepcopy
import json
from pathlib import Path

from modules.strategy_hermes import account_v22 as engine
from modules.strategy_hermes.ledger import encode, fingerprint
from modules.strategy_hermes.simulator import Calendar, decimal
from modules.strategy_hermes.stage2.v22_inputs import published_event
from modules.strategy_hermes.stage2.v22_replay import apply
from modules.strategy_hermes.v22_views import project_totals


ETF = "512480.SH"
SECTOR = "kaipanla:801001"
ENTRY = "octop-7ddbbe383f2fecf8f99e2f280321"
REENTRY = "octop-76e65682569683a263097fd4cae3"


def require(test, message):
    if not test:
        raise ValueError(message)


def check(bundle, costs, expected):
    revision = bundle["strategy_revision"]
    state = engine.account(bundle["capital"], bundle["ratchet_parameters"], costs, strategy_revision=revision)
    calendar = Calendar(bundle["calendar"])
    reports = {e["report"]["id"]:e for e in bundle["events"] if e["kind"]=="publication"}

    def apply_report(identifier):
        saved = reports[identifier]
        # A measured .020 on the first cycle holds the old hard stop constant across the three fee cases.
        at = published_event(saved["report"], saved["context"], saved["regime"],
                             {ETF:"0.020000"}, strategy_revision=revision)
        at["choices"] = [c for c in at["choices"] if c["etf"]==ETF and c["sector"]==SECTOR]
        require(len(at["choices"])==1, "formal report did not admit the target ETF")
        apply(state,at,calendar)
        return at["sectors"][SECTOR]["evidence_key"]

    def apply_quote(prefix):
        records = [e for e in bundle["events"] if e["kind"]=="snapshot" and e["at"].startswith(prefix)]
        require(len(records)==1, "missing unique recorded TickFlow sample: "+prefix)
        saved = records[0]
        event = {key:saved[key] for key in ("at","data_at","id")}
        # Scope this recorded side to the order created by the one-ETF counterfactual.
        order = engine.active(state,ETF)
        event.update(kind="quote",etf=ETF,quote=deepcopy(saved["quotes"][ETF]) | saved["books"][ETF],
                     depth_order_ids=[order["id"]] if order else [])
        apply(state,event,calendar)

    first_key = apply_report(ENTRY)
    apply_quote("2026-11-26T10:37:36")
    require(state["fills"][-1]["quantity"]==14000,"reference quantity changed")
    apply_quote("2026-11-26T14:04:41")
    order = engine.active(state,ETF)
    require(order["reason"]=="STOP_LOSS_HIT" and order["state"]=="PENDING"
            and state["positions"][ETF]["book"]["lots"][0]["sellable_from"]=="2026-11-27",
            "overnight hard stop was not pending against a T+1 lot")
    # P2's precondition is a released, fully executable T-1 stop. Hold P1's reviewed state fixed,
    # using the recorded sale date. Fee/sale/settlement fields are produced solely by the engine.
    order["reviewed_day"]="2026-11-27"
    apply_quote("2026-11-27T09:38:13")
    settled = state["stop_settlements"][ETF]
    require(ETF not in state["positions"], "sale failed to close the position")
    require(settled["fee_basis"]=="NET" and settled["fee_version"],"cycle has no net fee snapshot")
    position = state["closed_cycles"][-1]
    require(settled["realized_pnl"] == position["book"]["realized"] == expected, "unexpected whole-cycle profit")
    new_key = apply_report(REENTRY)
    admitted = engine.active(state,ETF)
    require(bool(admitted)==(decimal(expected)>=0), "reentry gate disagreed with realized profit")
    if not admitted:
        require(state["audit"][-1]["reason"]=="SKIP_STOPPED_TODAY", "unexpected denial reason")
    else:
        require(admitted["action"]=="BUY", "wrong reentry action")
    entries = [{k:f[k] for k in ("action","at","quantity","price","amount","fee","fee_version")} for f in state["fills"]]
    require(len(entries)==2 and all(f["quantity"]==14000 for f in entries),"unexpected counterfactual fills")
    require(decimal(state["cash"])==decimal(bundle["capital"])+decimal(expected),"cash does not reconcile")
    stats=project_totals(state)
    require(stats["NET"]["closed"]==1 and stats["GROSS"]["closed"]==0,"wrong profit bucket")
    return dict(costs=costs,expected=expected,realized=settled["realized_pnl"],cash=state["cash"],fills=entries,
                reentry="PENDING_BUY" if admitted else "SKIP_STOPPED_TODAY",fee_version=settled["fee_version"],
                original_evidence=first_key,subsequent_evidence=new_key,
                stop_triggered=settled["stop_triggered_date"],closed=settled["closed_at"])


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle",type=Path)
    args=parser.parse_args()
    bundle=json.loads(args.bundle.read_text())
    cases = [(dict(fee_rate="0.0001",minimum_fee=minimum,slippage_bps=bps),expected)
             for minimum,bps,expected in (("5.00","1","2.01"),("7.00","0","0.00"),("7.01","0","-0.02"))]
    results=[check(bundle,costs,expected) for costs,expected in cases]
    print(encode(dict(status="PASS",input_sha=fingerprint(bundle),reports=[ENTRY,REENTRY],
                      constructed=["single admitted ETF", "fixed ATR 0.020000", "P1 already released overnight exit"],
                      cases=results)))


if __name__=="__main__":
    main()
