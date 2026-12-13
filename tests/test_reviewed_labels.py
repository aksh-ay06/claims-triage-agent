"""The reviewed label files stay in step with the generator: same claims, same gold, reviewed status."""

import json
from pathlib import Path

import pytest

from claims_triage.data.generate import generate
from claims_triage.evals import resolve_labels
from claims_triage.scoring import load_labels

ROOT = Path(__file__).resolve().parents[1]
REVIEW_FIELDS = {"label_status", "review_decision"}


@pytest.mark.parametrize("reviewed,seed,mix", [("evals/scenarios.jsonl", 7, "training"),
                                               ("evals/heldout.jsonl", 11, "heldout"),
                                               ("evals/heldout2.jsonl", 13, "heldout2"),
                                               ("evals/heldout3.jsonl", 17, "heldout3"),
                                               ("evals/heldout4.jsonl", 19, "heldout4")])
def test_reviewed_labels_match_a_fresh_generation(reviewed, seed, mix, tmp_path):
    generate(seed, tmp_path / "c.sqlite", tmp_path / "l.jsonl", mix=mix)
    fresh = load_labels(tmp_path / "l.jsonl")
    labels = load_labels(ROOT / reviewed)
    strip = lambda r: {k: v for k, v in r.items() if k not in REVIEW_FIELDS}  # noqa: E731
    assert [strip(r) for r in labels] == [strip(r) for r in fresh]
    assert all(r["label_status"].startswith("reviewed") for r in labels)


def test_heldout_guard_accepts_the_reviewed_file():
    path, labels, reviewed = resolve_labels("heldout", ROOT / "evals/heldout.jsonl")
    assert reviewed and len(labels) == 30


def test_every_judgment_call_records_its_decision():
    calls = {"mn_cpap_mid_ahi_no_symptoms", "freq_no_improvement_note", "mn_commode_no_confinement", "prv_excluded",
             "hard_cpap_htn_in_history", "hard_walker_contradiction", "hard_cpap_short_recording",
             "h2_oxygen_rest_missing", "h2_acup_chronicity_undocumented", "h2_oxygen_contradiction",
             "h3_acup_after_lumbar_surgery", "h3_acup_metastasis_on_prior_claim", "h3_oxygen_group2_undocumented",
             "hard_cpap_short_mid_tier", "hard_cpap_short_too_few",
             "h4_cpap_prior_note_irrelevant", "h4_commode_confined_to_floor", "h4_acup_regressing"}
    for f in ("evals/scenarios.jsonl", "evals/heldout.jsonl", "evals/heldout2.jsonl", "evals/heldout3.jsonl",
              "evals/heldout4.jsonl"):
        for r in map(json.loads, (ROOT / f).read_text(encoding="utf-8").splitlines()):
            corrected = "corrected" in r["label_status"]  # a single claim relabelled; its decision is recorded
            assert ("review_decision" in r) == (r["variant"] in calls or corrected), r["claim_id"]
