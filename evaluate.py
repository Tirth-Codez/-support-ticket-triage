"""Score a triage run against a hand-labelled sample.

    python evaluate.py [--out output] [--labels labeled_sample.csv]

Labels were written by the author using the prompt's own rubric (see README); they are a
sanity check, not ground truth. The metric that matters most is *silent under-prioritisation*:
a ticket whose true priority is higher than what we auto-assigned, with no human in the loop.
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path

from triage.config import DEFAULT_OUT, ROOT
from triage.models import PRIORITY_RANK


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    p = argparse.ArgumentParser()
    p.add_argument("--out", type=Path, default=DEFAULT_OUT)
    p.add_argument("--labels", type=Path, default=ROOT / "labeled_sample.csv")
    args = p.parse_args()

    labels = {r["id"]: r for r in csv.DictReader(open(args.labels, encoding="utf-8", newline=""))}
    decisions = {r["decision"]["id"]: r for r in json.load(open(args.out / "decisions.json", encoding="utf-8"))}
    ids = [i for i in labels if i in decisions]
    if not ids:
        print("No labelled tickets found in this run.")
        return 1

    auto, review = [], []
    for i in ids:
        (review if decisions[i]["decision"]["needs_review"] else auto).append(i)

    def cat_ok(i: str, cat: str) -> bool:
        return cat == labels[i]["category"] or (labels[i]["alt_category"] and cat == labels[i]["alt_category"])

    scored_auto = [i for i in auto if labels[i]["category"]]
    cat_hits = [i for i in scored_auto if cat_ok(i, decisions[i]["decision"]["category"])]
    pri_hits = [i for i in scored_auto if decisions[i]["decision"]["priority"] == labels[i]["priority"]]
    pri_near = [i for i in scored_auto if abs(PRIORITY_RANK[decisions[i]["decision"]["priority"]] - PRIORITY_RANK[labels[i]["priority"]]) <= 1]
    both = [i for i in cat_hits if i in set(pri_hits)]

    under = [i for i in scored_auto if PRIORITY_RANK[decisions[i]["decision"]["priority"]] < PRIORITY_RANK[labels[i]["priority"]]]
    over = [i for i in scored_auto if PRIORITY_RANK[decisions[i]["decision"]["priority"]] > PRIORITY_RANK[labels[i]["priority"]]]
    true_urgent = [i for i in ids if labels[i]["priority"] == "Urgent"]
    urgent_ok = [i for i in true_urgent if i in auto and decisions[i]["decision"]["priority"] == "Urgent"]
    urgent_reviewed = [i for i in true_urgent if i in review]
    urgent_silent = [i for i in true_urgent if i in auto and decisions[i]["decision"]["priority"] != "Urgent"]

    must = [i for i in ids if labels[i]["should_review"] == "yes"]
    must_caught = [i for i in must if i in review]

    def pct(a, b):
        return f"{100 * len(a) / len(b):.0f}%" if b else "n/a"

    print(f"Labelled tickets in this run: {len(ids)}  (auto-handled {len(auto)}, sent to review {len(review)})\n")
    print("ACCURACY ON AUTO-HANDLED TICKETS (what actually ships without a human)")
    print(f"  category correct:            {len(cat_hits)}/{len(scored_auto)}  {pct(cat_hits, scored_auto)}")
    print(f"  priority exactly correct:    {len(pri_hits)}/{len(scored_auto)}  {pct(pri_hits, scored_auto)}")
    print(f"  priority within one level:   {len(pri_near)}/{len(scored_auto)}  {pct(pri_near, scored_auto)}")
    print(f"  category AND priority:       {len(both)}/{len(scored_auto)}  {pct(both, scored_auto)}")
    print("\nCOSTLY ERRORS")
    print(f"  silently UNDER-prioritised:  {len(under)}  {under}")
    print(f"  over-prioritised (cheap):    {len(over)}  {over}")
    print(f"  truly Urgent tickets: {len(true_urgent)} -> auto-Urgent {len(urgent_ok)}, sent to human {len(urgent_reviewed)}, "
          f"SILENTLY MISSED {len(urgent_silent)} {urgent_silent}")
    print("\nREVIEW ROUTING")
    print(f"  tickets that MUST go to a human: {len(must)} -> caught {len(must_caught)}/{len(must)}  missed: {[i for i in must if i not in review]}")
    unneeded = [i for i in review if labels[i]["should_review"] != "yes"]
    good_guess = [i for i in unneeded if labels[i]["category"] and cat_ok(i, decisions[i]["decision"]["suggested_category"])
                  and decisions[i]["decision"]["suggested_priority"] == labels[i]["priority"]]
    print(f"  other tickets sent to review: {len(unneeded)} (model's suggestion was fully right on {len(good_guess)} of them): {unneeded}")

    print("\nMISMATCHES AMONG AUTO-HANDLED")
    for i in scored_auto:
        d = decisions[i]["decision"]
        if not cat_ok(i, d["category"]) or d["priority"] != labels[i]["priority"]:
            print(f"  {i} {decisions[i]['ticket']['subject'][:34]:34} model={d['category']}/{d['priority']} ({d['confidence']})  label={labels[i]['category']}/{labels[i]['priority']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
