# Triage run report

Model: `x-ai/grok-4.3` | prompt v4 | threshold 0.75 | LLM enabled: True

## How the tickets were handled
- Total tickets: **300**
- Handled automatically: **285** (95.0%)
- Sent to human review: **15** (5.0%)

### Why tickets went to review (a ticket can have several reasons)
- Model confidence below threshold: 9
- Too little real content to classify: 3
- Urgent/high-risk wording but model rated priority lower: 3
- Ticket text tries to instruct the AI: 2
- Ticket has no content: 1

### Auto-handled tickets by category
- Billing: 67
- Technical: 61
- Account: 66
- Shipping: 44
- Other: 47

### Auto-handled tickets by priority
- Low: 95
- Medium: 107
- High: 50
- Urgent: 33

### Review queue by suggested priority (urgent ones are listed first)
- Low: 6
- Medium: 5
- High: 3
- Urgent: 0

## Reliability
- Answered by the model: 299 (of which 297 from cache)
- Model failed or skipped: 0; keyword fallback only: 0
- Circuit breaker opened: False
- Possible prompt injections flagged: 2
- Long tickets truncated: 5; non-Latin-script tickets: 3

## Performance
- NOTE: this saved report was produced by a final re-run in which 297 of 299 answers came from the cache, so the timings and token counts below are NOT the real cost. The full uncached run took 172 s with 8 workers (1.7 tickets/s), p50 latency 4.2 s, p95 7.0 s, 305k prompt and 124k completion tokens.
- Wall time: 6.8s (44.44 tickets/s, 1 workers)
- Model latency p50 / p95: 3317 ms / 3542 ms
- Tokens: 2023 prompt, 717 completion
