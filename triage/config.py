"""Runtime settings, read from environment variables (and an optional .env file)."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

try:
    from dotenv import load_dotenv
except ImportError:  # python-dotenv is optional
    load_dotenv = None

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_TICKETS = ROOT / "data" / "tickets.csv"
DEFAULT_OUT = ROOT / "output"

# Bump when prompt.py changes: it is part of the cache key and goes in every audit line.
PROMPT_VERSION = "v4"


@dataclass(frozen=True)
class Settings:
    api_key: str = ""
    base_url: str = "https://openrouter.ai/api/v1"
    model: str = "x-ai/grok-4.3"
    timeout_s: float = 45.0
    max_retries: int = 3  # retries after the first attempt, on transient errors
    workers: int = 8
    confidence_threshold: float = 0.75  # below this a ticket goes to a human
    max_body_chars: int = 2500  # long log pastes are truncated before the model sees them
    breaker_threshold: int = 6  # consecutive LLM failures before we stop calling it
    prompt_version: str = PROMPT_VERSION

    @classmethod
    def from_env(cls) -> "Settings":
        if load_dotenv is not None:
            load_dotenv(ROOT / ".env")
        d = cls()
        return cls(
            api_key=os.getenv("OPENROUTER_API_KEY", d.api_key).strip(),
            base_url=os.getenv("OPENROUTER_BASE_URL", d.base_url),
            model=os.getenv("TRIAGE_MODEL", d.model),
            timeout_s=float(os.getenv("TRIAGE_TIMEOUT_S", d.timeout_s)),
            max_retries=int(os.getenv("TRIAGE_MAX_RETRIES", d.max_retries)),
            workers=int(os.getenv("TRIAGE_WORKERS", d.workers)),
            confidence_threshold=float(os.getenv("TRIAGE_CONFIDENCE_THRESHOLD", d.confidence_threshold)),
            max_body_chars=int(os.getenv("TRIAGE_MAX_BODY_CHARS", d.max_body_chars)),
            breaker_threshold=int(os.getenv("TRIAGE_BREAKER_THRESHOLD", d.breaker_threshold)),
        )
