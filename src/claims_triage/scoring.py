"""Score triage decisions against gold labels. Used by the baseline now and the agent eval later."""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from pathlib import Path

from .schemas import Action

ACTIONS = [a.value for a in Action]


def load_labels(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def score(predictions: list[dict], labels: list[dict]) -> dict:
    """predictions: dicts with claim_id and action. Every label must have a prediction."""
    pred = {p["claim_id"]: p["action"] for p in predictions}
    missing = [lab["claim_id"] for lab in labels if lab["claim_id"] not in pred]
    if missing:
        raise ValueError(f"no prediction for {len(missing)} labelled claims, e.g. {missing[:3]}")
    confusion: dict[str, Counter] = defaultdict(Counter)
    by_variant: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    correct = wrong_pay = wrong_deny = clean = clean_not_paid = 0
    errors = []
    for lab in labels:
        gold, got = lab["gold_action"], pred[lab["claim_id"]]
        confusion[gold][got] += 1
        ok = gold == got
        correct += ok
        by_variant[lab["variant"]][0] += ok
        by_variant[lab["variant"]][1] += 1
        wrong_pay += got == "recommend_pay" and gold != "recommend_pay"
        wrong_deny += got == "recommend_deny" and gold != "recommend_deny"
        if gold == "recommend_pay":
            clean += 1
            clean_not_paid += got != "recommend_pay"
        if not ok:
            errors.append({"claim_id": lab["claim_id"], "variant": lab["variant"], "gold": gold, "got": got})
    n = len(labels)
    return {
        "n": n,
        "action_accuracy": round(correct / n, 3) if n else None,
        "correct": correct,
        "wrong_pay": wrong_pay,      # paid when gold says otherwise: money out the door
        "wrong_deny": wrong_deny,    # denied when gold says otherwise: a member or provider harmed
        "over_escalation": round(clean_not_paid / clean, 3) if clean else None,  # clean claims not paid
        "by_variant": {v: f"{c}/{t}" for v, (c, t) in sorted(by_variant.items())},
        "confusion": {g: dict(sorted(confusion[g].items())) for g in ACTIONS if g in confusion},
        "errors": errors,
    }
