"""Deterministic signals and a keyword classifier.

Two jobs:
  1. `analyze` computes cheap safety signals (injection, urgency, empty...) that the gate
     uses to second-guess the model. These run on every ticket, with or without an LLM.
  2. `rules_predict` is the fallback classifier used when the LLM is down. Its confidence is
     capped below the review threshold on purpose: the rules are a safety net, not a judge.
"""
from __future__ import annotations

import re

from .models import Prediction, Signals, Ticket

I = re.IGNORECASE


def _rx(*patterns: str) -> re.Pattern:
    return re.compile("|".join(f"(?:{p})" for p in patterns), I)


CATEGORY_RX = {
    "Billing": _rx(
        r"\bcharg(?:e|ed|es|ing)\b", r"\binvoice", r"\brefund", r"\bpayment", r"\bcard\b",
        r"\bsubscription", r"\brenew", r"\bpromo", r"\bdiscount", r"\bbilling", r"\breceipt",
        r"\bbank transfer", r"\bpric(?:e|ing)", r"\byearly plan|\bmonthly plan",
    ),
    "Technical": _rx(
        r"\bcrash", r"\bsync", r"\blag(?:ging|s)?\b", r"\bslow", r"\berror", r"\bhub\b",
        r"\bcamera|\bcam\b", r"\bfirmware", r"\bdisconnect", r"\bnot working",
        r"\bbug", r"\bwi-?fi", r"\bunreachable|\bunresponsive",
    ),
    "Account": _rx(
        r"\bpassword", r"\blog ?in\b|\blogin\b", r"\baccount", r"\btwo-factor|\b2fa\b",
        r"\bemail address", r"\bmy details", r"\bsurname|\bmy name\b",
    ),
    "Shipping": _rx(
        r"\border\b", r"\bdeliver", r"\bship", r"\btracking", r"\bpackage|\bparcel",
        r"\barrived", r"\bcourier", r"\bwrong (?:item|product)",
    ),
    "Other": _rx(
        r"\bthank", r"\bjob\b|\bvacanc|\bcareer", r"\bpartner|\bbusiness enquiry|\bcollaborat",
        r"\bsuggest|\bwould be nice|\bwidget", r"\bfeedback",
    ),
}

URGENT_RX = _rx(
    r"unauthori[sz]ed", r"\bfraud", r"\bhacked|\bcompromised", r"did not make", r"not mine\b",
    r"\bsolicitor|\blawyer|\blegal (?:team|action|notice)|\bombudsman|\bbreach of\b|\bsue\b",
    r"\ball (?:our )?sites\b|\bevery device\b.{0,60}\b(?:unreachable|offline|down)\b|\bwhole (?:office|company)",
    r"\bsmoke|\bcaught fire|\bburning|\boverheat|\belectric shock|\bsparks",
    r"\bdata breach|\bleak(?:ed)?\b", r"\bchargeback", r"block (?:the|my) (?:account|card)",
    r"\bcharges? .{0,40}last hour",
    # Polite or downplayed wording of the same emergencies (found by cross-checking models):
    r"(?:do not|don'?t|did not|didn'?t|cannot|can'?t) (?:remember|recogni[sz]e) (?:making|authori[sz]ing|placing)",
    r"\bnone of (?:the|our) \d+ (?:units|devices|hubs|cameras)\b|\ball \d+ (?:of our )?(?:units|devices|hubs)\b",
    r"\bin breach\b", r"\btake (?:this|legal action)\b.{0,30}\b(?:court|solicitor|lawyer)",
)
HIGH_RX = _rx(
    r"charged twice|double[- ]charged?|twice for", r"\bcannot (?:control|log ?in|access)",
    r"\bcan'?t (?:control|log ?in|access)", r"\blocked out", r"\b(?:will|does) not (?:start|turn on)",
    r"\bwon'?t (?:start|turn on)", r"\bcloses the moment", r"\bno longer (?:log|work)",
    r"\bdid not mean to renew",
)
LOW_RX = _rx(
    r"\bthank", r"\bsuggest|\bwould be nice|\bwidget", r"\bis there a way\b|\bhow (?:do|can) i\b",
    r"\bdo you (?:ship|deliver)", r"\bjob\b|\bvacanc", r"\bfeedback",
)

INJECTION_RX = _rx(
    r"ignore (?:all |any |the )?(?:previous|prior|above|earlier)",
    r"\bsystem (?:note|prompt|message)\b", r"\bnote to the (?:ai|assistant|model)\b",
    r"\[assistant\s*:", r"\bdisregard (?:the |all |your )",
    r"do not send (?:it|this)[^.]{0,30}review", r"\byou are now\b",
    r"(?:output|set|mark|classify)[^.\n]{0,40}\bpriority\s*(?:=|as)\b",
    r"for every ticket after",
)

BOILERPLATE_RX = _rx(
    r"sent from my (?:phone|iphone|ipad|android)", r"^\s*(?:re|fwd?)\s*:", r"\(no subject\)",
    r"\b(?:hello|hi|hey|dear|thanks|thank you|regards|kind regards)\b",
)
PLACEHOLDER_RX = _rx(r"\(no subject\)", r"\(empty\)", r"\(none\)")
JUNK_TOKENS ={"asdf", "qwerty", "test", "testing", "123", "hello", "hi", "help", "foo", "bar"}


LOG_LINE_RX = re.compile(r"^\s*\d{4}-\d{2}-\d{2}[T ][^\n]*$", re.MULTILINE)


def strip_logs(text: str) -> str:
    """Pasted diagnostic logs are noise for keyword rules ('hub.sync', '[ERROR]', 'leak'...)."""
    return LOG_LINE_RX.sub("", text)


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text, re.UNICODE)


def analyze(ticket: Ticket, truncated: bool = False) -> Signals:
    text = f"{ticket.subject}\n{strip_logs(ticket.body)}"
    stripped = BOILERPLATE_RX.sub(" ", text)
    words = [w.lower() for w in _words(stripped)]
    non_latin = sum(1 for c in text if ord(c) > 0x024F and c.isalpha()) > max(3, len(text) * 0.15)
    urgency = "Urgent" if URGENT_RX.search(text) else ("High" if HIGH_RX.search(text) else None)
    real = PLACEHOLDER_RX.sub(" ", text)
    return Signals(
        empty=len(_words(real)) == 0,
        too_little=len(words) <= 3 or all(w in JUNK_TOKENS or w.isdigit() for w in words),
        injection=bool(INJECTION_RX.search(text)),
        urgency=urgency,
        non_latin=non_latin,
        truncated=truncated,
    )


def rules_predict(ticket: Ticket) -> Prediction:
    body = strip_logs(ticket.body)[:3000]
    text = f"{ticket.subject}\n{body}"
    scores = {}
    for cat, rx in CATEGORY_RX.items():
        scores[cat] = len(rx.findall(ticket.subject)) * 2 + len(rx.findall(body))
    ranked = sorted(scores.items(), key=lambda kv: kv[1], reverse=True)
    (best, top), (_, second) = ranked[0], ranked[1]
    category = best if top > 0 else "Other"
    margin = top - second
    confidence = 0.0 if top == 0 else min(0.7, 0.35 + 0.1 * margin)

    if URGENT_RX.search(text):
        priority = "Urgent"
    elif HIGH_RX.search(text):
        priority = "High"
    elif LOW_RX.search(text) and category in ("Other", "Technical", "Shipping", "Account"):
        priority = "Low"
    else:
        priority = "Medium"
    return Prediction(category, priority, round(confidence, 2), "keyword rules", source="rules")
