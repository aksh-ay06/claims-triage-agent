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


# ---- second held-out set (for triage-v2)

from claims_triage.data.generate import HARD2_VARIANTS  # noqa: E402

V2_WRITTEN_FROM = {"hard_cpap_htn_in_history", "hard_walker_contradiction", "mn_cpap_mid_ahi_no_symptoms"}


@pytest.fixture(scope="module")
def heldout2(tmp_path_factory):
    d = tmp_path_factory.mktemp("ho2")
    generate(13, d / "claims.sqlite", d / "labels.jsonl", mix="heldout2")
    conn = sqlite3.connect(f"file:{(d / 'claims.sqlite').as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    yield conn, load_labels(d / "labels.jsonl")
    conn.close()


def test_heldout2_make_up(heldout2):
    _, labels = heldout2
    counts = Counter(lab["variant"] for lab in labels)
    assert len(labels) == sum(MIXES["heldout2"].values()) == 30
    assert all(counts[v] == 2 for v in HARD2_VARIANTS)
    assert not set(counts) & V2_WRITTEN_FROM  # nothing the v2 fixes were written from
    assert not set(HARD2_VARIANTS) & (set(SCENARIO_MIX) | set(HARD_VARIANTS))


def test_heldout2_planted_facts(heldout2):
    conn, labels = heldout2

    def member(cid):
        return conn.execute("SELECT member_id FROM claims WHERE claim_id = ?", (cid,)).fetchone()[0]

    def prior_attachment(cid, kind):
        return [json.loads(r[0]) for r in conn.execute(
            "SELECT a.data FROM attachments a JOIN claims c USING (claim_id) WHERE c.member_id = ? "
            "AND c.claim_id != ? AND c.status = 'paid' AND a.kind = ?", (member(cid), cid, kind))]

    for cid in claims_of(labels, "h2_oxygen_rest_missing"):
        t = att(conn, cid)["oxygen_test"]
        assert t["spo2_rest_pct"] is None and min(t["spo2_exercise_pct"], t["spo2_sleep_pct"]) >= 90
    for cid in claims_of(labels, "h2_acup_chronicity_undocumented"):
        lines = conn.execute("SELECT icd10 FROM claim_lines WHERE claim_id = ?", (cid,)).fetchall()
        assert [json.loads(r[0]) for r in lines] == [["M54.50"]] and att(conn, cid) == {}
    for cid in claims_of(labels, "h2_acup_acute_documented"):
        assert "weeks ago" in att(conn, cid)["progress_note"]["text"]
    for cid in claims_of(labels, "h2_oxygen_test_on_prior_claim"):
        assert att(conn, cid) == {} and prior_attachment(cid, "oxygen_test")[0]["spo2_rest_pct"] <= 88
    for cid in claims_of(labels, "h2_acup_note_on_prior_claim"):
        assert att(conn, cid) == {} and prior_attachment(cid, "progress_note")[0]["improvement"] is True
    for cid in claims_of(labels, "h2_sleep_study_contradiction"):
        s = att(conn, cid)["sleep_study"]
        assert s["ahi"] >= 15 and "overall AHI" in s["narrative"]
    for cid in claims_of(labels, "h2_progress_note_contradiction"):
        n = att(conn, cid)["progress_note"]
        assert n["improvement"] is True and "No change" in n["text"]
    for cid in claims_of(labels, "h2_oxygen_contradiction"):
        t = att(conn, cid)["oxygen_test"]
        assert t["spo2_rest_pct"] <= 88 and "Resting SpO2" in t["narrative"]


def test_policy_rules_miss_every_new_hard_claim(heldout2):
    conn, labels = heldout2
    for lab in labels:
        if lab["variant"] in HARD2_VARIANTS:
            assert triage(conn, lab["claim_id"], "policy").action != lab["gold_action"], lab["variant"]


# ---- short sleep recordings, split by events (decided 2026-12-13; for the next held-out set)

from claims_triage.data.generate import NEXT_VARIANTS  # noqa: E402


def test_next_variants_are_in_no_mix_and_frozen_sets_keep_the_old_label():
    assert not any(set(NEXT_VARIANTS) & set(m) for m in MIXES.values())
    assert HARD_VARIANTS["hard_cpap_short_recording"][1] == "recommend_deny"  # frozen as scored
    assert {"hard_cpap_short_recording"} <= set(MIXES["heldout"]) & set(MIXES["heldout2"])


def test_short_recordings_split_by_events(tmp_path, monkeypatch):
    monkeypatch.setitem(MIXES, "short_test", {"hard_cpap_short_mid_tier": 6, "hard_cpap_short_too_few": 6})
    generate(5, tmp_path / "c.sqlite", tmp_path / "l.jsonl", mix="short_test")
    conn = sqlite3.connect(f"file:{(tmp_path / 'c.sqlite').as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    labels = load_labels(tmp_path / "l.jsonl")
    try:
        mid, few = claims_of(labels, "hard_cpap_short_mid_tier"), claims_of(labels, "hard_cpap_short_too_few")
        assert len(mid) == len(few) == 6
        gold = {lab["claim_id"]: lab["gold_action"] for lab in labels}
        for cid in mid:
            s = att(conn, cid)["sleep_study"]
            assert s["recorded_sleep_hours"] < 2 and 10 <= s["total_events"] < 30 and s["ahi"] >= 15
            assert s["documented_symptoms"] == [] and s["documented_comorbidities"] == []
            assert gold[cid] == "request_records"
            assert triage(conn, cid, "policy").action == "request_records"
        for cid in few:
            s = att(conn, cid)["sleep_study"]
            assert s["recorded_sleep_hours"] < 2 and s["total_events"] < 10 and 5 <= s["ahi"] < 15
            assert s["documented_symptoms"]  # symptoms don't rescue a study too short for any tier
            assert gold[cid] == "recommend_deny"
            assert triage(conn, cid, "policy").action == "recommend_deny"
    finally:
        conn.close()
