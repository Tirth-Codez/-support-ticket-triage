# Support Ticket Triage

An LLM does the first pass over support tickets: it assigns a **category** and a **priority**.
Anything the system is not sure about goes to a **human review list** instead of being guessed.
The model is allowed to be wrong, slow, or down. The design makes sure that costs a human a few
minutes, not a customer an urgent problem.

## Architecture

```mermaid
flowchart TD
    A[("tickets.csv")] --> B["Loader<br/>CSV parse, dedupe, validate rows"]
    B --> C["Signals (rules, no model)<br/>empty or junk, prompt injection,<br/>urgent wording, language, long logs"]
    C --> D{"Empty ticket?"}
    D -- yes --> G
    D -- no --> E{"In cache?"}
    E -- yes --> G
    E -- no --> F["LLM via OpenRouter<br/>JSON out, validated,<br/>retry and repair"]
    F -- answered --> G
    F -- "error, timeout, or<br/>circuit breaker open" --> K["Keyword fallback<br/>(never trusted alone)"]
    K --> G
    G{"Decision gate<br/>do ALL safety checks pass?"}
    G -- yes --> H["results.csv<br/>needs_review = no<br/>category and priority set"]
    G -- no --> I["review_queue.csv<br/>needs_review = yes<br/>labels left empty, suggestion kept"]
    H --> J["audit.jsonl + report.md<br/>one trace line per ticket"]
    I --> J
    I --> P(["Human reviewer"])
```

The gate is where safety lives. A ticket is only auto-handled if every one of these passes:

```mermaid
flowchart LR
    T["Model answer<br/>+ signals"] --> Q1{"Real content?"}
    Q1 -- no --> R["Human review"]
    Q1 -- yes --> Q2{"Model answered?"}
    Q2 -- no --> R
    Q2 -- yes --> Q3{"Confidence >= 0.75?"}
    Q3 -- no --> R
    Q3 -- yes --> Q4{"No injection signal?"}
    Q4 -- no --> R
    Q4 -- yes --> Q5{"Model at least as alarmed<br/>as the urgency rules?"}
    Q5 -- no --> R
    Q5 -- yes --> Q6{"Category agrees with<br/>confident rules?"}
    Q6 -- no --> R
    Q6 -- yes --> OK["Auto-handled"]
```

## Run it

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env          # then put your OpenRouter key in .env
.\.venv\Scripts\python.exe -X utf8 main.py                 # all 300 tickets
.\.venv\Scripts\python.exe -X utf8 main.py --limit 20      # quick smoke test
.\.venv\Scripts\python.exe -X utf8 main.py --no-llm        # rules only, no key needed
.\.venv\Scripts\python.exe -X utf8 -m pytest -q tests      # 36 tests, no network
```

Any OpenAI-compatible provider works. Set `OPENROUTER_API_KEY` and `TRIAGE_MODEL`
(default `x-ai/grok-4.3`; `--model` overrides it per run). No key set: it runs in rules-only mode,
where every ticket is routed to review.

**Outputs** (in `output/`)

| File | What it is |
|---|---|
| `results.csv` | Required file: `id, category, priority, needs_review`. Labels are left empty for tickets sent to review. |
| `review_queue.csv` | The human list: model's suggestion, confidence, and why it was flagged. Most urgent suggestions first. |
| `report.md` / `report.json` | How the 300 tickets were handled (below). |
| `audit.jsonl` | One line per ticket: model answer, rules answer, decision, reasons, latency, tokens, prompt version. |
| `decisions.json` | Everything above joined with the ticket text (for any future review UI). |

## Result on the 300 tickets (`x-ai/grok-4.3`, prompt v4)

- **285 handled automatically (95.0%)**, **15 sent to human review (5.0%)**, **0 model failures**, 0 tickets lost.
- Review reasons (a ticket can have several): low model confidence 9, too little content 3,
  urgent-looking wording but model rated it lower 3, prompt-injection attempt 2, empty ticket 1.
- Auto-handled mix: Billing 67, Technical 61, Account 66, Shipping 44, Other 47;
  Low 95, Medium 107, High 50, Urgent 33.
- Full run: 172 s with 8 workers (1.7 tickets/s), p50 latency 4.2 s, about 430k tokens.

### Is it actually right?

"95% handled automatically" is coverage, not accuracy. To measure quality I labelled a stratified
sample of 55 tickets (`labeled_sample.csv`) and scored each run with `evaluate.py`.

> **Caveat, read this:** the labels are mine, written with the same rubric as the prompt, and the
> sample is small. Treat the numbers as a sanity check and a regression test, not a benchmark.
> Please correct any label you disagree with and re-run `evaluate.py`.

| Run on the 55-ticket sample (auto-handled only) | grok-4.3 | gpt-4o-mini |
|---|---|---|
| Category correct | 49/49 | 47/48 |
| Priority exactly correct | 48/49 (98%) | 41/48 (85%) |
| Priority within one level | 100% | 100% |
| **Silently under-prioritised** | **0** | **1** (a data-privacy request, Low vs Medium) |
| Truly Urgent tickets: auto-Urgent / sent to human / silently missed | 12 / 0 / **0** | 11 / 1 / **0** |
| Tickets that must go to a human: caught | 6/6 | 6/6 |
| Full-run time, 300 tickets | 172 s (8 workers) | 40 s (12 workers) |
| Tokens (prompt / completion) | 305k / 124k | 249k / 14k |

Cross-check of the two models over all 300 tickets (`compare.py`): they agree on category for
287/299 and on priority for 259/299; they are **two or more levels apart on exactly 1 ticket**
(the injection attempt). The 40 priority disagreements are almost all the Medium/High boundary.

## How it works

**Signals first (`fallback.py`).** Cheap deterministic checks run on every ticket before and after
the model: empty or junk content, prompt-injection phrasing, urgent or high-risk wording
(fraud, hacked, legal, outages), non-Latin script, truncation. Pasted logs are stripped
before keyword matching so words like `leak` or `hub.sync` inside a log can't trigger anything.

**LLM (`llm_client.py`, `prompt.py`).** One call per ticket, temperature 0, strict JSON out
(`category, priority, confidence, reason, injection_attempt, multiple_issues`). The ticket is
wrapped in `<ticket>` tags and declared untrusted. Output is validated against the allowed labels;
bad output gets one repair attempt that tells the model what was wrong. Transient errors
(429, 402, 5xx, timeouts) retry with exponential backoff; auth or unknown-model errors do not.
Long log pastes are cut to head and tail before sending.

**Decision gate (`gate.py`).** A ticket goes to a human if any of these hold:

| Reason | Why |
|---|---|
| Empty, or too little real content | Nothing to classify; don't pay for a call or guess. |
| Model unavailable (error, timeout, breaker open) | Only the keyword fallback ran, and its output is never trusted alone. |
| Confidence below 0.75 (minus 0.10 if the ticket mixes issues) | The model says it is unsure. |
| Prompt-injection signal, or the model reports one | Text is trying to steer the classifier. |
| **Model is calmer than the rules**: urgent/high-risk wording but the model's priority is lower | The one-sided rule. Over-rating a calm ticket costs a minute; under-rating an urgent one costs a customer. The reverse is allowed through. |
| Model and rules disagree on category (only when rules are confident) | Cheap second opinion. |

**Resilience (`pipeline.py`).** A circuit breaker stops calling the model after 6 consecutive
failures, so a dead provider doesn't stall 300 workers on timeouts. The rest of the run finishes
with the keyword fallback and review routing. A per-ticket exception never loses the other tickets.
A JSON cache keyed by (prompt version, model, ticket text) makes re-runs and duplicates free.
Errors that retrying can never fix (bad key, unknown or deprecated model) fail fast: a one-ticket
preflight call stops the run with a clear message before any real work, and mid-run they open the
breaker immediately. All of this is covered by tests, including a simulated provider outage.

## Design note: 50,000 tickets a day, and still working a month later

1. **Queue and stateless workers.** Tickets arrive on a queue, and workers classify them in parallel
   and write results plus the audit record. Each ticket is idempotent via the cache key, so retries
   and replays are safe. Failures land in a dead-letter queue, and the circuit breaker plus keyword
   fallback keep tickets flowing, as extra review volume rather than an outage. 50k a day is about
   0.6 tickets/s on average, so even the slower model at 1.7 tickets/s on 8 workers has headroom;
   scale workers for peaks.
2. **Spend the model where it matters (cascade).** Our cross-check shows the cheap model uses about
   a ninth of the completion tokens and is about 4x faster, but it under-rates the dangerous cases
   (it called a 40-unit clinic outage and a legal breach notice High, not Urgent, at 0.9
   confidence). The deterministic urgency signals catch those. At scale: run the cheap model
   on everything, and send tickets where it says High/Urgent, or where it is unsure, to the
   stronger model. Re-run the evaluation before trusting this on real traffic.
3. **Never trust self-reported confidence alone.** One model scored the junk ticket
   "asdf asdf test test 123" at 0.9. Safety comes from independent checks (rules, injection
   detection, the one-sided urgency rule), not from the model grading itself. The threshold is a
   dial: sample some auto-accepted tickets for human audit and set it so reviewers' capacity and
   audited error rate both stay acceptable.
4. **Know what "good" means before you ship.** Keep a labelled golden set (grown from reviewer
   corrections), including the nasty cases: urgent tickets with polite wording, other languages,
   injections, junk. Every prompt or model change must pass `evaluate.py` first, and the metric that
   blocks a release is *silent under-prioritisation of urgent tickets*, not overall accuracy.
5. **Monitor the right signals.** Track daily: review rate, fallback rate and breaker trips, error
   and latency percentiles, tokens per ticket, priority and category mix, and confidence
   distribution. Drift in any of these (a new product launch changes the mix; a provider silently
   updates a model) shows up here first. Alert on shifts, not just thresholds.
6. **Close the loop with humans.** Reviewer decisions are logged against the model's suggestion.
   They feed the golden set, show which review reasons are worth their cost (for example, the
   category-disagreement rule was mostly noise until log text was stripped), and measure
   the audited error rate on auto-accepted tickets, which is what answers "is it still working a month
   later". Run a shadow second model on a sample and review where it disagrees with the primary.
   Version the prompt and model in every audit line (already done) so any regression can be traced.

## What building it taught me (data traps, and what changed)

- The data is full of traps: subject lines that mislead ("Minor issue" was a 40-unit outage), polite
  wording over emergencies, 15k-character log pastes, Hindi/Japanese/German/French/Italian tickets,
  two prompt-injection tickets, and junk tickets (`help`, `asdf test`, an empty ticket).
- **Iteration, measured on the labelled sample:** keyword rules were firing on the word "app" and on
  pasted logs, so 3 of 4 category flags were wrong; stripping logs and generic words cut those to 1.
  Cross-checking two models then exposed that polite emergencies slipped past the cheap model, so I
  added urgency patterns and tightened the rubric (v3). The cheap model sometimes echoed the schema
  line verbatim; the retry now explains the error and the schema line is a concrete example (v4).
- Mid-way the provider returned HTTP 402 (credits). Those tickets degraded to the fallback and review
  instead of failing the run, which is the behaviour the brief asks for. 402 is now a bounded retry.

## Limits and honest caveats

- Labels in `labeled_sample.csv` are mine (55 tickets), so accuracy figures are indicative only.
- The urgency regexes were extended after seeing failures in this dataset. They are recall-oriented
  by design (a false alarm is cheap) but could be over-fitted to this data. Real traffic needs the
  golden-set check from the design note.
- Priority at the Medium/High boundary is genuinely ambiguous, and the two models disagree there.
  The rubric in `prompt.py` is a policy choice a support lead should own.
- The review queue is a CSV. A small review UI would be the natural next step.

## Layout

```
main.py            CLI                         evaluate.py   score a run against labeled_sample.csv
compare.py         diff two runs               labeled_sample.csv   55 hand labels (author's)
triage/            config, loader, fallback (signals + rules), prompt, llm_client,
                   gate, pipeline (breaker, cache, outputs), report
tests/             36 tests, no network        data/         tickets.csv
output/            final run (grok-4.3, v4)    runs/         v4 outputs for both models
```
