"""CLI: python main.py [--no-llm] [--limit N] [--model M] [--tickets PATH] [--out DIR]"""
from __future__ import annotations

import argparse
import sys
from dataclasses import replace
from pathlib import Path

from triage.config import DEFAULT_OUT, DEFAULT_TICKETS, Settings
from triage.llm_client import LLMClient, LLMError
from triage.pipeline import run
from triage.report import render_markdown


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser(description="Support ticket triage")
    p.add_argument("--tickets", type=Path, default=DEFAULT_TICKETS)
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--no-llm", action="store_true", help="keyword rules only (everything goes to review)")
    p.add_argument("--limit", type=int, help="only process the first N tickets")
    p.add_argument("--model", help="OpenRouter model id, overrides TRIAGE_MODEL")
    p.add_argument("--workers", type=int)
    p.add_argument("--threshold", type=float, help="confidence threshold, overrides env")
    args = p.parse_args()

    s = Settings.from_env()
    overrides = {k: v for k, v in {"model": args.model, "workers": args.workers, "confidence_threshold": args.threshold}.items() if v is not None}
    s = replace(s, **overrides)

    llm = None
    if args.no_llm:
        print("Running in rules-only mode (--no-llm).")
    elif not s.api_key:
        print("WARNING: OPENROUTER_API_KEY is not set (see .env.example). Falling back to rules-only mode.")
    else:
        llm = LLMClient(s)
        print(f"Using {s.model} via {s.base_url}")
        try:
            llm.preflight()
        except LLMError as e:
            if e.fatal:
                print(f"\nERROR: cannot use model '{s.model}': {e}\n"
                      "Check OPENROUTER_API_KEY and TRIAGE_MODEL in .env (or pass --model), "
                      "or run with --no-llm for rules only.", file=sys.stderr)
                return 2
            print(f"WARNING: preflight call failed ({e}); continuing, the circuit breaker will handle it.")

    def progress(done: int, total: int) -> None:
        if done % 25 == 0 or done == total:
            print(f"  {done}/{total} tickets", flush=True)

    report = run(s, args.tickets, args.out, llm=llm, limit=args.limit, progress=progress)
    print()
    print(render_markdown(report))
    print(f"Files written to {args.out}: results.csv, review_queue.csv, report.md, report.json, audit.jsonl, decisions.json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
