"""Re-run logged Analyst cases through the CURRENT analyst.py. Save as src/agents/analyst_replay.py.

    python -m src.agents.analyst_replay logs\\sentiment_analysis_2026-11-23_to_2026-11-29_6ea798.jsonl
    python -m src.agents.analyst_replay LOG.jsonl --tickers JCI,DDOG
    python -m src.agents.analyst_replay LOG.jsonl Melioda96/Qwen-Open-Finance-R-8B --tickers JCI,DDOG

With no --tickers it replays every logged case whose answer was invalid (for example missing_article_labels).
It rebuilds the inputs from the log: article titles, publishers, dates and the scoring stage's direction, plus
close, SMA 10, RSI and the price trend. The log does not keep article summaries, and the closes are rebuilt to
give the same trend, so this is close to the original run but not identical.

A case PASSES when the model labels every eligible article, the answer is valid, and the justification is not the
old example sentence copied from the prompt. Whether the signal is INVEST or HOLD is not judged here.
"""
import json
import sys
from typing import Any, Dict, List, Optional

from src.agents import analyst as A
from src.risk.risk_manager import RiskManager, compute_gradient, normalize_gradient

OLD_EXAMPLE = "creating a material opportunity despite"          # the sentence copied from the old prompt


def _closes_for(close: float, m_norm: float, atr: float, lookback: int = 10) -> List[float]:
    """30 closes ending at `close` whose normalised slope equals m_norm (what the RiskManager measured)."""
    base = [close + (i - 29) * 1.0 for i in range(30)]
    unit = normalize_gradient(compute_gradient(base, lookback), lookback, atr)
    scale = (m_norm / unit) if unit else 0.0
    return [close + (i - 29) * scale for i in range(30)]


def _state(record: Dict[str, Any]) -> Dict[str, Any]:
    d = record["daily_cycle_result"]
    market = d.get("analyst_market") or {}
    news: Dict[str, List[Dict[str, Any]]] = {"yfinance_news": [], "google_news": []}
    for a in record.get("articles", []):
        key = "google_news" if a.get("discovery_source") == "google" else "yfinance_news"
        news[key].append({"title": a.get("title"), "publisher": a.get("publisher"), "publishedAt": a.get("published"),
                          "sentiment": a.get("sentiment"), "confidence": a.get("confidence")})
    atr = 1.0
    return {
        "ticker": record["ticker"], "simulate_date": record["timestamp"][:10], "risk_manager": RiskManager(),
        "relevant_news": news, "sentiment": market.get("sentiment", record.get("sentiment_score")),
        "market_data": {"close": market.get("close"), "sma_10": market.get("sma_10"), "rsi": market.get("rsi"),
                        "atr": atr, "closes": _closes_for(market.get("close") or 100.0, market.get("m_norm") or 0.0, atr)},
    }


def main(argv: List[str]) -> None:
    args = [a for a in argv if not a.startswith("--")]
    tickers: Optional[List[str]] = None
    if "--tickers" in argv:
        i = argv.index("--tickers")
        tickers = argv[i + 1].upper().split(",")
        args = [a for a in args if a != argv[i + 1]]
    if not args:
        sys.exit("usage: python -m src.agents.analyst_replay LOG.jsonl [MODEL] [--tickers JCI,DDOG]")
    records = [json.loads(line) for line in open(args[0], encoding="utf-8", errors="replace") if line.strip()]
    model_override = args[1] if len(args) > 1 else None

    chosen: List[Dict[str, Any]] = []
    for r in records:
        d = r.get("daily_cycle_result", {})
        if "analyst_labels" not in d or d.get("analyst_llm_skipped"):
            continue
        if tickers is not None:
            if r["ticker"] in tickers:
                chosen = [c for c in chosen if c["ticker"] != r["ticker"]] + [r]      # the latest per ticker
        elif d.get("analyst_invalid"):
            chosen.append(r)
    if not chosen:
        sys.exit("no matching cases in that log")

    passed = 0
    for r in chosen:
        old = r["daily_cycle_result"]
        model = model_override or old.get("analyst_model") or A.DEFAULT_ANALYST_MODEL
        out = A.analyze_market(_state(r), model_name=model)
        eligible, labelled = out.get("eligible_news_count"), len(out.get("analyst_labels") or [])
        flags = out.get("analyst_validation_flags") or []
        copied = OLD_EXAMPLE in (out.get("llm_analysis") or "")
        ok = (not out.get("analyst_llm_skipped")) and labelled == eligible and not out.get("analyst_invalid") and not copied
        passed += int(ok)
        print(f"\n{'PASS' if ok else 'FAIL'}  {r['ticker']}  model={model}")
        print(f"   before: raw={old.get('analyst_raw_signal')} final={old.get('signal')} flags={old.get('analyst_validation_flags')}")
        print(f"   now:    raw={out.get('analyst_raw_signal')} final={out.get('signal')} conf={out.get('confidence')} flags={flags}")
        print(f"   labels returned {labelled} of {eligible} eligible articles; copied the old example: {copied}")
        for l in out.get("analyst_labels") or []:
            print(f"     - {l['category']}/{l['direction']} (scored {l.get('scored_direction') or '-'}) | {l['title'][:75]}")
        print(f"   why: {out.get('llm_analysis')}")
    print(f"\n{passed} of {len(chosen)} cases pass")


if __name__ == "__main__":
    main(sys.argv[1:])
