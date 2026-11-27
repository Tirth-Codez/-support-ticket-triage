"""Orchestration: load -> signals -> (cache | LLM) -> gate -> outputs."""
from __future__ import annotations

import csv
import hashlib
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Optional

from .config import Settings
from .fallback import analyze, rules_predict
from .gate import REASON_TEXT, decide
from .llm_client import LLMError
from .loader import load_tickets, truncate_for_llm
from .models import Decision, Prediction, Ticket
from .report import build_report, render_markdown


class CircuitBreaker:
    """After N consecutive LLM failures stop calling it for the rest of the run.

    Tickets keep flowing: they get the keyword fallback and are routed to review, instead of
    every worker waiting out timeouts against a dead provider.
    """

    def __init__(self, threshold: int):
        self.threshold = threshold
        self._fails = 0
        self._lock = threading.Lock()

    @property
    def open(self) -> bool:
        return self._fails >= self.threshold

    def trip(self) -> None:
        """Open immediately (used for errors that retrying can never fix)."""
        with self._lock:
            self._fails = self.threshold

    def success(self) -> None:
        with self._lock:
            self._fails = 0

    def failure(self) -> None:
        with self._lock:
            self._fails += 1


class PredictionCache:
    """Tiny JSON file cache so re-runs, retries and duplicate tickets cost nothing."""

    def __init__(self, path: Optional[Path]):
        self.path = path
        self._data: dict = {}
        self._lock = threading.Lock()
        if path and path.exists():
            try:
                self._data = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                self._data = {}

    def get(self, key: str) -> Optional[Prediction]:
        with self._lock:
            hit = self._data.get(key)
        return Prediction(**hit) if hit else None

    def put(self, key: str, pred: Prediction) -> None:
        with self._lock:
            self._data[key] = asdict(pred)

    def save(self) -> None:
        if self.path:
            with self._lock:
                self.path.write_text(json.dumps(self._data), encoding="utf-8")


def cache_key(settings: Settings, ticket: Ticket) -> str:
    raw = "\x1f".join([settings.prompt_version, settings.model, ticket.subject, ticket.body])
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def process_ticket(ticket: Ticket, settings: Settings, llm, breaker: CircuitBreaker, cache: PredictionCache) -> Decision:
    t0 = time.perf_counter()
    _, truncated = truncate_for_llm(ticket.body, settings.max_body_chars)
    signals = analyze(ticket, truncated)
    rules = rules_predict(ticket)

    pred: Optional[Prediction] = None
    error, cached, ptok, ctok = "", False, 0, 0

    if signals.empty:
        pass  # nothing to classify: do not pay for a model call
    elif llm is None:
        error = "LLM disabled or no API key"
    elif breaker.open:
        error = "circuit breaker open: LLM skipped"
    else:
        key = cache_key(settings, ticket)
        pred = cache.get(key)
        if pred is not None:
            cached = True
        else:
            try:
                pred, usage, _ = llm.classify(ticket)
                ptok, ctok = usage.prompt_tokens, usage.completion_tokens
                breaker.success()
                cache.put(key, pred)
            except LLMError as e:
                error = str(e)
                breaker.trip() if e.fatal else breaker.failure()

    latency = int((time.perf_counter() - t0) * 1000)
    return decide(ticket.id, pred, rules, signals, settings, error, cached, latency, ptok, ctok)


def run(
    settings: Settings,
    tickets_path: Path,
    out_dir: Path,
    llm=None,
    limit: Optional[int] = None,
    progress: Optional[Callable[[int, int], None]] = None,
) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    tickets, load_issues = load_tickets(tickets_path)
    if limit:
        tickets = tickets[:limit]

    breaker = CircuitBreaker(settings.breaker_threshold)
    cache = PredictionCache(out_dir / "cache.json" if llm is not None else None)
    done = [0]
    lock = threading.Lock()

    def work(t: Ticket) -> Decision:
        try:
            d = process_ticket(t, settings, llm, breaker, cache)
        except Exception as e:  # a bug on one ticket must never lose the other 299
            sig = analyze(t)
            d = decide(t.id, None, rules_predict(t), sig, settings, f"internal error: {type(e).__name__}: {e}")
            if "llm_unavailable" not in d.reasons:
                d.reasons.append("llm_unavailable")
                d.needs_review, d.category, d.priority = True, "", ""
        with lock:
            done[0] += 1
            if progress:
                progress(done[0], len(tickets))
        return d

    with ThreadPoolExecutor(max_workers=max(1, settings.workers)) as pool:
        decisions = list(pool.map(work, tickets))
    cache.save()

    wall = time.perf_counter() - started
    report = build_report(tickets, decisions, settings, wall, load_issues, llm is not None, breaker.open)
    write_outputs(out_dir, tickets, decisions, report)
    return report


def write_outputs(out_dir: Path, tickets: list[Ticket], decisions: list[Decision], report: dict) -> None:
    by_id = {t.id: t for t in tickets}

    with open(out_dir / "results.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "category", "priority", "needs_review"])
        for d in decisions:
            w.writerow([d.id, d.category, d.priority, "yes" if d.needs_review else "no"])

    with open(out_dir / "review_queue.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f)
        w.writerow(["id", "subject", "suggested_category", "suggested_priority", "confidence", "source", "why_flagged", "model_reason"])
        for d in sorted((d for d in decisions if d.needs_review), key=_review_sort):
            w.writerow([
                d.id, by_id[d.id].subject, d.suggested_category, d.suggested_priority,
                d.confidence, d.source, "; ".join(REASON_TEXT.get(r, r) for r in d.reasons), d.model_reason,
            ])

    with open(out_dir / "audit.jsonl", "w", encoding="utf-8") as f:
        for d in decisions:
            f.write(json.dumps({**asdict(d), "prompt_version": report["config"]["prompt_version"], "model": report["config"]["model"]}, ensure_ascii=False) + "\n")

    # Everything the review UI needs, in one file.
    rows = [{"ticket": asdict(by_id[d.id]), "decision": asdict(d)} for d in decisions]
    (out_dir / "decisions.json").write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")

    (out_dir / "report.json").write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")


_URGENCY_ORDER = {"Urgent": 0, "High": 1, "Medium": 2, "Low": 3, "": 4}


def _review_sort(d: Decision):
    """Reviewers should see the scariest tickets first."""
    return (_URGENCY_ORDER.get(d.suggested_priority, 4), d.id)
