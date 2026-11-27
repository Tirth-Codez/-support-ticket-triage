"""The decision gate: auto-accept a label, or send the ticket to a person.

The cost of errors is asymmetric: calling a calm ticket "Urgent" wastes a minute, calling an
urgent ticket "Low" can cost a customer money. So the gate is deliberately one-sided: it
distrusts the model whenever the model is LESS alarmed than the deterministic signals.
"""
from __future__ import annotations

from dataclasses import asdict
from typing import Optional

from .config import Settings
from .models import PRIORITY_RANK, Decision, Prediction, Signals

REASON_TEXT = {
    "empty_ticket": "Ticket has no content",
    "too_little_content": "Too little real content to classify",
    "llm_unavailable": "Model unavailable, only the keyword fallback ran",
    "low_confidence": "Model confidence below threshold",
    "possible_prompt_injection": "Ticket text tries to instruct the AI",
    "urgent_signal_underrated": "Urgent/high-risk wording but model rated priority lower",
    "category_disagreement": "Model and keyword rules disagree on category",
}


def decide(
    ticket_id: str,
    llm: Optional[Prediction],
    rules: Prediction,
    signals: Signals,
    settings: Settings,
    error: str = "",
    cached: bool = False,
    latency_ms: int = 0,
    prompt_tokens: int = 0,
    completion_tokens: int = 0,
) -> Decision:
    reasons: list[str] = []
    best = llm or rules  # what we show a reviewer as the suggestion

    if signals.empty:
        reasons.append("empty_ticket")
    elif signals.too_little:
        reasons.append("too_little_content")

    if llm is None and not signals.empty:
        reasons.append("llm_unavailable")

    if signals.injection or (llm is not None and llm.injection_attempt):
        reasons.append("possible_prompt_injection")

    if llm is not None:
        confidence = llm.confidence - (0.10 if llm.multiple_issues else 0.0)
        if confidence < settings.confidence_threshold:
            reasons.append("low_confidence")

        # One-sided safety rule: the model must never be calmer than the hard signals.
        if signals.urgency == "Urgent" and PRIORITY_RANK[llm.priority] < PRIORITY_RANK["Urgent"]:
            reasons.append("urgent_signal_underrated")
        elif signals.urgency == "High" and PRIORITY_RANK[llm.priority] < PRIORITY_RANK["High"]:
            reasons.append("urgent_signal_underrated")

        if rules.confidence >= 0.6 and rules.category != llm.category:
            reasons.append("category_disagreement")

    needs_review = bool(reasons)
    return Decision(
        id=ticket_id,
        needs_review=needs_review,
        category="" if needs_review else llm.category,
        priority="" if needs_review else llm.priority,
        suggested_category="" if signals.empty else best.category,
        suggested_priority="" if signals.empty else best.priority,
        confidence=best.confidence,
        source="none" if signals.empty else best.source,
        reasons=reasons,
        model_reason=best.reason if not signals.empty else "",
        error=error,
        cached=cached,
        latency_ms=latency_ms,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        llm=asdict(llm) if llm else None,
        rules=asdict(rules),
        signals=asdict(signals),
    )
