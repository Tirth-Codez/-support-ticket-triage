"""Cross-check two runs: where do two different models disagree?

    python compare.py runs/a runs/b

Disagreements are the cheapest available signal of where labels are genuinely ambiguous or
where one model is wrong. This is also the shape of the "shadow model" check proposed in the
design note for monitoring at scale.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

from triage.models import PRIORITY_RANK


def load(d: Path) -> dict:
    return {r["decision"]["id"]: r for r in json.load(open(d / "decisions.json", encoding="utf-8"))}


def label(r: dict) -> tuple[str, str] | None:
    llm = r["decision"]["llm"]
    return (llm["category"], llm["priority"]) if llm else None


def main(a_dir: str, b_dir: str) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    a, b = load(Path(a_dir)), load(Path(b_dir))
    ids = [i for i in a if i in b and label(a[i]) and label(b[i])]
    cat_diff = [i for i in ids if label(a[i])[0] != label(b[i])[0]]
    pri_diff = [i for i in ids if label(a[i])[1] != label(b[i])[1]]
    big = [i for i in pri_diff if abs(PRIORITY_RANK[label(a[i])[1]] - PRIORITY_RANK[label(b[i])[1]]) >= 2]
    print(f"{len(ids)} tickets answered by both models")
    print(f"  category agreement: {len(ids) - len(cat_diff)}/{len(ids)}")
    print(f"  priority agreement: {len(ids) - len(pri_diff)}/{len(ids)}  (2+ levels apart: {len(big)})")

    # Would the gate have caught these anyway?
    unseen = [i for i in set(cat_diff) | set(pri_diff)
              if not a[i]["decision"]["needs_review"] and not b[i]["decision"]["needs_review"]]
    print(f"  disagreements that BOTH runs auto-accepted (no human would see them): {len(unseen)}\n")

    for i in sorted(set(cat_diff) | set(pri_diff)):
        t = a[i]["ticket"]
        body = " ".join(t["body"].split())[:200]
        print(f"{i} | {t['subject'][:36]}")
        print(f"    A: {label(a[i])} conf={a[i]['decision']['llm']['confidence']}  {a[i]['decision']['model_reason'][:90]}")
        print(f"    B: {label(b[i])} conf={b[i]['decision']['llm']['confidence']}  {b[i]['decision']['model_reason'][:90]}")
        print(f"    text: {body}")
    return 0


if __name__ == "__main__":
    if len(sys.argv) != 3:
        print(__doc__)
        raise SystemExit(2)
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
