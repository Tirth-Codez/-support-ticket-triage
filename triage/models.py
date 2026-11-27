"""Plain data types shared across the pipeline."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

CATEGORIES = ("Billing", "Technical", "Account", "Shipping", "Other")
PRIORITIES = ("Low", "Medium", "High", "Urgent")
PRIORITY_RANK = {p: i for i, p in enumerate(PRIORITIES)}


@dataclass
class Ticket:
    id: str
    received_at: str
    customer: str
    subject: str
    body: str


@dataclass
class Prediction:
    category: str
    priority: str
    confidence: float  # 0..1
    reason: str = ""
    source: str = "llm"  # "llm" | "rules"
    injection_attempt: bool = False
    multiple_issues: bool = False


@dataclass
class Signals:
    """Cheap, deterministic facts about a ticket, computed without any model."""

    empty: bool = False
    too_little: bool = False
    injection: bool = False
    urgency: Optional[str] = None  # "Urgent" | "High" | None
    non_latin: bool = False
    truncated: bool = False


@dataclass
class Decision:
    id: str
    needs_review: bool
    category: str  # final label; "" when sent to review
    priority: str
    suggested_category: str  # best guess, kept for the reviewer even when needs_review
    suggested_priority: str
    confidence: float
    source: str  # "llm" | "rules" | "none"
    reasons: list = field(default_factory=list)  # codes explaining why it went to review
    model_reason: str = ""
    error: str = ""
    cached: bool = False
    latency_ms: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    llm: Optional[dict] = None
    rules: Optional[dict] = None
    signals: Optional[dict] = None
