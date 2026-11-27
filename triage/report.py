"""Run report: how the tickets were handled."""
from __future__ import annotations

import statistics
from collections import Counter
from datetime import datetime, timezone

from .config import Settings
from .gate import REASON_TEXT
from .models import CATEGORIES, PRIORITIES, Decision, Ticket


def build_report(
    tickets: list[Ticket],
    decisions: list[Decision],
    settings: Settings,
    wall_s: float,
    load_issues: list[str],
    llm_enabled: bool,
    breaker_opened: bool,
) -> dict:
    n = len(decisions)
    auto = [d for d in decisions if not d.needs_review]
    review = [d for d in decisions if d.needs_review]
    reasons = Counter(r for d in review for r in d.reasons)
    lat = sorted(d.latency_ms for d in decisions if not d.cached and d.source == "llm")
    llm_used = [d for d in decisions if d.llm is not None]
    llm_failed = [d for d in decisions if d.error and not d.signals.get("empty")]

    return {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "config": {
            "model": settings.model,
            "prompt_version": settings.prompt_version,
            "confidence_threshold": settings.confidence_threshold,
            "llm_enabled": llm_enabled,
            "workers": settings.workers,
        },
        "totals": {
            "tickets": n,
            "auto_handled": len(auto),
            "sent_to_review": len(review),
            "auto_pct": _pct(len(auto), n),
            "review_pct": _pct(len(review), n),
        },
        "review_reasons": {
            r: {"label": REASON_TEXT.get(r, r), "count": c} for r, c in reasons.most_common()
        },
        "auto_by_category": {c: sum(1 for d in auto if d.category == c) for c in CATEGORIES},
        "auto_by_priority": {p: sum(1 for d in auto if d.priority == p) for p in PRIORITIES},
        "review_by_suggested_priority": {
            p: sum(1 for d in review if d.suggested_priority == p) for p in PRIORITIES
        },
        "reliability": {
            "llm_answered": len(llm_used),
            "llm_cache_hits": sum(1 for d in decisions if d.cached),
            "llm_failed_or_skipped": len(llm_failed),
            "fallback_only": sum(1 for d in decisions if d.llm is None and not d.signals.get("empty")),
            "circuit_breaker_opened": breaker_opened,
            "injection_flagged": sum(1 for d in decisions if "possible_prompt_injection" in d.reasons),
            "truncated_long_tickets": sum(1 for d in decisions if d.signals.get("truncated")),
            "non_latin_tickets": sum(1 for d in decisions if d.signals.get("non_latin")),
            "errors_sample": sorted({d.error for d in llm_failed})[:5],
        },
        "performance": {
            "wall_seconds": round(wall_s, 1),
            "tickets_per_second": round(n / wall_s, 2) if wall_s else 0,
            "llm_latency_ms_p50": int(statistics.median(lat)) if lat else 0,
            "llm_latency_ms_p95": lat[int(len(lat) * 0.95) - 1] if len(lat) >= 20 else (lat[-1] if lat else 0),
            "prompt_tokens": sum(d.prompt_tokens for d in decisions),
            "completion_tokens": sum(d.completion_tokens for d in decisions),
        },
        "confidence": {
            "mean_llm_confidence": round(statistics.mean(d.llm["confidence"] for d in llm_used), 3) if llm_used else None,
        },
        "load_issues": load_issues,
    }


def _pct(a: int, b: int) -> float:
    return round(100 * a / b, 1) if b else 0.0


def render_markdown(r: dict) -> str:
    t, rel, perf, cfg = r["totals"], r["reliability"], r["performance"], r["config"]
    lines = [
        "# Triage run report",
        "",
        f"Model: `{cfg['model']}` | prompt {cfg['prompt_version']} | threshold {cfg['confidence_threshold']} | LLM enabled: {cfg['llm_enabled']}",
        "",
        "## How the tickets were handled",
        f"- Total tickets: **{t['tickets']}**",
        f"- Handled automatically: **{t['auto_handled']}** ({t['auto_pct']}%)",
        f"- Sent to human review: **{t['sent_to_review']}** ({t['review_pct']}%)",
        "",
        "### Why tickets went to review (a ticket can have several reasons)",
    ]
    lines += [f"- {v['label']}: {v['count']}" for v in r["review_reasons"].values()] or ["- none"]
    lines += ["", "### Auto-handled tickets by category"]
    lines += [f"- {k}: {v}" for k, v in r["auto_by_category"].items()]
    lines += ["", "### Auto-handled tickets by priority"]
    lines += [f"- {k}: {v}" for k, v in r["auto_by_priority"].items()]
    lines += ["", "### Review queue by suggested priority (urgent ones are listed first)"]
    lines += [f"- {k}: {v}" for k, v in r["review_by_suggested_priority"].items()]
    lines += [
        "",
        "## Reliability",
        f"- Answered by the model: {rel['llm_answered']} (of which {rel['llm_cache_hits']} from cache)",
        f"- Model failed or skipped: {rel['llm_failed_or_skipped']}; keyword fallback only: {rel['fallback_only']}",
        f"- Circuit breaker opened: {rel['circuit_breaker_opened']}",
        f"- Possible prompt injections flagged: {rel['injection_flagged']}",
        f"- Long tickets truncated: {rel['truncated_long_tickets']}; non-Latin-script tickets: {rel['non_latin_tickets']}",
    ]
    if rel["errors_sample"]:
        lines += ["- Errors seen:"] + [f"  - {e}" for e in rel["errors_sample"]]
    lines += [
        "",
        "## Performance",
        *([f"- NOTE: {rel['llm_cache_hits']} of {rel['llm_answered']} model answers came from the cache, so the timings and token counts below cover only this invocation."] if rel["llm_cache_hits"] else []),
        f"- Wall time: {perf['wall_seconds']}s ({perf['tickets_per_second']} tickets/s, {cfg['workers']} workers)",
        f"- Model latency p50 / p95: {perf['llm_latency_ms_p50']} ms / {perf['llm_latency_ms_p95']} ms",
        f"- Tokens: {perf['prompt_tokens']} prompt, {perf['completion_tokens']} completion",
    ]
    if r["load_issues"]:
        lines += ["", "## Input issues"] + [f"- {i}" for i in r["load_issues"]]
    return "\n".join(lines) + "\n"
