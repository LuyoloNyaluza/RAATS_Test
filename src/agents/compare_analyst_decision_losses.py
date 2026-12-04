"""Loss-case benchmark for the Analyst (src/agents/analyst.py). Save as src/agents/compare_analyst_decision_losses.py.

    python -m src.agents.compare_analyst_decision_losses Melioda96/Qwen-Open-Finance-R-8B 2>$null    # PowerShell
    python -m src.agents.compare_analyst_decision_losses llama3 qwen3:8b       # several models
    python -m src.agents.compare_analyst_decision_losses --list                # show the cases, no model calls
    python -m src.agents.compare_analyst_decision_losses --data path\\to\\loss_sentiment_cases.jsonl
    python -m src.agents.compare_analyst_decision_losses --min-loss 0.5        # only trades that lost at least 0.50 USD

INPUT  loss_sentiment_cases.jsonl (default: the current folder; made by extract_loss_sentiment.py).
       One line per trade that LOST money: the position (ticker, side, profit) and the sentiment-analysis record that
       opened it (articles with their scored direction, sentiment score, the old Analyst's INVEST and the gradient
       m_norm that set the side). Where a ticker was logged twice that day, the record logged before the open was kept.

THE QUESTION  Every case is a trade the OLD Analyst answered INVEST and that then lost money. For each one the NEW
       Analyst (the revised prompt and the model you pass) is run on the same evidence and answers INVEST or HOLD:

         PASS      still INVEST: the revised Analyst would open the same losing trade
         CHANGED   now HOLD: the revised Analyst would have stayed out and avoided the loss

       The report lists the tickers of each group with the USD loss they carry, then the totals.

WHAT THE ANALYST SEES (the state the live agent builds)
  - the logged articles (title and scored direction), dated with the day of the log record so they fall inside the
    7-day look-back; the logs hold no article summary or publisher, so those stay empty
  - the logged overall sentiment score
  - market data: the logs hold no price history, so a close series is rebuilt that ends at the logged executed price,
    with a slope calibrated (using the real RiskManager functions) to reproduce the LOGGED m_norm. The Analyst sees the
    same trend direction and strength the live agent saw. RSI and ATR are not logged and are assumed (RSI 62 / 38 by
    trend, ATR = 1.5% of price).

READ WITH CARE  A loss is not always the Analyst's fault (a 0.01 USD loss is noise, and a good call can lose), so the
  USD columns and --min-loss matter. An Analyst that answers HOLD to everything scores 100% here: if the file was made
  with --with-winners, the profitable trades are included as a control (expected INVEST, shown as 'keep') and the
  table adds winners kept, profit lost and net (loss avoided minus profit lost).

There is NO speed limit; the only automatic stop is when a model's first 3 answers are all unusable (not valid JSON).
--no-guards switches that off, --max-avg-seconds 150 adds a speed limit. Run this when the live agent is NOT trading:
a loaded model takes several GB of RAM and a lot of CPU or GPU time. Progress and results go to stdout, so
2>$null only hides library log noise.
"""
import csv
import json
import re
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from src.agents import analyst as A
from src.agents import compare_analyst_hard as H
from src.risk.risk_manager import RiskManager

DEFAULT_MODEL = A.DEFAULT_ANALYST_MODEL
DEFAULT_DATA = "loss_sentiment_cases.jsonl"
ATR_PCT = 0.015                      # assumed ATR as a share of price (not logged)
RSI_BY_TREND = {"UP": 62.0, "DOWN": 38.0, "FLAT": 50.0}
_M_NORM_RE = re.compile(r"m_norm=([-+]?\d*\.?\d+)")


# --------------------------------------------------------------------------- market rebuild
def _closes(end_price: float, step: float, n: int = 30) -> List[float]:
    return [end_price + step * (i - (n - 1)) for i in range(n)]


def _m_norm_for(end_price: float, step: float, rm: Any) -> Optional[float]:
    md = {"closes": _closes(end_price, step), "atr": end_price * ATR_PCT}
    return A._price_trend(md, rm).get("m_norm")


def rebuild_closes(end_price: float, target_m_norm: Optional[float], direction: str, rm: Any) -> Tuple[List[float], str]:
    """Close series ending at end_price whose measured gradient equals the logged m_norm (bisection on the slope)."""
    sign = 1 if direction == "LONG" else -1
    fallback = _closes(end_price, sign * 0.008 * end_price)                 # the 0.8%/bar slope of compare_analyst_decision
    if target_m_norm is None:
        return fallback, "fallback"
    lo, hi = -0.05 * end_price, 0.05 * end_price
    try:
        f_lo, f_hi = _m_norm_for(end_price, lo, rm), _m_norm_for(end_price, hi, rm)
        if f_lo is None or f_hi is None or not (f_lo <= target_m_norm <= f_hi):
            return fallback, "fallback"
        for _ in range(60):
            mid = (lo + hi) / 2
            value = _m_norm_for(end_price, mid, rm)
            if value is None:
                return fallback, "fallback"
            lo, hi = (mid, hi) if value < target_m_norm else (lo, mid)
        return _closes(end_price, (lo + hi) / 2), "calibrated"
    except Exception:
        return fallback, "fallback"


def market_from_record(rec: Dict[str, Any], rm: Any) -> Tuple[Dict[str, Any], str]:
    d = rec["daily_cycle_result"]
    price = float(d["executed_price"])
    m = _M_NORM_RE.search(d.get("risk_reason") or "")
    closes, how = rebuild_closes(price, float(m.group(1)) if m else None, (d.get("direction") or "LONG").upper(), rm)
    trend = A._price_trend({"closes": closes, "atr": price * ATR_PCT}, rm).get("trend") or "FLAT"
    return ({"close": closes[-1], "sma_10": sum(closes[-10:]) / 10, "rsi": RSI_BY_TREND[trend],
             "atr": price * ATR_PCT, "closes": closes}, how)


def news_from_record(rec: Dict[str, Any]) -> Dict[str, List[Dict[str, Any]]]:
    """Rebuild the relevant_news dict from the logged articles (title and scored direction are all that is logged)."""
    day = rec["timestamp"][:10]
    news: Dict[str, List[Dict[str, Any]]] = {"yfinance_news": [], "google_news": []}
    for art in rec.get("articles") or []:
        key = "yfinance_news" if art.get("discovery_source") == "yfinance" else "google_news"
        news[key].append({"title": art.get("title", ""), "summary": "", "publisher": "", "published": day,
                          "sentiment": art.get("sentiment")})
    return news


# --------------------------------------------------------------------------- cases
def load_cases(path: str, min_loss: float = 0.0) -> List[Dict[str, Any]]:
    rm = RiskManager()
    cases = []
    with open(path, encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            row = json.loads(line)
            pos, rec = row["position"], row["log_record"]
            if row["kind"] == "loss" and -pos["profit"] < min_loss:
                continue
            market, how = market_from_record(rec, rm)
            cases.append({"name": row["case_id"], "kind": row["kind"],
                          "expected": "HOLD" if row["kind"] == "loss" else "INVEST",
                          "pos": pos, "rec": rec, "market": market, "market_how": how, "rm": rm,
                          "trend": A._price_trend(market, rm).get("trend")})
    return cases


def _state(case: Dict[str, Any]) -> Dict[str, Any]:
    rec = case["rec"]
    return {"ticker": rec["ticker"], "simulate_date": rec["timestamp"][:10],
            "relevant_news": news_from_record(rec), "sentiment": rec.get("sentiment_score"),
            "market_data": case["market"], "risk_manager": case["rm"]}


# --------------------------------------------------------------------------- run
def run_model(model: str, selected: List[Dict[str, Any]], max_avg: Optional[float] = None,
              stop_on_unusable: bool = True) -> Dict[str, Any]:
    rows, secs = [], []
    s = {k: 0 for k in ("loss_n", "changed", "passed", "invalid_loss", "win_n", "kept", "blocked", "invalid", "invests", "cites")}
    usd = {"loss_avoided": 0.0, "loss_kept": 0.0, "profit_kept": 0.0, "profit_lost": 0.0}
    groups = {"PASS": [], "CHANGED": [], "INVALID": []}                    # loss cases only: (ticker, profit)
    aborted = ""
    for number, case in enumerate(selected, start=1):
        t0 = time.time()
        out = A.analyze_market(_state(case), model_name=model)
        secs.append(time.time() - t0)
        print(f"  {number}/{len(selected)}  {case['pos']['ticker']:<7}{secs[-1]:.0f}s", flush=True)
        invalid_so_far = s["invalid"] + int(bool(out.get("analyst_invalid")))
        if stop_on_unusable and number == 3 and invalid_so_far == 3:
            aborted = "the first 3 answers were all unusable (not valid JSON)"
        elif max_avg is not None and number >= 3 and sum(secs) / len(secs) > max_avg:
            aborted = f"too slow: {sum(secs) / len(secs):.0f} s per call (limit {max_avg:.0f})"
        if aborted:
            print(f"  STOPPED: {aborted}", flush=True)
            break
        got, bad = out.get("signal"), bool(out.get("analyst_invalid"))
        pos, profit = case["pos"], case["pos"]["profit"]
        s["invalid"] += int(bad)
        if case["kind"] == "loss":
            s["loss_n"] += 1
            verdict = "INVALID" if bad else "PASS" if got == "INVEST" else "CHANGED"
            groups[verdict].append((pos["ticker"], profit))
            if verdict == "CHANGED":
                s["changed"] += 1
                usd["loss_avoided"] += -profit
            elif verdict == "PASS":
                s["passed"] += 1
                usd["loss_kept"] += -profit
        else:
            verdict = "INVALID" if bad else "keep" if got == "INVEST" else "BLOCKED"
            s["win_n"] += 1
            if got == "INVEST" and not bad:
                s["kept"] += 1
                usd["profit_kept"] += profit
            else:
                s["blocked"] += 1
                usd["profit_lost"] += profit
        if got == "INVEST":
            s["invests"] += 1
            s["cites"] += int(bool(A._referenced_articles(out.get("llm_analysis") or ""))
                              and "bad_article_reference" not in (out.get("analyst_validation_flags") or []))
        print(f"      {verdict:8} {case['name']} ({profit:+.2f} USD): {out.get('llm_analysis')}", flush=True)
        d = case["rec"]["daily_cycle_result"]
        labels = " || ".join(f"{l.get('category')}/{l.get('direction')}" for l in (out.get("analyst_labels") or []))
        rows.append([model, case["name"], case["kind"], pos["ticker"], pos["type"], pos["opened"][:16],
                     profit, pos["closed_by"], case["trend"], case["market_how"], case["expected"], got, verdict,
                     out.get("confidence"), int(bad), ";".join(out.get("analyst_validation_flags") or []),
                     d.get("llm_signal") or d.get("signal"), d.get("analyst_model"), out.get("analyst_rule_signal"),
                     case["rec"].get("sentiment_score"), out.get("llm_analysis"), labels,
                     " | ".join(f"{a.get('title', '')} ({a.get('sentiment')})" for a in case["rec"].get("articles") or [])])
    H._unload(model)
    return {"model": model, "aborted": aborted, "s": s, "usd": usd, "groups": groups, "sec": sum(secs) / max(len(secs), 1),
            "cite": s["cites"] / s["invests"] if s["invests"] else float("nan"), "rows": rows}


def main(argv: List[str]) -> None:
    def take(flag: str, default: Optional[str] = None) -> Optional[str]:
        nonlocal argv
        if flag in argv:
            i = argv.index(flag)
            value = argv[i + 1]
            argv = argv[:i] + argv[i + 2:]
            return value
        return default

    max_avg = take("--max-avg-seconds")
    max_avg = float(max_avg) if max_avg is not None else None
    data = take("--data", DEFAULT_DATA)
    min_loss = float(take("--min-loss", "0"))
    stop_on_unusable = "--no-guards" not in argv
    listing = "--list" in argv
    argv = [a for a in argv if a not in ("--no-guards", "--list")]

    try:
        selected = load_cases(data, min_loss)
    except FileNotFoundError:
        sys.exit(f"{data} not found: run extract_loss_sentiment.py first, or pass --data <path>")
    with_winners = any(c["kind"] == "win" for c in selected)
    if listing:
        print(f"{'kind':5}{'ticker':8}{'side':5}{'profit':>8}  {'opened':16} {'log record':20}{'old':>7} {'trend':6}{'arts':>5}  market")
        for c in selected:
            p, r = c["pos"], c["rec"]
            print(f"{c['kind']:5}{p['ticker']:8}{p['type']:5}{p['profit']:>8.2f}  {p['opened'][:16]}  "
                  f"{r['timestamp'][:19]}{r['daily_cycle_result'].get('llm_signal') or '-':>7} {c['trend']:6}"
                  f"{len(r.get('articles') or []):>5}  {c['market_how']}")
        n_loss = sum(c["kind"] == "loss" for c in selected)
        print(f"\n{n_loss} loss cases" + (f" + {len(selected) - n_loss} winners" if with_winners else ""))
        return
    if not selected:
        sys.exit("no cases to run")
    if A.ollama is None:
        sys.exit("pip install ollama")
    models = [a for a in argv if not a.startswith("--")] or [DEFAULT_MODEL]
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

    for r in results:
        print(f"\n=== {r['model']} ===")
        for label, text in (("PASS", "still INVEST (the loss would be repeated)"),
                            ("CHANGED", "now HOLD (the loss would be avoided)"),
                            ("INVALID", "unusable answer (counted as HOLD by the Analyst)")):
            items = r["groups"][label]
            if items:
                print(f"{label:8}{len(items):>3}  {text}")
                print("          " + ", ".join(f"{t} {p:+.2f}" for t, p in items))
    head = f"\n{'model':<30}{'changed':>10}{'pass':>6}{'loss avoided':>14}{'loss kept':>11}"
    if with_winners:
        head += f"{'wins kept':>11}{'profit lost':>12}{'net':>8}"
    print(head + f"{'invalid':>9}{'cites':>7}{'s/call':>8}")
    for r in results:
        s, u = r["s"], r["usd"]
        line = (f"{r['model']:<30}{str(s['changed']) + '/' + str(s['loss_n']):>10}{s['passed']:>6}"
                f"{u['loss_avoided']:>14.2f}{u['loss_kept']:>11.2f}")
        if with_winners:
            line += (f"{str(s['kept']) + '/' + str(s['win_n']):>11}{u['profit_lost']:>12.2f}"
                     f"{u['loss_avoided'] - u['profit_lost']:>8.2f}")
        print(line + f"{s['invalid']:>9}{r['cite']:>7.0%}{r['sec']:>8.1f}")
    for r in results:
        if r.get("aborted"):
            print(f"NOTE: {r['model']} was stopped early ({r['aborted']}); its numbers cover only part of the cases.")
    print("\nEvery loss case was INVEST from the old Analyst. 'changed' = the new Analyst answers HOLD, 'pass' = still INVEST.")
    print("Amounts are USD at 0.01 lots (demo account).")
    with open("analyst_loss_results.csv", "w", newline="", encoding="utf-8-sig") as f:
        w = csv.writer(f)
        w.writerow(["model", "case", "kind", "ticker", "side", "opened", "profit_usd", "closed_by", "trend_rebuilt",
                    "market_rebuild", "expected", "got", "verdict", "confidence", "invalid", "validation_flags",
                    "old_signal", "old_model", "rule_signal", "sentiment_score", "justification",
                    "labels (category/direction)", "articles"])
        w.writerows(all_rows)
    print("\nPer-case answers: analyst_loss_results.csv")


if __name__ == "__main__":
    main(sys.argv[1:])
