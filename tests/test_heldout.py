"""The held-out mix: its make-up, the facts each rules-hard scenario plants, and that rules miss them."""

import json
import sqlite3
from collections import Counter

import pytest

from claims_triage.baseline import triage
from claims_triage.data.generate import HARD_VARIANTS, MIXES, SCENARIO_MIX, generate
from claims_triage.scoring import load_labels


@pytest.fixture(scope="module")
def heldout(tmp_path_factory):
    d = tmp_path_factory.mktemp("ho")
    generate(11, d / "claims.sqlite", d / "labels.jsonl", mix="heldout")
    conn = sqlite3.connect(f"file:{(d / 'claims.sqlite').as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    yield conn, load_labels(d / "labels.jsonl")
    conn.close()


def claims_of(labels, variant):
    return [lab["claim_id"] for lab in labels if lab["variant"] == variant]


def att(conn, cid):
    return {r["kind"]: json.loads(r["data"]) for r in conn.execute("SELECT * FROM attachments WHERE claim_id = ?", (cid,))}


def test_mix_make_up(heldout):
    _, labels = heldout
    counts = Counter(lab["variant"] for lab in labels)
    assert len(labels) == sum(MIXES["heldout"].values()) == 30
    assert all(counts[v] == 2 for v in HARD_VARIANTS)
    assert not set(HARD_VARIANTS) & set(SCENARIO_MIX)  # never in the training mix
    assert MIXES["training"] == {v: n for v, (n, *_r) in SCENARIO_MIX.items()}


def test_heldout_is_deterministic(heldout, tmp_path):
    _, labels = heldout
    generate(11, tmp_path / "c.sqlite", tmp_path / "l.jsonl", mix="heldout")
    assert load_labels(tmp_path / "l.jsonl") == labels


def test_planted_facts(heldout):
    conn, labels = heldout
    for cid in claims_of(labels, "hard_cpap_symptoms_in_narrative"):
        s = att(conn, cid)["sleep_study"]
        assert 5 <= s["ahi"] < 15 and s["documented_symptoms"] == [] and "daytime sleepiness" in s["narrative"]
    for cid in claims_of(labels, "hard_cpap_htn_in_history"):
        member = conn.execute("SELECT member_id FROM claims WHERE claim_id = ?", (cid,)).fetchone()[0]
        htn = conn.execute("SELECT COUNT(*) FROM claims c JOIN claim_lines l USING (claim_id) WHERE c.member_id = ? "
                           "AND c.status = 'paid' AND l.icd10 LIKE '%I10%'", (member,)).fetchone()[0]
        assert htn >= 2 and att(conn, cid)["sleep_study"]["documented_comorbidities"] == []
    for cid in claims_of(labels, "hard_cpap_short_recording"):
        s = att(conn, cid)["sleep_study"]
        assert s["ahi"] >= 15 and s["recorded_sleep_hours"] < 2 and s["total_events"] < 30
    for cid in claims_of(labels, "hard_commode_confined_in_order"):
        assert "confined to the bedroom" in att(conn, cid)["physician_order"]["narrative"]
    for cid in claims_of(labels, "hard_walker_contradiction"):
        a = att(conn, cid)["mobility_assessment"]
        assert a["mobility_limitation_impairs_adls_in_home"] is True and "without an assistive device" in a["narrative"]
    for cid in claims_of(labels, "hard_acup_improvement_in_text"):
        n = att(conn, cid)["progress_note"]
        assert "improvement" not in n and "3/10" in n["text"]
    for cid in claims_of(labels, "hard_oxygen_qualifies"):
        assert att(conn, cid)["oxygen_test"]["spo2_rest_pct"] <= 88
    for cid in claims_of(labels, "hard_oxygen_not_qualifying"):
        t = att(conn, cid)["oxygen_test"]
        assert min(t["spo2_rest_pct"], t["spo2_exercise_pct"], t["spo2_sleep_pct"]) >= 90


def test_rules_settle_the_standard_claims_and_miss_every_hard_one(heldout):
    conn, labels = heldout
    for lab in labels:
        got = triage(conn, lab["claim_id"], "policy").action
        if lab["variant"] in HARD_VARIANTS:
            assert got != lab["gold_action"], lab["variant"]
        else:
            assert got == lab["gold_action"], lab["variant"]
