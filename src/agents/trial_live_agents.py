"""
src/agents/trial_live_agents.py

A TEST RUN of the real live agent, with its own files, that stops after the first batch.

    python -m src.agents.trial_live_agents --model llama3
    python -m src.agents.trial_live_agents --model Melioda96/Qwen-Open-Finance-R-8B --tag qwen
    python -m src.agents.trial_live_agents --model llama3 --print-config     # show paths, run nothing

It does NOT copy live_agents.py. It sets the environment, imports the real module, and calls the
real run_live(): the same startup, ledger, manager, main agent, three subagents, Discord approval
and hand-over. The only thing replaced is the final serve loop, which here stops after the first
batch (--batches N for more) instead of running until you stop it.

(File name: the agents folder holds test_*.py files; "trial" keeps pytest from collecting this.)

What is isolated (everything the live flow persists), per --tag:
    RAATS_MEMORY_DIR                 data/summaries_test_<tag>/         batch history, discovery cursor
    RAATS_TICKER_MEMORY_FILE         data/memory/ticker_events_test_<tag>.jsonl
    RAATS_STATE_FILE                 data/state_test_<tag>/live_discovery.json   FinalInvestPool snapshot
    RAATS_SHARED_FINAL_INVEST_FILE   data/state_test_<tag>/shared_final_invest.json
    RAATS_STOP_FILE                  data/STOP_test_<tag>               create it to stop this run only
    logs                             logs_test_<tag>/                   cycle, sentiment, error logs
    RAATS_MT5_MAGIC                  77999, so the test never adopts or manages production positions

Forced for safety, whatever your shell says:
    RAATS_LIVE_TRADING=0             no order is ever sent; the run aborts if that is not the case
    RAATS_DEEP_AGENTS=0              no coordinator LLM beside the analyst (use --deep to keep it)

NOT isolated (shared on purpose or not visible from here): the Discord channel (approval messages
go where they always go), and read-mostly caches (indicator CSVs, broker symbol cache, scored-news
JSON). The analyst model is read when analyst.py is imported, so this launcher sets it first.
"""
import argparse
import glob
import json
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

TEST_MAGIC = "77999"


def tag_from_model(model: str) -> str:
    """'Melioda96/Qwen-Open-Finance-R-8B' -> 'qwen_open_finance_r_8b'; 'llama3:8b' -> 'llama3'."""
    name = model.split("/")[-1].split(":")[0].lower()
    return re.sub(r"[^a-z0-9]+", "_", name).strip("_") or "model"


def build_env(model: str, tag: str, deep: bool = False, root: str = "data",
              magic: str = TEST_MAGIC) -> Dict[str, str]:
    r = root.rstrip("/\\")
    return {
        "RAATS_ANALYST_MODEL": model,
        "RAATS_LIVE_TRADING": "0",
        "RAATS_DEEP_AGENTS": "1" if deep else "0",
        "RAATS_MEMORY_DIR": f"{r}/summaries_test_{tag}",
        "RAATS_TICKER_MEMORY_FILE": f"{r}/memory/ticker_events_test_{tag}.jsonl",
        "RAATS_STATE_FILE": f"{r}/state_test_{tag}/live_discovery.json",
        "RAATS_SHARED_FINAL_INVEST_FILE": f"{r}/state_test_{tag}/shared_final_invest.json",
        "RAATS_STOP_FILE": f"{r}/STOP_test_{tag}",
        "RAATS_MT5_MAGIC": str(magic),
    }


def log_dir_for(tag: str) -> str:
    return f"logs_test_{tag}"


# ---------------------------------------------------------------- log redirection
def redirect_logs(log_dir: str) -> None:
    """Send every src.utils.logger JSONL write to log_dir.

    All log_* functions end in logger._write_jsonl_entry(entry, prefix, log_dir) and look it up as
    a module global at call time, so replacing it redirects them all without touching logger.py.
    Aborts rather than silently writing test results into the production logs."""
    from src.utils import logger as L
    original = getattr(L, "_write_jsonl_entry", None)
    if original is None:
        raise SystemExit("src.utils.logger has no _write_jsonl_entry: cannot redirect the logs; "
                         "refusing to run so test results do not land in production logs.")

    def _redirected(entry, prefix, *_ignored, **_kw):
        return original(entry, prefix, log_dir)

    L._write_jsonl_entry = _redirected


# ---------------------------------------------------------------- halting after N batches
def _wait_first_open(runner: Any, seconds: float) -> None:
    """Give the main agent time to work on the first approved batch (dry-run open), bounded."""
    pending = getattr(runner.sink, "first_batch_pending", None)
    if not callable(pending):
        return
    end = time.time() + seconds
    while time.time() < end and pending():
        time.sleep(1.0)


def make_serve(batches: int, open_wait_sec: float, done: threading.Event):
    """Replacement for live_agents._serve: same start/stop sequence, but the runner stops itself
    after `batches` batches, and the main agent stops with it."""

    def serve(main: Any, runner: Any) -> None:
        original = runner.run_batch
        counter = {"n": 0}

        def limited(batch_no: int):
            outcome = original(batch_no)
            counter["n"] += 1
            if counter["n"] >= batches:
                if outcome == "handed":
                    _wait_first_open(runner, open_wait_sec)
                print(f"[trial] batch {batch_no} finished ({outcome}); halting after "
                      f"{batches} batch(es)")
                runner.stop()          # BatchRunner.run exits its loop: batch 2 never starts
                done.set()
            return outcome

        runner.run_batch = limited     # instance attribute shadows the method for self.run_batch()
        runner.start()

        def stopper() -> None:
            while not done.wait(1.0):
                if not runner.is_alive():          # the runner ended on its own (error, blocked)
                    break
            main.stop()

        threading.Thread(target=stopper, daemon=True, name="trial-stopper").start()
        try:
            main.run()
        except KeyboardInterrupt:
            print("\n[trial] interrupted.")
        finally:
            runner.stop()
            main.stop()
            runner.join(timeout=10)
            main.shutdown()

    return serve


# ---------------------------------------------------------------- result summary
def summarize(log_dir: str) -> List[Dict[str, Any]]:
    """One row per analysed ticker from the test run's sentiment_analysis log."""
    rows: List[Dict[str, Any]] = []
    for path in sorted(glob.glob(os.path.join(log_dir, "sentiment_analysis_*.jsonl"))):
        with open(path, encoding="utf-8") as f:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    continue
                if rec.get("type") != "sentiment_analysis":
                    continue
                d = rec.get("daily_cycle_result") or {}
                rows.append({
                    "ticker": rec.get("ticker"),
                    "signal": d.get("llm_signal") or d.get("signal"),
                    "confidence": d.get("confidence"),
                    "tone": d.get("news_tone"),
                    "developments": d.get("relevant_news_count"),
                    "articles": d.get("eligible_news_count"),
                    "invalid": d.get("analyst_invalid"),
                    "model": d.get("analyst_model"),
                    "labels": [(l.get("category"), l.get("direction"))
                               for l in (d.get("analyst_labels") or [])],
                })
    return rows


def print_summary(rows: List[Dict[str, Any]], log_dir: str) -> None:
    if not rows:
        print(f"\n[trial] no analysed tickers found in {log_dir}/")
        return
    print(f"\n[trial] {len(rows)} ticker(s) analysed - from {log_dir}/")
    print(f"{'ticker':8}{'signal':8}{'conf':>6}  {'tone':9}{'dev':>4}{'art':>4}  {'invalid':8}labels")
    for r in rows:
        conf = "" if r["confidence"] is None else f"{float(r['confidence']):.2f}"
        labels = ", ".join(f"{c}/{d}" for c, d in r["labels"][:5])
        print(f"{str(r['ticker']):8}{str(r['signal']):8}{conf:>6}  {str(r['tone']):9}"
              f"{str(r['developments'] if r['developments'] is not None else ''):>4}"
              f"{str(r['articles'] if r['articles'] is not None else ''):>4}  "
              f"{str(r['invalid']):8}{labels}")
    n = len(rows)
    inv = sum(1 for r in rows if r["signal"] == "INVEST")
    print(f"\nINVEST rate: {inv}/{n} ({inv / n:.0%}).  invalid answers: "
          f"{sum(1 for r in rows if r['invalid'])}")


# ---------------------------------------------------------------- main
def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Isolated test run of the real live agent.")
    ap.add_argument("--model", required=True, help="Ollama model for the analyst")
    ap.add_argument("--tag", help="suffix for the test files (default: derived from the model)")
    ap.add_argument("--batches", type=int, default=1, help="stop after this many batches (default 1)")
    ap.add_argument("--open-wait-sec", type=float, default=180.0,
                    help="after batch 1 is handed over, wait up to this long for the main agent to "
                         "work on it before halting (default 180)")
    ap.add_argument("--deep", action="store_true", help="keep the Deep Agents coordinator on")
    ap.add_argument("--root", default="data", help="folder for the test files (default: data)")
    ap.add_argument("--magic", default=TEST_MAGIC, help="MT5 magic number for the test run")
    ap.add_argument("--print-config", action="store_true", help="print the settings and exit")
    args = ap.parse_args(argv)

    tag = args.tag or tag_from_model(args.model)
    env = build_env(args.model, tag, args.deep, args.root, args.magic)
    log_dir = log_dir_for(tag)

    print("[trial] settings (forced for this process):")
    for k, v in env.items():
        print(f"    {k}={v}")
    print(f"    logs -> {log_dir}/")
    if args.print_config:
        return 0

    os.environ.update(env)                         # BEFORE any src import: modules read these on import
    for path in (env["RAATS_MEMORY_DIR"], os.path.dirname(env["RAATS_STATE_FILE"]),
                 os.path.dirname(env["RAATS_TICKER_MEMORY_FILE"]), log_dir):
        Path(path).mkdir(parents=True, exist_ok=True)

    from src.agents import live_agents as LA
    from src.agents import analyst
    from src.data import mt5_orders

    if mt5_orders.live_enabled():
        print("[trial] REFUSING TO RUN: mt5_orders.live_enabled() is True, orders would be sent.")
        return 2
    if analyst.DEFAULT_ANALYST_MODEL != args.model:
        print(f"[trial] REFUSING TO RUN: analyst model is {analyst.DEFAULT_ANALYST_MODEL!r}, "
              f"expected {args.model!r} (was src.agents.analyst imported before this launcher?).")
        return 2

    redirect_logs(log_dir)
    done = threading.Event()
    LA._serve = make_serve(max(1, args.batches), args.open_wait_sec, done)
    print(f"[trial] analyst model: {analyst.DEFAULT_ANALYST_MODEL}   live orders: OFF   "
          f"stop early: create {env['RAATS_STOP_FILE']}")
    print("[trial] note: the Discord approval for each batch goes to your normal channel.")

    try:
        LA.run_live()
    finally:
        print_summary(summarize(log_dir), log_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
