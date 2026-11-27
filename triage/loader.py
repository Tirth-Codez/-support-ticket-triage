"""Read tickets.csv defensively: multi-line bodies, bad rows, duplicate ids, huge pastes."""
from __future__ import annotations

import csv
import sys
from pathlib import Path

from .models import Ticket

REQUIRED = ("id", "subject", "body")


def load_tickets(path: Path) -> tuple[list[Ticket], list[str]]:
    """Return (tickets, issues). Bad rows are skipped and reported, never fatal."""
    issues: list[str] = []
    tickets: list[Ticket] = []
    seen: set[str] = set()
    csv.field_size_limit(min(sys.maxsize, 2**31 - 1))
    with open(path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        missing = [c for c in REQUIRED if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path} is missing required columns: {missing}")
        for n, row in enumerate(reader, start=2):
            tid = (row.get("id") or "").strip()
            if not tid:
                issues.append(f"line {n}: row has no id, skipped")
                continue
            if tid in seen:
                issues.append(f"{tid}: duplicate id, kept first occurrence")
                continue
            seen.add(tid)
            tickets.append(
                Ticket(
                    id=tid,
                    received_at=(row.get("received_at") or "").strip(),
                    customer=(row.get("customer") or "").strip(),
                    subject=clean(row.get("subject")),
                    body=clean(row.get("body")),
                )
            )
    return tickets, issues


def clean(text: str | None) -> str:
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").replace("\x00", "")
    return text.strip()


def truncate_for_llm(body: str, max_chars: int) -> tuple[str, bool]:
    """Keep the start (the actual complaint) and the end (sign-offs, 'also...') of long pastes."""
    if len(body) <= max_chars:
        return body, False
    head = int(max_chars * 0.75)
    tail = max_chars - head
    omitted = len(body) - head - tail
    return f"{body[:head]}\n[... {omitted} characters of log output omitted ...]\n{body[-tail:]}", True
