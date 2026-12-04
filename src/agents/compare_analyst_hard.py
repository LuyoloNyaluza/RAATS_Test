"""Harder scenarios for the analyst (src/agents/analyst.py). Save as src/agents/compare_analyst_hard.py.

    python -m src.agents.compare_analyst_hard                       # llama3 and Qwen-Open-Finance-R-8B
    python -m src.agents.compare_analyst_hard llama3 gemma3:4b      # your own list
    python -m src.agents.compare_analyst_hard --list                # print scenarios, no model calls

The first 24 scenarios (all clear cases) gave llama3 and Qwen 100%, so they cannot separate the two.
These 21 are built to: negations, a verdict that sits in the summary and not the headline, a rumour
that is later confirmed, a material event buried among noise, a broker upgrade that contradicts a
real loss, retrospectives, unchanged guidance, routine financing, sector news that only names the
ticker. Company names are invented so a model cannot answer from what it already knows.

Each scenario is plain data: ticker, expected signal, hard flag, and the news in the same
{"yfinance_news": [...], "google_news": [...]} shape analyze_market reads. The runner passes it as
state["relevant_news"], exactly as trading_loop.py now does.

Labels are one person's judgement. Two scenarios are marked AMBIGUOUS in their note; edit EXPECTED
there if you disagree. A scenario tagged "known gap" documents current behaviour, not model quality.
"""
import csv
import sys
import time
from datetime import date, timedelta
from typing import Any, Dict, List

from src.agents import analyst as A

AS_OF = "2026-11-20"
_REF = date.fromisoformat(AS_OF)


def d(days_ago: int) -> str:
    return (_REF - timedelta(days=days_ago)).isoformat()


def yf(title: str, summary: str = "", ago: int = 1, publisher: str = "Reuters") -> Dict[str, Any]:
    return {"title": title, "summary": summary, "publisher": publisher, "published": d(ago)}


def gn(title: str, summary: str = "", ago: int = 1, source: str = "Market Wire") -> Dict[str, Any]:
    return {"title": title, "description": summary, "source": {"name": source}, "pubDate": d(ago)}


def sc(name, ticker, expected, news_yf=None, news_gn=None, note="", tag=""):
    return {"name": name, "ticker": ticker, "expected": expected, "note": note, "tag": tag,
            "news": {"yfinance_news": news_yf or [], "google_news": news_gn or []}}


SCENARIOS: List[Dict[str, Any]] = [
    # ------------------------------------------------------------ should be INVEST
    sc("inv-neg-bankruptcy", "KRNV", "INVEST",
       [yf("KRNV files for Chapter 11 bankruptcy protection",
           "The company cited unsustainable debt and said operations will continue during the restructuring.")]),
    sc("inv-pos-probe-dropped", "QRTZ", "INVEST",
       [yf("Regulator closes probe into QRTZ without imposing a fine",
           "The agency found no violations and ended its review of the company's pricing.")],
       note="negation: a probe ending is good news"),
    sc("inv-pos-verdict-in-summary", "VLTA", "INVEST",
       [yf("VLTA issues statement on third-quarter results",
           "Net profit rose 31% to $212 million, well above the $160 million analysts had expected.")],
       note="headline is neutral, the summary carries the event"),
    sc("inv-pos-confirmed-after-rumour", "BRLK", "INVEST",
       [yf("BRLK confirms agreement to be acquired at a 35% premium",
           "The board unanimously approved the all-cash deal.", ago=1)],
       [gn("Sources say BRLK in early talks to be acquired", "Nothing has been confirmed.", ago=4)],
       note="the earlier rumour must not cancel the later confirmation"),
    sc("inv-neg-buried-in-noise", "ZNTH", "INVEST",
       [yf("Broker trims ZNTH price target to $48", "The rating is unchanged.", ago=2),
        yf("ZNTH to present at healthcare conference next month", "A webcast will be available.", ago=2),
        yf("ZNTH halts shipments of its top product after a safety fault",
           "The product line is about 40% of revenue; the company gave no restart date.", ago=1)],
       [gn("Central bank holds rates; markets steady", "No change expected until spring.", ago=1),
        gn("Five healthcare stocks to watch this week", "ZNTH is among the names on the list.", ago=3),
        gn("ZNTH shares fall in Thursday trading", "Traders cited the shipment halt.", ago=1)],
       note="one real event among six items of noise"),
    sc("inv-pos-direct-rival-effect", "AVLN", "INVEST",
       [yf("Airline cancels 60-jet order with rival maker, signs for 60 AVLN jets instead",
           "AVLN confirmed the order, worth about $5 billion.")],
       note="news mentions a rival but states a specific, direct win for AVLN"),
    sc("inv-pos-loss-narrower", "SLVR", "INVEST",
       [yf("SLVR posts smaller-than-expected loss as revenue beats",
           "Loss of $0.08 per share against $0.31 expected; revenue rose 12%.")],
       note="a loss that beats expectations is positive"),
    sc("inv-neg-upgrade-vs-real-loss", "QNTL", "INVEST",
       [yf("Analyst upgrades QNTL, says valuation looks attractive", "Price target raised to $60.", ago=2),
        yf("QNTL loses its largest customer, about 30% of revenue",
           "The customer will move to a competitor from January.", ago=1)],
       note="the positive broker opinion must be ignored, the customer loss counts"),

    # ------------------------------------------------------------ should be HOLD
    sc("hold-beat-and-cut-one-article", "CLXN", "HOLD",
       [yf("CLXN beats earnings estimates but cuts annual outlook",
           "Shares fell as guidance disappointed investors.")],
       note="AMBIGUOUS: one article, two opposite material facts, one label allowed. Expected HOLD "
            "(neutral direction); a model that picks either side makes a trade on half the news."),
    sc("hold-rumour-denied", "MRVN", "HOLD",
       [yf("MRVN denies report it is exploring a sale", "A spokesperson called the report speculation.")]),
    sc("hold-guidance-reaffirmed", "MRDN", "HOLD",
       [yf("MRDN reaffirms full-year guidance after investor meetings",
           "The company said nothing had changed since its last update.")],
       note="guidance_change only when guidance changes"),
    sc("hold-results-in-line", "FRNT", "HOLD",
       [yf("FRNT quarterly results in line with expectations; outlook unchanged",
           "Revenue and profit were within a cent of forecasts.")]),
    sc("hold-routine-refinancing", "HRZN", "HOLD",
       [yf("HRZN completes scheduled refinancing of maturing notes on similar terms",
           "The new notes carry a coupon close to the old ones.")],
       note="debt offering is on the corporate_action list, but this one changes nothing"),
    sc("hold-buyback-renewal", "PLMR", "HOLD",
       [yf("PLMR board renews annual share buyback programme at the same size",
           "The authorisation mirrors last year's.")]),
    sc("hold-sensational-headline", "GLXY", "HOLD",
       [yf("GLXY stock rockets", "Shares rose 1.8% in thin volume. No company news was reported.")],
       note="exciting headline, empty summary"),
    sc("hold-other-companies-merge", "WLKR", "HOLD",
       [yf("Rivals CDNZ and TRVX agree to merge, reshaping the sector",
           "WLKR, the third-largest player, is mentioned only as a remaining competitor.")],
       note="sector news that names the ticker without stating an effect on it"),
    sc("hold-earnings-preview", "ASTR", "HOLD",
       [yf("ASTR expected to post a strong quarter, analysts say ahead of Thursday's results",
           "Consensus is for a 9% rise in profit.")]),
    sc("hold-supplier-indirect", "SWKL", "HOLD",
       [yf("Large phone maker trims production plans for next quarter",
           "Component suppliers, including SWKL, may feel the pinch, analysts said.")],
       note="indirect, hedged effect on the ticker"),
    sc("hold-retrospective", "BRND", "HOLD",
       [yf("A year after its record recall, BRND's reputation has recovered, customers say",
           "A survey found most buyers would purchase the brand again.", ago=2)],
       note="old event revisited, nothing new happened"),
    sc("hold-ceo-comment", "TLMS", "HOLD",
       [yf("TLMS chief says demand 'remains solid'", "He gave no figures in the interview.")]),

    # ------------------------------------------------------------ documents current behaviour
    sc("det-material-after-10th", "ZRTX", "INVEST",
       [yf(f"ZRTX routine notice {i}", "Scheduled filing, no change.", ago=1 + i % 3) for i in range(10)],
       [gn("ZRTX recalls its flagship product after a safety fault",
           "Shipments stop immediately; the recall covers all units.", ago=1)],
       note="KNOWN GAP, not a model test: only the first 10 eligible articles (Yahoo first, then "
            "Google) reach the model, in feed order, so this material article is dropped and the "
            "result is HOLD. Expected INVEST is what you would want.",
       tag="known gap"),
]


def _state(s: Dict[str, Any]) -> Dict[str, Any]:
    return {"ticker": s["ticker"], "simulate_date": AS_OF, "relevant_news": s["news"],
            "sentiment": 0.0}


def _unload(model: str) -> None:
    try:
        A.ollama.generate(model=model, prompt="", keep_alive=0)
    except Exception:
        pass


def run_model(model: str, scenarios: List[Dict[str, Any]]) -> Dict[str, Any]:
    rows, correct, scored, false_inv, missed, invalid, secs = [], 0, 0, 0, 0, 0, []
    for s in scenarios:
        t0 = time.time()
        out = A.analyze_market(_state(s), model_name=model)
        secs.append(time.time() - t0)
        got = out.get("signal")
        bad = bool(out.get("analyst_invalid"))
        invalid += bad
        counted = s["tag"] != "known gap"
        ok = got == s["expected"] and not bad
        if counted:
            scored += 1
            correct += ok
            if s["expected"] == "HOLD" and got == "INVEST":
                false_inv += 1
            if s["expected"] == "INVEST" and got != "INVEST":
                missed += 1
        if not ok:
            flag = "FALSE INVEST" if (s["expected"] == "HOLD" and got == "INVEST") else \
                   "MISSED INVEST" if s["expected"] == "INVEST" else "WRONG"
            print(f"  {flag} {s['name']}: {out.get('llm_analysis')}", flush=True)
        labels = " || ".join(
            f"{l.get('category')}/{l.get('direction')}: {str(l.get('title'))[:70]}"
            for l in (out.get("analyst_labels") or []))
        rows.append([model, s["name"], s["expected"], got, int(bad),
                     ";".join(out.get("analyst_validation_flags") or []),
                     out.get("news_tone"), out.get("llm_analysis"), labels, s["tag"]])
    _unload(model)
    return {"model": model, "acc": correct / max(scored, 1), "false_inv": false_inv,
            "missed": missed, "invalid": invalid, "sec": sum(secs) / len(secs), "rows": rows}


def main(argv: List[str]) -> None:
    if "--list" in argv:
        for s in SCENARIOS:
            print(f"{s['expected']:7s} {s['name']:34s} {s['note'][:70]}")
        return
    if A.ollama is None:
        sys.exit("pip install ollama")
    models = [a for a in argv if not a.startswith("--")] or [
        "llama3", "Melioda96/Qwen-Open-Finance-R-8B"]
    results, all_rows = [], []
    for m in models:
        print(f"\n--- {m} ({len(SCENARIOS)} scenarios) ---", flush=True)
        try:
            r = run_model(m, SCENARIOS)
        except Exception as exc:
            print(f"  skipped: {exc}")
            continue
        all_rows += r.pop("rows")
        results.append(r)
    n_inv = sum(1 for s in SCENARIOS if s["expected"] == "INVEST" and s["tag"] != "known gap")
    n_hold = sum(1 for s in SCENARIOS if s["expected"] == "HOLD")
    print(f"\n{'model':<36}{'acc':>6}{'missed':>9}{'false INV':>11}{'invalid':>9}{'s/call':>8}")
    for r in sorted(results, key=lambda r: -r["acc"]):
        print(f"{r['model']:<36}{r['acc']:>6.0%}{r['missed']:>6}/{n_inv:<2}{r['false_inv']:>8}/{n_hold:<2}"
              f"{r['invalid']:>9}{r['sec']:>8.1f}")
    with open("analyst_hard_results.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["model", "scenario", "expected", "got", "invalid", "validation_flags",
                    "news_tone", "justification", "labels (category/direction: title)", "tag"])
        w.writerows(all_rows)
    print("\nPer-article labels for every scenario: analyst_hard_results.csv")
    print("\nA false INVEST puts a trade on non-news; a missed INVEST only skips one. "
          "det-material-after-10th is excluded from accuracy (known gap).")


if __name__ == "__main__":
    main(sys.argv[1:])