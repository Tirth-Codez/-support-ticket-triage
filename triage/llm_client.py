"""OpenRouter (OpenAI-compatible) client with validation, retries and backoff."""
from __future__ import annotations

import json
import random
import re
import time
from dataclasses import dataclass

from .config import Settings
from .loader import truncate_for_llm
from .models import CATEGORIES, PRIORITIES, Prediction, Ticket
from .prompt import SYSTEM_PROMPT, build_user_message


class LLMError(Exception):
    """The model could not give a usable answer (after retries).

    `fatal` means retrying can never help (bad API key, unknown model): callers should stop
    using the model at once instead of waiting for the circuit breaker to count failures.
    """

    def __init__(self, message: str, fatal: bool = False):
        super().__init__(message)
        self.fatal = fatal


@dataclass
class Usage:
    prompt_tokens: int = 0
    completion_tokens: int = 0


def parse_prediction(text: str) -> Prediction:
    """Turn model text into a validated Prediction. Raises ValueError on anything off-spec."""
    text = (text or "").strip()
    text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.MULTILINE).strip()
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        raise ValueError("no JSON object in response")
    data = json.loads(match.group(0))

    cat = _canon(data.get("category"), CATEGORIES)
    pri = _canon(data.get("priority"), PRIORITIES)
    try:
        conf = float(data.get("confidence"))
    except (TypeError, ValueError):
        raise ValueError(f"bad confidence: {data.get('confidence')!r}")
    if conf > 1.0 and conf <= 100.0:  # some models answer 0-100
        conf /= 100.0
    if not 0.0 <= conf <= 1.0:
        raise ValueError(f"confidence out of range: {conf}")
    return Prediction(
        category=cat,
        priority=pri,
        confidence=round(conf, 3),
        reason=str(data.get("reason", ""))[:200],
        source="llm",
        injection_attempt=bool(data.get("injection_attempt", False)),
        multiple_issues=bool(data.get("multiple_issues", False)),
    )


def _canon(value, allowed: tuple) -> str:
    for a in allowed:
        if str(value).strip().lower() == a.lower():
            return a
    raise ValueError(f"{value!r} is not one of {allowed}")


class LLMClient:
    def __init__(self, settings: Settings):
        from openai import OpenAI  # imported lazily so rules-only runs need no SDK

        self.s = settings
        self._client = OpenAI(
            api_key=settings.api_key,
            base_url=settings.base_url,
            timeout=settings.timeout_s,
            max_retries=0,  # we do our own retries so they are counted and bounded
            default_headers={"X-Title": "ticket-triage"},
        )

    def classify(self, ticket: Ticket) -> tuple[Prediction, Usage, bool]:
        """Returns (prediction, usage, truncated). Raises LLMError after bounded retries."""
        body, truncated = truncate_for_llm(ticket.body, self.s.max_body_chars)
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": build_user_message(ticket, body)},
        ]
        last_err = "unknown error"
        fatal = False
        for attempt in range(self.s.max_retries + 1):
            try:
                resp = self._client.chat.completions.create(
                    model=self.s.model,
                    messages=messages,
                    temperature=0,
                    max_tokens=1500,  # headroom for reasoning models
                    response_format={"type": "json_object"},
                )
                text = resp.choices[0].message.content or ""
                try:
                    pred = parse_prediction(text)
                except ValueError as bad:
                    # Tell the model what was wrong instead of repeating the identical request.
                    messages = messages[:2] + [
                        {"role": "assistant", "content": text[:500]},
                        {"role": "user", "content": f"That reply was invalid ({bad}). Reply again with ONLY the JSON object, "
                                                    "using exactly one allowed value for category and for priority."},
                    ]
                    raise
                u = getattr(resp, "usage", None)
                usage = Usage(getattr(u, "prompt_tokens", 0) or 0, getattr(u, "completion_tokens", 0) or 0)
                return pred, usage, truncated
            except ValueError as e:  # includes JSONDecodeError: bad output, retry once or twice
                last_err = f"invalid model output: {e}"
                if attempt >= 1:  # never burn more than one repair attempt on bad output
                    break
            except Exception as e:  # network / rate limit / 5xx / auth
                last_err = f"{type(e).__name__}: {str(e)[:160]}"
                if not _transient(e):
                    fatal = True  # e.g. bad API key or unknown model: retrying cannot help
                    break
            time.sleep(min(20.0, (2 ** attempt) + random.random()))
        raise LLMError(last_err, fatal=fatal)

    def preflight(self) -> None:
        """One tiny real call so a bad key or model name fails loudly before 300 tickets."""
        probe = Ticket("PREFLIGHT", "", "", "Invoice copy", "Please send me a copy of my invoice for my records.")
        self.classify(probe)


def _transient(exc: Exception) -> bool:
    name = type(exc).__name__
    if name in {"RateLimitError", "APITimeoutError", "APIConnectionError", "InternalServerError"}:
        return True
    status = getattr(exc, "status_code", None)
    # 402: OpenRouter says "retry after in-flight requests settle", so a bounded retry is right.
    # If the balance is truly empty, the retries are capped and the circuit breaker takes over.
    return isinstance(status, int) and (status in (402, 429) or status >= 500)
