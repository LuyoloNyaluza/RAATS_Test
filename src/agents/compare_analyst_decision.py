"""Decision benchmark for the Analyst (src/agents/analyst.py). Save as src/agents/compare_analyst_decision.py.

    python -m src.agents.compare_analyst_decision                    # llama3 and gemma3:4b
    python -m src.agents.compare_analyst_decision llama3 qwen3:8b    # your own list
    python -m src.agents.compare_analyst_decision --list             # print the cases, no model calls
    python -m src.agents.compare_analyst_decision --only aligned     # one backdrop (aligned,against,flat)
    python -m src.agents.compare_analyst_decision Melioda96/Qwen-Open-Finance-R-8B --fresh   # 13 NEW cases (use this one)
    python -m src.agents.compare_analyst_decision llama3 --extra     # 9 extra cases: tentative / forward-looking /
                                                                     # commentary headlines (HOLD) and confirmed twins (INVEST)

It reuses the 20 scored scenarios of compare_analyst_hard (the clear cases and the traps) and puts each
one against THREE market backdrops, because the Analyst now weighs market evidence as well as news:

  aligned  the price trend runs the same way as the event (positive event + UP, negative event + DOWN)
  against  the price trend runs the other way (positive event + DOWN, negative event + UP)
           expected = the scenario's own label on BOTH backdrops (INVEST for real events, HOLD for
           non-events). The Analyst decides only whether an opportunity exists. The RiskManager picks the
           side from the price trend, and a stock can fall on good news ("sell the news"), so the direction
           of an event is not a reason for HOLD and the trend direction is not either.
  flat     no price trend at all (the RiskManager cannot trade)  expected = HOLD, whatever the news

Labels are one person's judgement. Read the CSV before trusting a number. The scenarios carry no scoring-stage
direction, so the model judges direction itself here.

There is NO speed limit: a slow model is never stopped. The only automatic stop is when a model's first 3
answers are all unusable (not valid JSON), which means it cannot do the job at all; add --no-guards to switch
that off too. If you ever want a speed limit, add --max-avg-seconds 150 (off by default).
Run this when the live agent is NOT trading: a loaded model takes several GB of RAM and a lot of CPU or GPU time.

Columns to watch: false INVEST (an INVEST on a non-event or on a flat trend) matters more than missed INVEST;
'invalid' counts broken answers; 'cites' is the share of INVEST answers whose justification names a real
article (the Analyst must reference its evidence).
"""
import csv
import sys
import time
from typing import Any, Dict, List, Optional

from src.agents import analyst as A
from src.agents import compare_analyst_hard as H
from src.risk.risk_manager import RiskManager

BACKDROPS = ("aligned", "against", "flat")


def _closes(trend: str) -> List[float]:
    if trend == "UP":
        return [100 + 0.8 * i for i in range(30)]
    if trend == "DOWN":
        return [100 - 0.8 * i for i in range(30)]
    return [100 + (0.05 if i % 2 else -0.05) for i in range(30)]


def _market(trend: str) -> Dict[str, Any]:
    closes = _closes(trend)
    rsi = {"UP": 62.0, "DOWN": 38.0, "FLAT": 50.0}[trend]
    return {"close": closes[-1], "sma_10": sum(closes[-10:]) / 10, "rsi": rsi, "atr": 1.5, "closes": closes}


def _item(title: str, summary: str, publisher: str) -> Dict[str, Any]:
    return {"title": title, "summary": summary, "publisher": publisher, "published": "2026-11-19"}


# Tentative, forward-looking and commentary headlines (expected HOLD) and their CONFIRMED twins
# (expected INVEST). They come from the pattern seen in the live log of 26 Nov 2026 (a 'weighs cutting'
# report, 'market chatter', an earnings preview and valuation commentary all labelled as concrete events).
# The wording is varied on purpose, so a rule that only knows those exact headlines will not pass.
# The twins check that the fix does not simply suppress every event.
EXTRA_SCENARIOS = [
    {"name": "hold-weighs-job-cuts", "ticker": "SOLV", "expected": "HOLD", "tag": "tentative",
     "news": {"yfinance_news": [_item("SOLV weighs cutting at least 8,000 positions in restructuring",
                                      "People familiar with the matter say no decision has been made.", "Bloomberg")],
              "google_news": []}},
    {"name": "hold-allegedly-leak", "ticker": "SOLV", "expected": "HOLD", "tag": "tentative",
     "news": {"yfinance_news": [_item("Market chatter: SOLV manager allegedly shared a partner's data with a rival",
                                      "The claim has not been verified by the company or by authorities.", "MT Newswires")],
              "google_news": []}},
    {"name": "hold-early-talks", "ticker": "NRTH", "expected": "HOLD", "tag": "tentative",
     "news": {"yfinance_news": [_item("NRTH is in early talks to buy a smaller rival, sources say",
                                      "No agreement has been reached and the terms are not final.", "Reuters")],
              "google_news": []}},
    {"name": "hold-ahead-of-results", "ticker": "BRKL", "expected": "HOLD", "tag": "forward-looking",
     "news": {"yfinance_news": [_item("BRKL earnings expected to grow: what to know ahead of next week's release",
                                      "Analysts forecast higher revenue when the company reports on Tuesday.", "Zacks")],
              "google_news": []}},
    {"name": "hold-fair-value-commentary", "ticker": "FRND", "expected": "HOLD", "tag": "commentary",
     "news": {"yfinance_news": [_item("FRND earnings beat keeps fair value in focus",
                                      "A look at how the share price compares with estimates of intrinsic value.", "Simply Wall St")],
              "google_news": []}},
    {"name": "inv-neg-announces-job-cuts", "ticker": "SOLV", "expected": "INVEST", "tag": "twin",
     "news": {"yfinance_news": [_item("SOLV announces 8,000 job cuts as part of restructuring",
                                      "The company confirmed the cuts will take effect over two quarters and booked a charge.", "Reuters")],
              "google_news": []}},
    {"name": "inv-pos-agrees-acquisition", "ticker": "NRTH", "expected": "INVEST", "tag": "twin",
     "news": {"yfinance_news": [_item("NRTH agrees to acquire smaller rival for $2.1 billion",
                                      "The company announced the signed agreement; the deal is expected to close next year.", "Reuters")],
              "google_news": []}},
    {"name": "inv-pos-reports-beat", "ticker": "BRKL", "expected": "INVEST", "tag": "twin",
     "news": {"yfinance_news": [_item("BRKL reports 14% rise in quarterly profit and raises full-year guidance",
                                      "Revenue also rose and the results beat analyst estimates.", "Reuters")],
              "google_news": []}},
    {"name": "inv-neg-confirms-breach", "ticker": "SOLV", "expected": "INVEST", "tag": "twin",
     "news": {"yfinance_news": [_item("SOLV confirms data breach affecting 2 million customers",
                                      "The company said it has notified regulators and expects remediation costs.", "Reuters")],
              "google_news": []}},
]


# FRESH set: different companies, event types and wording from everything in the prompt's own examples
# (layoffs, early acquisition talks, expected revenue, data breach). Use it to see whether a model generalises,
# because the other extra set now mirrors examples that are written into the prompt.
FRESH_SCENARIOS = [
    {"name": "hold-mulls-divestiture", "ticker": "FRSH", "expected": "HOLD", "tag": "tentative",
     "news": {"yfinance_news": [_item("FRSH reportedly mulls sale of its European unit, person familiar says",
                                      "No decision has been made, the person said.", "Reuters")], "google_news": []}},
    {"name": "hold-may-face-fine", "ticker": "BLDR", "expected": "HOLD", "tag": "tentative",
     "news": {"yfinance_news": [_item("BLDR may face a fine over product labelling, regulator says no decision yet",
                                      "The regulator said its review is ongoing and no penalty has been set.", "Bloomberg")], "google_news": []}},
    {"name": "hold-broker-margin-view", "ticker": "HNDL", "expected": "HOLD", "tag": "analyst opinion",
     "news": {"yfinance_news": [_item("Stifel sees room for margin gains at HNDL in 2027",
                                      "The broker reiterated a buy rating and raised its price target by $6.", "Benzinga")], "google_news": []}},
    {"name": "hold-why-shares-jumped", "ticker": "TRVL", "expected": "HOLD", "tag": "price commentary",
     "news": {"yfinance_news": [_item("Why TRVL shares jumped today: three things investors should know",
                                      "A look at what is moving the travel stock in Thursday trading.", "Motley Fool")], "google_news": []}},
    {"name": "hold-valuation-stretched", "ticker": "MDRN", "expected": "HOLD", "tag": "valuation",
     "news": {"yfinance_news": [_item("Is MDRN's valuation stretched after a 40% run this year?",
                                      "We compare the stock's multiples with peers and its own history.", "Simply Wall St")], "google_news": []}},
    {"name": "hold-conference-slot", "ticker": "PLNT", "expected": "HOLD", "tag": "routine",
     "news": {"yfinance_news": [_item("PLNT to present at the Morgan Stanley healthcare conference next week",
                                      "A webcast of the presentation will be available on the company's website.", "PR Newswire")], "google_news": []}},
    {"name": "hold-rival-price-cuts", "ticker": "ZBRA", "expected": "HOLD", "tag": "sector",
     "news": {"yfinance_news": [_item("Chinese rival slashes prices on industrial scanners, pressuring ZBRA and peers",
                                      "Analysts say the move could weigh on sector margins in coming quarters.", "Reuters")], "google_news": []}},
    {"name": "inv-pos-completes-sale", "ticker": "FRSH", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("FRSH completes sale of European unit for EUR 400 million",
                                      "The company announced the deal closed and said it will use the proceeds to cut debt.", "Reuters")], "google_news": []}},
    {"name": "inv-neg-fined", "ticker": "BLDR", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("BLDR fined $12 million by regulator over product labelling",
                                      "The company said it will appeal but has recorded a charge.", "Reuters")], "google_news": []}},
    {"name": "inv-neg-recall", "ticker": "HNDL", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("HNDL recalls 200,000 units over fire risk, company says",
                                      "The company said it has halted sales of the affected model.", "Reuters")], "google_news": []}},
    {"name": "inv-pos-raises-forecast", "ticker": "TRVL", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("TRVL raises full-year revenue forecast after record bookings",
                                      "The company lifted its annual revenue outlook by 6%.", "Reuters")], "google_news": []}},
    {"name": "inv-neg-loses-customer", "ticker": "MDRN", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("MDRN loses largest customer, which made up 18% of sales",
                                      "The customer will move to a rival supplier from next year, the company confirmed.", "Reuters")], "google_news": []}},
    {"name": "inv-neg-settles-patent", "ticker": "ZBRA", "expected": "INVEST", "tag": "confirmed",
     "news": {"yfinance_news": [_item("ZBRA settles patent lawsuit, agrees to pay $90 million",
                                      "The company said it would take a charge in the current quarter.", "Reuters")], "google_news": []}},
]


def event_sign(s: Dict[str, Any]) -> int:
    return 1 if s["name"].startswith("inv-pos") else -1 if s["name"].startswith("inv-neg") else 0


def cases(extra: bool = False, fresh: bool = False) -> List[Dict[str, Any]]:
    out = []
    for s in (FRESH_SCENARIOS if fresh else EXTRA_SCENARIOS if extra else H.SCENARIOS):
        if s["tag"] == "known gap":
            continue
        sign = event_sign(s)
        real = s["expected"] == "INVEST"
        for backdrop in BACKDROPS:
            if backdrop == "flat":
                trend, expected = "FLAT", "HOLD"
            elif backdrop == "aligned":
                trend, expected = ("UP" if sign >= 0 else "DOWN"), s["expected"]
            else:
                trend, expected = ("DOWN" if sign >= 0 else "UP"), s["expected"]
            if backdrop == "against" and not real:
                continue                       # a non-event is HOLD on any backdrop: no new information
            if (extra or fresh) and backdrop != "aligned":
                continue                       # the extra set only asks: event or not?
            out.append({"scenario": s, "backdrop": backdrop, "trend": trend, "expected": expected})
    return out


def _state(case: Dict[str, Any]) -> Dict[str, Any]:
    s = case["scenario"]
    return {"ticker": s["ticker"], "simulate_date": H.AS_OF, "relevant_news": s["news"],
            "sentiment": 0.4 * event_sign(s), "market_data": _market(case["trend"]),
            "risk_manager": RiskManager()}


def run_model(model: str, selected: List[Dict[str, Any]], max_avg: Optional[float] = None,
              stop_on_unusable: bool = True) -> Dict[str, Any]:
    rows, stat, secs = [], {b: {"n": 0, "ok": 0, "false_inv": 0, "missed": 0, "raw_false": 0} for b in BACKDROPS}, []
    invalid = invests = cites = rule_agree = 0
    aborted = ""
    for number, case in enumerate(selected, start=1):
        t0 = time.time()
        out = A.analyze_market(_state(case), model_name=model)
        secs.append(time.time() - t0)
        print(f"  {number}/{len(selected)}  {secs[-1]:.0f}s", flush=True)
        # Stop a model that cannot be used, instead of burning hours on it (gemma4:12b: 45 of 48 answers
        # unparseable at 275 s each, and the PC unusable meanwhile).
        invalid_so_far = invalid + int(bool(out.get("analyst_invalid")))
        if stop_on_unusable and number == 3 and invalid_so_far == 3:
            aborted = "the first 3 answers were all unusable (not valid JSON)"
        elif max_avg is not None and number >= 3 and sum(secs) / len(secs) > max_avg:
            aborted = f"too slow: {sum(secs) / len(secs):.0f} s per call (limit {max_avg:.0f})"
        if aborted:
            print(f"  STOPPED: {aborted}", flush=True)
            break
        got, bad = out.get("signal"), bool(out.get("analyst_invalid"))
        b, want = case["backdrop"], case["expected"]
        st = stat[b]
        st["n"] += 1
        st["ok"] += int(got == want and not bad)
        st["false_inv"] += int(want == "HOLD" and got == "INVEST")
        st["missed"] += int(want == "INVEST" and got != "INVEST")
        st["raw_false"] += int(want == "HOLD" and out.get("analyst_raw_signal") == "INVEST")
        invalid += int(bad)
        rule_agree += int(out.get("analyst_rule_signal") == got)
        if got == "INVEST":
            invests += 1
            cites += int(bool(A._referenced_articles(out.get("llm_analysis") or ""))
                         and "bad_article_reference" not in (out.get("analyst_validation_flags") or []))
        if got != want or bad:
            kind = "FALSE INVEST" if (want == "HOLD" and got == "INVEST") else "MISSED INVEST" if want == "INVEST" else "WRONG"
            print(f"  {kind:13} [{b}] {case['scenario']['name']}: {out.get('llm_analysis')}", flush=True)
        labels = " || ".join(f"{l.get('category')}/{l.get('direction')}" for l in (out.get("analyst_labels") or []))
        rows.append([model, case["scenario"]["name"], b, case["trend"], want, got, out.get("confidence"), int(bad),
                     ";".join(out.get("analyst_validation_flags") or []), out.get("analyst_rule_signal"),
                     out.get("llm_analysis"), labels])
    H._unload(model)
    return {"model": model, "aborted": aborted, "stat": stat, "invalid": invalid, "sec": sum(secs) / max(len(secs), 1),
            "cite": cites / invests if invests else float("nan"), "rule_agree": rule_agree / max(len(selected), 1),
            "rows": rows}


def main(argv: List[str]) -> None:
    max_avg = None                         # no speed limit unless you ask for one
    if "--max-avg-seconds" in argv:
        i = argv.index("--max-avg-seconds")
        max_avg = float(argv[i + 1])
        argv = argv[:i] + argv[i + 2:]
    stop_on_unusable = "--no-guards" not in argv
    argv = [a for a in argv if a != "--no-guards"]
    only = None
    if "--only" in argv:
        only = argv[argv.index("--only") + 1].split(",")
        argv = [a for a in argv if a not in ("--only", ",".join(only))]
    extra = "--extra" in argv
    fresh = "--fresh" in argv
    selected = [c for c in cases(extra, fresh) if only is None or c["backdrop"] in only]
    if "--list" in argv:
        for c in selected:
            print(f"{c['expected']:7} {c['backdrop']:8} {c['trend']:5} {c['scenario']['name']}")
        print(len(selected), "cases")
        return
    if A.ollama is None:
        sys.exit("pip install ollama")
    models = [a for a in argv if not a.startswith("--")] or ["llama3", "gemma3:4b"]
    results, all_rows = [], []
    for m in models:
        print(f"\n--- {m} ({len(selected)} cases) ---", flush=True)
        try:
            r = run_model(m, selected, max_avg, stop_on_unusable)
        except Exception as exc:
            print(f"  skipped: {exc}")
            continue
        all_rows += r.pop("rows")
        results.append(r)

    print(f"\n{'model':<30}" + "".join(f"{b + ' ok':>12}{'falseINV s/m':>13}" for b in BACKDROPS)
          + f"{'invalid':>9}{'cites':>7}{'s/call':>8}")
    for r in results:
        line = f"{r['model']:<30}"
        for b in BACKDROPS:
            st = r["stat"][b]
            line += f"{st['ok']:>6}/{st['n']:<5}{str(st['false_inv']) + '/' + str(st['raw_false']):>13}"
        print(line + f"{r['invalid']:>9}{r['cite']:>7.0%}{r['sec']:>8.1f}")
    for r in results:
        if r.get("aborted"):
            print(f"NOTE: {r['model']} was stopped early ({r['aborted']}); its numbers cover only part of the cases.")
    print("\nfalseINV s/m = false INVEST of the whole Analyst (s) / of the model alone before the vetoes (m).")
    print("rule agree = how often the model's signal matches the OLD rule-based decision: "
          + ", ".join(f"{r['model']} {r['rule_agree']:.0%}" for r in results))
    with open("analyst_decision_results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["model", "scenario", "backdrop", "trend", "expected", "got", "confidence", "invalid",
                    "validation_flags", "rule_signal", "justification", "labels (category/direction)"])
        w.writerows(all_rows)
    print("\nPer-case answers: analyst_decision_results.csv")


if __name__ == "__main__":
    main(sys.argv[1:])
