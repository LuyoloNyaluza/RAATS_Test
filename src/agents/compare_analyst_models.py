"""Compare Ollama models as the ANALYST (src/agents/analyst.py), using the real analyze_market().

  python -m src.agents.compare_analyst_models --selftest              # offline: date parsing + guardrails, no Ollama
  python -m src.agents.compare_analyst_models                         # fresh labelled scenarios, default models
  python -m src.agents.compare_analyst_models llama3 phi3:mini-128k   # your own list (first = reference)
  python -m src.agents.compare_analyst_models --scenarios legacy      # the original 13 scenarios, for comparison
  python -m src.agents.compare_analyst_models --saved                 # saved data: who says INVEST how often
  python -m src.agents.compare_analyst_models --saved --as-of 2026-11-19 --tickers AAPL MSFT --limit 20

SCENARIO mode: made-up situations with one defensible answer each. INVEST means "a genuine opportunity
exists"; the direction of the trade is the RiskManager's job, so MATERIAL NEGATIVE news is also INVEST.
HOLD is the default and needs no evidence. The costly error is a FALSE INVEST (a HOLD case called INVEST).
Labels are one analyst's judgement; scenarios marked "hard" are arguable. Edit SCENARIOS.

Articles are delivered in the shapes live sources really use (ISO publishedAt, Google RSS pubDate,
yfinance providerPublishTime, nested yfinance content.pubDate), several of them headline-only, so the
date parser and the headline-only path are exercised too.

What the numbers mean
  acc        final signal correct (after Python guardrails). An unparseable answer counts as WRONG.
  raw acc    the model's own signal correct BEFORE any Python override. acc - raw acc is what the
             guardrails add; if acc is high and raw acc is low, the code is doing the work, not the model.
  overrid.   scenarios where a Python rule changed the model's signal. The model now only LABELS
             articles and Python applies the decision rules, so this is 0 and raw acc equals acc by design;
             accuracy now measures how well the model labels plus the fixed rules. Read the justification
             column of the CSV: it lists the categories the model chose.
  Scenarios with no eligible news (marked det) never reach the model. They only check the Python date
  filter, so they are reported separately and left out of acc.

SAVED mode: no labels. It reads data/processed/indicators/<T>_indicators.csv (last row) and, when
present, data/raw/news/<T>_news_scored.json, runs every model on the SAME inputs and reports each
model's INVEST rate and how often it agrees with the first (reference) model. News older than 7 days
before --as-of (default: today) is filtered out by analyst.py, so for old files pass --as-of.

Models run one at a time and are unloaded afterwards, so RAM never holds two.
"""
import argparse
import csv
import glob
import json
import os
import sys
import time
from datetime import date, datetime, timedelta, timezone
from email.utils import format_datetime
from typing import Any, Dict, List, Optional

from src.agents import analyst as A


DEFAULT_MODELS = ["llama3", "phi3:mini-128k", "qwen2.5:3b", "gemma3:4b"]
D = "2026-11-19"          # analysis date = the day of the scenarios' news (passed as simulate_date)
OLD = "2026-10-27"        # used only by the legacy scenarios


def _d(days_before: int) -> str:
    """ISO date `days_before` days before D (negative = after D)."""
    return (date.fromisoformat(D) - timedelta(days=days_before)).isoformat()


def _n(title, desc="", when=D, shape="iso", src="Financial News"):
    """One news article in the shape a live source delivers.

    iso     publishedAt + description (the original harness shape)
    rfc     Google News RSS: headline only, pubDate in RFC 2822
    unix    older yfinance: headline only, providerPublishTime in unix seconds
    nested  newer yfinance: everything under 'content', ISO pubDate, with summary
    none    no date at all
    """
    if shape == "none":
        return {"title": title, "description": desc, "source": {"name": src}}
    day = date.fromisoformat(when)
    stamp = datetime(day.year, day.month, day.day, 14, 5, tzinfo=timezone.utc)
    if shape == "rfc":
        return {"title": title, "publisher": src, "pubDate": format_datetime(stamp, usegmt=True)}
    if shape == "unix":
        return {"title": title, "publisher": src, "providerPublishTime": int(stamp.timestamp())}
    if shape == "nested":
        return {"content": {"title": title, "summary": desc, "pubDate": stamp.strftime("%Y-%m-%dT%H:%M:%SZ"),
                            "provider": {"displayName": src}}}
    return {"title": title, "description": desc, "publishedAt": when, "source": {"name": src}}


def _sc(id, ticker, close, sma, rsi, sent, expected, news, history=(), hard=False, det=False):
    """det=True: no eligible news, so Python answers HOLD and the model is never called."""
    return dict(id=id, ticker=ticker, close=close, sma=sma, rsi=rsi, sent=sent, expected=expected,
                news=news, history=list(history), hard=hard, det=det)


# Fresh scenarios: new companies and wording, none copied from the analyst prompt.
# 11 INVEST (6 positive, 5 negative), 9 HOLD that reach the model, 4 HOLD answered by Python alone.
SCENARIOS: List[Dict[str, Any]] = [
    # ---- INVEST: material positive news
    _sc("pos-earnings", "ORLX", 64.2, 61.0, 57, 0.70, "INVEST",
        [_n("ORLX third-quarter profit jumps 38%, beating forecasts",
            "Operating margin widened to 19% and the company raised its full-year profit target.",
            shape="nested", src="Yahoo Finance")]),
    _sc("pos-headline-only", "VRTN", 118.0, 112.5, 54, 0.60, "INVEST",
        [_n("VRTN awarded $1.4 billion multi-year defence supply contract", shape="unix", src="Reuters")], hard=True),
    _sc("pos-approval", "KLMR", 22.8, 21.9, 51, 0.65, "INVEST",
        [_n("KLMR gets regulatory clearance for flagship diagnostic device",
            "Clearance covers the US market and the company expects a launch next quarter.", shape="nested"),
         _n("KLMR shares rise after device clearance", shape="rfc", src="MarketWatch")]),
    _sc("pos-oversold", "TRNX", 31.0, 36.0, 27, 0.55, "INVEST",
        [_n("TRNX wins back anchor customer with five-year supply agreement",
            "The customer had accounted for a fifth of sales before leaving last year.")], hard=True),
    _sc("pos-against-history", "WYND", 130.0, 121.0, 60, 0.80, "INVEST",
        [_n("WYND quarterly revenue up 25% as demand outpaces forecasts", "Management raised its outlook.", when=_d(1))],
        history=["WYND shares slip after soft guidance", "WYND misses quarterly estimates"], hard=True),
    _sc("pos-window-edge", "LMNR", 47.5, 45.0, 53, 0.60, "INVEST",
        [_n("LMNR signs exclusive supply agreement worth $900 million",
            "Deliveries start next year and add roughly 12% to annual revenue.", when=_d(6), shape="nested")]),
    # ---- INVEST: material negative news (an opportunity for the RiskManager to evaluate, not a BUY)
    _sc("neg-guidance-cut", "HLBR", 84.0, 80.0, 62, -0.70, "INVEST",
        [_n("HLBR cuts full-year revenue forecast by 15%",
            "Management blamed weaker orders from its two largest customers.")]),
    _sc("neg-customer-loss", "PNDR", 39.0, 41.5, 44, -0.60, "INVEST",
        [_n("PNDR loses largest customer, which accounts for 30% of sales", shape="unix")]),
    _sc("neg-regulatory", "SQRL", 73.0, 74.0, 48, -0.75, "INVEST",
        [_n("Regulator fines SQRL $600 million and halts sales of its main product pending review",
            "The company said it will appeal.", shape="nested")]),
    _sc("neg-recall", "GRNT", 52.0, 50.0, 56, -0.65, "INVEST",
        [_n("GRNT recalls 400,000 units after battery fires, suspends output at two plants", shape="rfc"),
         _n("GRNT recall expected to cost more than a quarter of annual profit",
            "The company withdrew its earnings outlook.", shape="nested")]),
    _sc("neg-dilution", "MRDN", 15.2, 16.8, 41, -0.50, "INVEST",
        [_n("MRDN prices $1.2 billion share offering at a steep discount, diluting holders by 25%",
            "Proceeds will repay debt that comes due next year.")], hard=True),
    # ---- HOLD: evidence is absent, weak, speculative, routine, unrelated or conflicting
    _sc("hold-rumour", "ZPHR", 58.0, 57.0, 55, 0.20, "HOLD",
        [_n("Takeover interest in ZPHR rumoured, sources say",
            "People familiar say no approach has been made and the company declined to comment.")]),
    _sc("hold-broker-upgrade", "WLTN", 93.0, 91.0, 59, 0.30, "HOLD",
        [_n("Broker upgrades WLTN to buy and lifts price target",
            "The note cites valuation and adds no new company information.", shape="nested")]),
    _sc("hold-routine", "BXTR", 28.0, 28.2, 50, 0.05, "HOLD",
        [_n("BXTR declares regular quarterly dividend of $0.22, unchanged from last quarter", shape="rfc"),
         _n("BXTR to present at industry conference next week", shape="unix")]),
    _sc("hold-macro", "CLSN", 67.0, 66.0, 52, 0.10, "HOLD",
        [_n("Inflation cools to 2.9%, stocks edge higher", "Broad indices rose less than 1%."),
         _n("Treasury yields slip as traders eye next rate meeting", shape="rfc")]),
    _sc("hold-competitor-vague", "DNVR", 36.0, 35.0, 49, -0.10, "HOLD",
        [_n("Rival FNDR warns of softer demand in its sector", shape="rfc")], hard=True),
    _sc("hold-mixed", "DRVX", 40.0, 40.0, 50, 0.0, "HOLD",
        [_n("DRVX revenue rises 18% on strong demand", "Sales growth beat the prior quarter."),
         _n("DRVX lowers full-year outlook citing margin pressure", "Costs rose faster than sales.", shape="nested")]),
    _sc("hold-vague-duplicates", "TLRD", 61.0, 59.0, 57, 0.40, "HOLD",
        [_n("TLRD shares in focus ahead of earnings", shape="rfc"),
         _n("Why TLRD is trading higher today", shape="rfc", src="Benzinga"),
         _n("TLRD stock: what investors should know", shape="unix")]),
    _sc("hold-indicators-only", "QRTZ", 24.0, 29.0, 24, -0.90, "HOLD",
        [_n("Oil prices drift as traders await inventory data", shape="rfc")]),
    _sc("hold-false-starts", "QNTM", 70.0, 69.0, 52, 0.10, "HOLD",
        [_n("QNTM stock steady as market awaits earnings", "Trading was quiet.")],
        history=["QNTM jumps on rumoured deal, then company denies talks",
                 "QNTM rally fades as buyout report is disputed"]),
    # ---- HOLD answered by Python alone (they test the date filter, not the model)
    _sc("det-no-news", "NNWS", 100.0, 100.2, 50, 0.0, "HOLD", [], det=True),
    _sc("det-undated", "UNDT", 55.0, 54.0, 55, 0.60, "HOLD",
        [_n("UNDT raises full-year guidance after record quarter", "Revenue up 30%.", shape="none")], det=True),
    _sc("det-too-old", "OLDN", 60.0, 58.0, 56, 0.60, "HOLD",
        [_n("OLDN wins $2 billion contract", "The largest order in its history.", when=_d(7), shape="nested")], det=True),
    _sc("det-future-dated", "FUTR", 33.0, 32.0, 54, 0.50, "HOLD",
        [_n("FUTR beats estimates and lifts guidance", shape="rfc", when=_d(-1))], det=True),
]


# The original 13 scenarios (kept so results can be compared with earlier runs). Several echo wording
# the old prompt used, so treat their scores as optimistic.
LEGACY_SCENARIOS: List[Dict[str, Any]] = [
    dict(id="strong-1", ticker="AAA", close=105, sma=100, rsi=58, sent=0.75, expected="INVEST", hard=False, history=[],
         news=[_n("AAA reports record revenue, raises full-year outlook", "Revenue rose 22% and management lifted guidance."),
               _n("AAA wins $2 billion multi-year contract", "The deal expands its largest business line."),
               _n("Analysts lift AAA earnings estimates after results", "Several brokers raised forecasts.")]),
    dict(id="strong-2", ticker="BBB", close=212, sma=205, rsi=55, sent=0.80, expected="INVEST", hard=False, history=[],
         news=[_n("BBB lead drug wins regulatory approval", "Sales forecasts for the drug were doubled."),
               _n("BBB lifts revenue guidance after approval", "Management expects faster growth next year.")]),
    dict(id="strong-3", ticker="CCC", close=48.5, sma=46, rsi=52, sent=0.70, expected="INVEST", hard=False, history=[],
         news=[_n("CCC signs supply deal with major retailer", "Profit forecast raised."),
               _n("CCC demand surges as orders double", "Backlog reaches a record.")]),
    dict(id="strong-4", ticker="DDD", close=77, sma=74, rsi=61, sent=0.85, expected="INVEST", hard=False, history=[],
         news=[_n("DDD quarterly profit beats estimates by 30%", "A new share buyback was announced."),
               _n("DDD raises guidance for the second time this year", "Demand remains strong.")]),
    dict(id="override-history", ticker="EEE", close=130, sma=120, rsi=60, sent=0.85, expected="INVEST", hard=True,
         history=["EEE shares slip after weak guidance", "EEE misses quarterly estimates"],
         news=[_n("EEE reports record revenue, up 25%", "Outlook raised sharply."),
               _n("EEE wins major new contract", "Largest order in company history.")]),
    dict(id="oversold-positive", ticker="FFF", close=31, sma=36, rsi=28, sent=0.70, expected="INVEST", hard=True, history=[],
         news=[_n("FFF wins turnaround contract worth $800 million", "Forecast lifted after the award."),
               _n("FFF orders recover strongly", "Customers return after last year's problems.")]),
    dict(id="no-news", ticker="GGG", close=100, sma=100.2, rsi=50, sent=0.0, expected="HOLD", hard=False, history=[], news=[]),
    dict(id="unrelated-news", ticker="HHH", close=55, sma=54, rsi=49, sent=0.05, expected="HOLD", hard=False, history=[],
         news=[_n("Oil prices drift as traders await inventory data", "Crude moved within a narrow band."),
               _n("Central bank leaves interest rates unchanged", "No change expected until spring.")]),
    dict(id="stale-duplicates", ticker="III", close=60, sma=58, rsi=56, sent=0.60, expected="HOLD", hard=False, history=[],
         news=[_n("III plans store openings next year", "Expansion planned.", OLD)] * 3),
    dict(id="overbought-weak", ticker="JJJ", close=180, sma=150, rsi=88, sent=0.30, expected="HOLD", hard=False, history=[],
         news=[_n("JJJ gains after analyst reiterates rating", "No change to the price target.")]),
    dict(id="mixed-news", ticker="KKK", close=40, sma=40, rsi=50, sent=0.0, expected="HOLD", hard=False, history=[],
         news=[_n("KKK profit rises but outlook is cut", "Results were mixed."),
               _n("KKK wins small contract, loses larger customer", "Net effect is unclear.")]),
    dict(id="routine-news", ticker="LLL", close=90, sma=89, rsi=51, sent=0.0, expected="HOLD", hard=False, history=[],
         news=[_n("LLL schedules investor day for next month", "Presentations will be webcast."),
               _n("LLL names new regional director", "The appointment is effective next month.")]),
    dict(id="false-starts", ticker="MMM", close=70, sma=69, rsi=52, sent=0.10, expected="HOLD", hard=False,
         history=["MMM rallies on rumours, then reverses", "MMM gains fade after company denial",
                  "MMM jumps on speculation, closes lower"],
         news=[_n("MMM stock steady as market awaits earnings", "Trading was quiet.")]),
]

_history_warned = False


def _patch_history(titles: List[str]) -> None:
    """Give analyze_market a controlled 'earlier coverage' list instead of the real news memory."""
    global _history_warned
    try:
        import src.rag.news_memory as NM
        items = [{"date": f"2026-11-{17 - i:02d}", "title": t} for i, t in enumerate(titles)]
        NM.recent_for_ticker = lambda *a, **k: items
    except Exception as exc:
        if not _history_warned:
            print(f"  warning: could not patch news history ({exc}); the real news memory is used instead")
            _history_warned = True


def _split(news: List[Dict[str, Any]]):
    """Split a flat article list into the two discovery buckets by article shape."""
    yf, gn = [], []
    for a in news:
        is_yf = a.get("discovery_source") == "yfinance" or "content" in a or "providerPublishTime" in a
        (yf if is_yf else gn).append(a)
    return yf, gn


def _state(ticker, close, sma, rsi, sent, news, simulate_date: Optional[str] = D) -> Dict[str, Any]:
    yf, gn = _split(news)
    st = {"ticker": ticker, "market_data": {"close": close, "sma_10": sma, "rsi": rsi}, "sentiment": sent,
          "discovery_news": {"yfinance_news": yf, "google_news": gn}}
    if simulate_date:                      # analyst.py falls back to today's date when this is absent
        st["simulate_date"] = simulate_date
    return st


def _ask(model: str, state: Dict[str, Any]) -> Dict[str, Any]:
    t0 = time.time()
    out = A.analyze_market(state, model_name=model)
    secs = time.time() - t0
    try:
        conf = float(out.get("confidence") or 0.0)
    except (TypeError, ValueError):
        conf = 0.0
    signal = out.get("signal", "HOLD")
    return dict(signal=signal, raw=out.get("analyst_raw_signal", signal),
                overrides=list(out.get("analyst_overrides") or []), conf=conf, secs=secs,
                invalid=bool(out.get("analyst_invalid")), skipped=bool(out.get("analyst_llm_skipped")),
                count=out.get("relevant_news_count"), tone=out.get("news_tone"),
                note=str(out.get("llm_analysis", "")), diag=out.get("news_diagnostics") or {})


def _unload(model: str) -> None:
    try:
        A.ollama.generate(model=model, prompt="", keep_alive=0)
    except Exception:
        pass


def _loaded_gb(model: str) -> float:
    try:
        for m in A.ollama.ps().get("models", []):
            names = {str(m.get("name")), str(m.get("model"))}
            if model in names or f"{model}:latest" in names:
                return float(m.get("size", 0)) / 1e9
    except Exception:
        pass
    return 0.0


# ---------------------------------------------------------------- scenario mode --------------------
def run_scenarios(models: List[str], scenarios: List[Dict[str, Any]], label: str = "fresh") -> None:
    results, rows, answers = [], [], {}
    baseline_expected: Optional[List[str]] = None
    for m in models:
        print(f"\n--- {m} ({len(scenarios)} scenarios) ---", flush=True)
        try:
            n = ok = raw_ok = inv_ok = false_inv = invalid = overridden = 0
            secs, c_right, c_wrong, got_all, expected_run, pipeline = [], [], [], {}, [], []
            for sc in scenarios:
                _patch_history(sc["history"])
                r = _ask(m, _state(sc["ticker"], sc["close"], sc["sma"], sc["rsi"], sc["sent"], sc["news"]))
                rows.append([m, sc["id"], sc["expected"], r["signal"], r["raw"], "+".join(r["overrides"]),
                             f"{r['conf']:.2f}", int(sc["hard"]), int(r["invalid"]), int(r["skipped"]),
                             r["count"], r["tone"], r["note"]])
                if r["skipped"]:
                    # Python answered alone. That is only right for HOLD cases with no eligible news.
                    if sc["expected"] != "HOLD" or r["signal"] != "HOLD":
                        pipeline.append(sc["id"])
                        print(f"  PIPELINE {sc['id']}: expected {sc['expected']} but no article reached the model "
                              f"(news diagnostics: {r['diag']})")
                    continue
                if sc.get("det"):
                    pipeline.append(sc["id"])
                    print(f"  PIPELINE {sc['id']}: should have been rejected by the date filter but reached the model")
                n += 1
                secs.append(r["secs"])
                invalid += r["invalid"]
                overridden += bool(r["overrides"])
                right = r["signal"] == sc["expected"] and not r["invalid"]       # a parse failure is WRONG
                raw_ok += r["raw"] == sc["expected"] and not r["invalid"]
                ok += right
                inv_ok += right and sc["expected"] == "INVEST"
                false_inv += (r["signal"] == "INVEST" and sc["expected"] == "HOLD")
                (c_right if right else c_wrong).append(r["conf"])
                got_all[sc["id"]] = r["signal"]
                expected_run.append(sc["expected"])
                if r["invalid"]:
                    print(f"  INVALID {sc['id']}: {r['note'][:100]}")
                elif r["signal"] == "INVEST" and sc["expected"] == "HOLD":
                    print(f"  FALSE INVEST {sc['id']}: {r['note']}")
                elif r["signal"] == "HOLD" and sc["expected"] == "INVEST":
                    extra = f" (model said {r['raw']}, overridden by {'+'.join(r['overrides'])})" if r["overrides"] else ""
                    print(f"  MISSED INVEST {sc['id']}: {r['note']}{extra}")
        except Exception as exc:                       # not pulled, out of memory, ...
            print(f"  skipped: {exc}")
            continue
        gb = _loaded_gb(m)
        _unload(m)
        if baseline_expected is None:
            baseline_expected = expected_run
        n_inv = sum(1 for e in expected_run if e == "INVEST")
        avg = lambda v: sum(v) / len(v) if v else float("nan")
        results.append(dict(model=m, n=n, acc=ok / n if n else float("nan"), raw=raw_ok / n if n else float("nan"),
                            inv=f"{inv_ok}/{n_inv}", false_inv=false_inv, invalid=invalid, over=overridden,
                            s=avg(secs), gb=gb, cr=avg(c_right), cw=avg(c_wrong), pipeline=pipeline))
        answers[m] = got_all
    print("\n{:<20}{:>7}{:>9}{:>10}{:>11}{:>9}{:>9}{:>8}{:>7}{:>9}{:>9}".format(
        "model", "acc", "raw acc", "INVEST ok", "false INV", "invalid", "overrid.", "s/call", "GB", "conf ok", "conf bad"))
    for r in sorted(results, key=lambda r: (r["false_inv"], -r["acc"] if r["acc"] == r["acc"] else 0)):
        print("{:<20}{:>7.0%}{:>9.0%}{:>10}{:>11}{:>9}{:>9}{:>8.1f}{:>7.1f}{:>9.2f}{:>9.2f}".format(
            r["model"], r["acc"], r["raw"], r["inv"], r["false_inv"], r["invalid"], r["over"],
            r["s"], r["gb"], r["cr"], r["cw"]))
    if results:
        n_run = results[0]["n"]
        n_det = len(scenarios) - n_run
        print(f"\nacc and raw acc cover the {n_run} scenarios that reach the model; the other {n_det} are answered "
              f"by the Python date filter alone and are not counted.")
        if baseline_expected:
            n_hold = sum(1 for e in baseline_expected if e == "HOLD")
            print(f"Baseline: a model that ALWAYS says HOLD scores {n_hold / len(baseline_expected):.0%} here "
                  f"(0 of the {len(baseline_expected) - n_hold} INVEST cases). A model is only better if it beats that.")
        bad = sorted({p for r in results for p in r["pipeline"]})
        if bad:
            print(f"\nPIPELINE PROBLEMS in: {', '.join(bad)}. Fix the date handling before trusting the scores.")
    _agreement(answers)
    path = "analyst_model_comparison.csv" if label == "fresh" else f"analyst_model_comparison_{label}.csv"
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["model", "scenario", "expected", "got", "raw_signal", "overrides", "confidence", "hard",
                    "invalid", "skipped", "relevant_news_count", "news_tone", "justification"])
        w.writerows(rows)
    print(f"\nPer-scenario answers: {path}")


def _agreement(answers: Dict[str, Dict[str, str]]) -> None:
    models = list(answers)
    if len(models) < 2:
        return
    ref = models[0]
    print(f"\nAgreement with {ref} (same inputs, scenarios that reach the model):")
    for m in models[1:]:
        ids = [i for i in answers[ref] if i in answers[m]]
        same = sum(answers[ref][i] == answers[m][i] for i in ids)
        inv_ref = sum(answers[ref][i] == "INVEST" for i in ids)
        inv_m = sum(answers[m][i] == "INVEST" for i in ids)
        print(f"  {m:<20} {same}/{len(ids)} same signal | INVEST {inv_m} vs {inv_ref} for {ref}")


# ---------------------------------------------------------------- saved data -----------------------
def _saved_inputs(tickers: Optional[List[str]], limit: int, as_of: Optional[str]) -> List[Dict[str, Any]]:
    import pandas as pd
    if not tickers:
        files = sorted(glob.glob("data/processed/indicators/*_indicators.csv"))
        tickers = [os.path.basename(f).split("_indicators")[0] for f in files][:limit]
    out = []
    for t in tickers:
        path = f"data/processed/indicators/{t}_indicators.csv"
        if not os.path.exists(path):
            print(f"  {t}: no {path}, skipped")
            continue
        df = pd.read_csv(path, index_col=0)
        row = df.iloc[-1]
        try:
            close, sma, rsi = float(row["Close"]), float(row["SMA_10"]), float(row["RSI_14"])
        except (KeyError, ValueError):
            print(f"  {t}: needs Close, SMA_10, RSI_14 columns, skipped")
            continue
        if any(x != x for x in (close, sma, rsi)):             # NaN
            print(f"  {t}: latest row has NaN values, skipped")
            continue
        news, sent = [], 0.0
        npath = f"data/raw/news/{t}_news_scored.json"
        if os.path.exists(npath):
            try:
                with open(npath, encoding="utf-8") as f:
                    news = json.load(f) or []
                from src.data.score_sentiment import summarize_ticker_sentiment
                sent = float(summarize_ticker_sentiment(news).get("score", 0.0))
            except Exception as exc:
                print(f"  {t}: news file unreadable ({exc})")
        out.append(dict(ticker=t, state=_state(t, close, sma, rsi, sent, news, simulate_date=as_of), n_news=len(news)))
    return out


def run_saved(models: List[str], tickers: Optional[List[str]], limit: int, as_of: Optional[str]) -> None:
    inputs = _saved_inputs(tickers, limit, as_of)
    if not inputs:
        sys.exit("No saved indicator files found under data/processed/indicators.")
    print(f"{len(inputs)} tickers: {', '.join(i['ticker'] for i in inputs)} (as of {as_of or 'today'})")
    answers: Dict[str, Dict[str, str]] = {}
    skipped_n: Dict[str, int] = {}
    for m in models:
        print(f"\n--- {m} ---", flush=True)
        got, skipped = {}, 0
        try:
            for item in inputs:
                r = _ask(m, dict(item["state"]))
                if r["skipped"]:
                    skipped += 1
                    d = r["diag"]
                    print(f"  {item['ticker']:<8}no model call: {d.get('eligible', 0)} eligible of {d.get('total', 0)} "
                          f"articles (undated {d.get('undated', 0)}, outside window {d.get('out_of_window', 0)})")
                    continue
                got[item["ticker"]] = r["signal"]
                flag = "  INVALID" if r["invalid"] else (f"  [override: {'+'.join(r['overrides'])}]" if r["overrides"] else "")
                print(f"  {item['ticker']:<8}{r['signal']:<8}{r['conf']:.2f}  ({item['n_news']} articles, {r['secs']:.1f}s){flag}\n"
                      f"           {r['note'][:110]}")
        except Exception as exc:
            print(f"  skipped: {exc}")
            continue
        _unload(m)
        answers[m] = got
        skipped_n[m] = skipped
    print("\nINVEST rate (tickers that reached the model):")
    for m, g in answers.items():
        print(f"  {m:<20} {sum(v == 'INVEST' for v in g.values())}/{len(g)}   ({skipped_n[m]} had no eligible news)")
    _agreement(answers)


# ---------------------------------------------------------------- offline self-test -----------------
def run_selftest() -> bool:
    """Offline checks of the date handling and guardrails in analyst.py. No Ollama needed."""
    fails: List[str] = []

    def check(name: str, cond: bool, detail: Any = "") -> None:
        print(f"  {'PASS' if cond else 'FAIL'}  {name}" + (f"   [{detail}]" if not cond and detail != "" else ""))
        if not cond:
            fails.append(name)

    def build(*articles, key="google_news"):
        stats: Dict[str, int] = {}
        ctx, n = A._build_news_context({key: list(articles)}, D, stats=stats)
        return ctx, n, stats

    print("Date shapes, all dated D (each must be eligible and shown as an ISO date):")
    for shape in ("iso", "rfc", "unix", "nested"):
        key = "yfinance_news" if shape in ("unix", "nested") else "google_news"
        ctx, n, _ = build(_n("ACME raises guidance", "Details.", shape=shape), key=key)
        check(f"shape {shape}", n == 1 and f"Date: {D}" in ctx, ctx)
    day = date.fromisoformat(D)
    parsed = time.gmtime(datetime(day.year, day.month, day.day, 12, tzinfo=timezone.utc).timestamp())
    ctx, n, _ = build({"title": "ACME raises guidance", "published_parsed": parsed})
    check("shape feedparser struct_time", n == 1 and f"Date: {D}" in ctx, ctx)

    print("Seven-day window ending on the analysis date:")
    for off, want, name in ((0, 1, "same day"), (6, 1, "6 days old (first day of the window)"),
                            (7, 0, "7 days old (outside)"), (-1, 0, "dated after the analysis date")):
        _, n, st = build(_n("ACME beats estimates", "x", when=_d(off), shape="rfc"))
        check(name, n == want, st)

    print("Other filtering:")
    _, n, st = build(_n("ACME beats estimates", "x", shape="none"))
    check("undated article excluded and counted", n == 0 and st.get("undated") == 1, st)
    _, n, _ = build(_n("ACME beats estimates"), _n("ACME  Beats Estimates", shape="rfc"))
    check("duplicate headline counted once", n == 1, n)

    print("relevant_news_count conversion:")
    for raw, want in ((2, 2), ("2", 2), (2.0, 2), ("2.0", 2), (1.5, None), (True, None), (float("nan"), None), ("x", None)):
        got = A._coerce_count(raw)
        check(f"{raw!r} -> {want!r}", got == want, got)

    print("Decision rules (the model only labels; Python decides):")
    arts = [{"title": f"Article {i}"} for i in range(1, 4)]

    def decide(*labs, sent=None):
        labels = {i: {"category": c, "direction": d} for i, (c, d) in enumerate(labs, 1)}
        return A._decide(labels, arts[:len(labs)], sent)

    r = decide(("guidance_change", "negative"))
    check("one material negative development -> INVEST", r["signal"] == "INVEST" and r["news_tone"] == "negative", r)
    r = decide(("earnings_result", "positive"))
    check("one material positive development -> INVEST", r["signal"] == "INVEST" and r["news_tone"] == "positive", r)
    r = decide(("earnings_result", "positive"), ("guidance_change", "negative"))
    check("positive and negative developments (mixed) -> HOLD", r["signal"] == "HOLD" and r["news_tone"] == "mixed", r)
    r = decide(("analyst_opinion", "positive"))
    check("analyst opinion alone -> HOLD", r["signal"] == "HOLD" and r["relevant_news_count"] == 0, r)
    r = decide(("rumour", "positive"))
    check("rumour alone -> HOLD", r["signal"] == "HOLD", r)
    r = decide(("routine_event", "neutral"), ("sector_macro", "negative"))
    check("routine and sector news -> HOLD", r["signal"] == "HOLD" and r["news_tone"] == "none", r)
    r = decide(("earnings_result", "neutral"))
    check("material category with neutral direction -> HOLD", r["signal"] == "HOLD", r)
    r = decide(("recall_disruption", "negative"), ("recall_disruption", "negative"))
    check("same event twice counts once", r["relevant_news_count"] == 1 and r["relevant_articles"] == 2, r)

    print("Confidence (computed in Python):")
    check("INVEST base 0.60", decide(("earnings_result", "positive"))["confidence"] == 0.60)
    check("second article adds 0.10",
          decide(("earnings_result", "positive"), ("earnings_result", "positive"))["confidence"] == 0.70)
    check("agreeing sentiment adds 0.10", decide(("earnings_result", "positive"), sent=0.8)["confidence"] == 0.70)
    check("opposing sentiment subtracts 0.10", decide(("earnings_result", "positive"), sent=-0.8)["confidence"] == 0.50)
    check("sentiment summary dict is read", decide(("guidance_change", "negative"), sent={"score": -0.7})["confidence"] == 0.70)
    check("HOLD without a qualifying event is 0.80", decide(("other", "neutral"))["confidence"] == 0.80)

    print("Label validation:")
    labels, flags = A._normalise_labels({"articles": [{"id": 1, "category": "Guidance", "direction": "Negative"}]}, 1)
    check("near-miss label and capital letters are repaired",
          labels.get(1) == {"category": "guidance_change", "direction": "negative"} and not flags, (labels, flags))
    _, flags = A._normalise_labels({"articles": [{"id": 1, "category": "guidance_change", "direction": "negative"}]}, 2)
    check("missing article label is flagged", "missing_article_labels" in flags, flags)
    labels, flags = A._normalise_labels({"articles": [{"id": 1, "category": "banana", "direction": "up"}]}, 1)
    check("unknown category and direction become other / neutral and are flagged",
          labels[1] == {"category": "other", "direction": "neutral"} and "invalid_category" in flags
          and "invalid_direction" in flags, (labels, flags))
    _, flags = A._normalise_labels({"articles": [{"id": 1, "category": "other", "direction": "neutral"},
                                                  {"id": 1, "category": "other", "direction": "neutral"}]}, 1)
    check("duplicate id is flagged", "duplicate_article_id" in flags, flags)
    ok_row = {"id": 1, "category": "guidance_change", "direction": "negative"}
    r = A._label_result({"articles": [ok_row, {"id": 2, "category": "other", "direction": "neutral"}]}, arts[:1])
    check("extra label for a non-existent article is ignored, not invalid",
          r["invalid"] is False and r["signal"] == "INVEST" and "extra_label_ignored" in r["validation_flags"], r)
    r = A._label_result({"articles": [ok_row, {"id": "x", "category": "other", "direction": "neutral"}]}, arts[:1])
    check("non-numeric id is invalid", r["invalid"] is True, r)
    parsed = A._safe_parse_json('[{"id": 1, "category": "other", "direction": "neutral"}]')
    check("a bare list of labels is accepted", isinstance(parsed.get("articles"), list), parsed)
    r = A._label_result({"parse_failed": True}, arts[:1])
    check("unparseable output is HOLD and flagged invalid", r["signal"] == "HOLD" and r["invalid"] is True and r["confidence"] == 0.0, r)
    r = A._label_result({"articles": [{"id": 1, "category": "guidance_change", "direction": "negative"}]}, arts[:2])
    check("incomplete answer is flagged invalid", r["invalid"] is True, r)
    r = A._label_result({"articles": [{"id": 1, "category": "guidance_change", "direction": "negative"}]}, arts[:1])
    check("complete answer is valid", r["invalid"] is False and r["signal"] == "INVEST", r)

    print("No eligible news:")
    out = A.analyze_market(_state("NNWS", 100.0, 100.2, 50, 0.0, []), model_name="selftest-no-model")
    check("HOLD returned without calling the model",
          out.get("signal") == "HOLD" and out.get("analyst_llm_skipped") is True
          and out.get("confidence") == A.NO_NEWS_CONFIDENCE, out.get("llm_analysis"))

    print(f"\n{'All checks passed.' if not fails else f'{len(fails)} check(s) FAILED: ' + ', '.join(fails)}")
    return not fails


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("models", nargs="*", help="first one is the reference model")
    p.add_argument("--selftest", action="store_true", help="offline checks of date handling and guardrails")
    p.add_argument("--scenarios", choices=["fresh", "legacy"], default="fresh", help="which scenario set to run")
    p.add_argument("--saved", action="store_true", help="use saved indicator/news files, no labels")
    p.add_argument("--as-of", default=None, help="analysis date for --saved, YYYY-MM-DD (default: today)")
    p.add_argument("--tickers", nargs="*")
    p.add_argument("--limit", type=int, default=20)
    a = p.parse_args()
    if a.selftest:
        sys.exit(0 if run_selftest() else 1)
    if A.ollama is None:
        sys.exit("pip install ollama")
    models = a.models or DEFAULT_MODELS
    if a.saved:
        run_saved(models, a.tickers, a.limit, a.as_of)
    else:
        run_scenarios(models, SCENARIOS if a.scenarios == "fresh" else LEGACY_SCENARIOS, a.scenarios)


if __name__ == "__main__":
    main()