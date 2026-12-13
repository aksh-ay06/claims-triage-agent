"""Evidence-fact checker: true facts pass, planted errors are caught, and what can't be checked says so."""

import json
import sqlite3

import pytest

from claims_triage.data.generate import generate
from claims_triage.evidence_check import atoms, check_evidence
from claims_triage.scoring import load_labels

NCDS = {"240.4": "AHI or RDI greater than or equal to 15 events per hour, or 5 to 14 with documented symptoms. "
                 "If calculated on less than 2 hours of recorded sleep. Saturation at or below 88%.",
        "280.1": "Bathtub Seats Deny - comfort or convenience item; hygienic equipment; not primarily medical."}


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    d = tmp_path_factory.mktemp("ec")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    chunks = d / "chunks.jsonl"
    chunks.write_text("\n".join(json.dumps({"ncd_id": k, "text": v}) for k, v in NCDS.items()), encoding="utf-8")
    conn = sqlite3.connect(f"file:{(d / 'claims.sqlite').as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    labels = {}
    for lab in load_labels(d / "labels.jsonl"):
        labels.setdefault(lab["variant"], lab)
    yield conn, labels, str(chunks)
    conn.close()


def cpap(conn, labels):
    cid = labels["mn_cpap_low_ahi"]["claim_id"]
    line = dict(conn.execute("SELECT * FROM claim_lines WHERE claim_id = ? AND line_no = 1", (cid,)).fetchone())
    att = conn.execute("SELECT attachment_id, data FROM attachments WHERE claim_id = ?", (cid,)).fetchone()
    npi = conn.execute("SELECT billing_npi FROM claims WHERE claim_id = ?", (cid,)).fetchone()[0]
    return cid, line, att[0], json.loads(att[1]), npi


def one(conn, cid, item, chunks):
    return check_evidence(conn, cid, [item], chunks)[0]


def test_true_facts_are_supported(world):
    conn, labels, chunks = world
    cid, line, att_id, study, npi = cpap(conn, labels)
    items = [
        {"source": "claim", "ref": f"{cid} line 1",
         "fact": f"E0601 RR, DOS {line['dos']}, dx G47.33, billed ${line['billed_amount']:.2f}"},
        {"source": "claim", "ref": f"{cid} {att_id}", "fact": f"AHI {study['ahi']} over {study['recorded_sleep_hours']} hours"},
        {"source": "provider", "ref": f"NPI {npi}", "fact": "DME supplier, active, participating, not excluded"},
        {"source": "policy", "ref": "NCD 240.4 §B", "fact": "AHI >= 15, or 5-14 with documented symptoms"},
    ]
    assert [c.verdict for c in check_evidence(conn, cid, items, chunks)] == ["supported"] * 4


@pytest.mark.parametrize("fact,wrong", [
    ("AHI 31.4 on the sleep study", "num:31.4"),
    ("billed $999.99", "money:999.99"),
    ("DOS 2025-02-30", "date:2025-02-30"),
    ("dx J44.9 (COPD)", "code:J44.9"),
    ("identical to paid claim CLM-999999", "id:CLM-999999"),
])
def test_planted_record_errors_are_caught(world, fact, wrong):
    conn, labels, chunks = world
    cid, *_ = cpap(conn, labels)
    c = one(conn, cid, {"source": "claim", "ref": f"{cid} line 1", "fact": fact}, chunks)
    assert c.verdict == "mismatch" and wrong in c.missing


def test_provider_status_contradictions(world):
    conn, labels, chunks = world
    cid = labels["prv_excluded"]["claim_id"]
    npi = conn.execute("SELECT rendering_npi FROM claims WHERE claim_id = ?", (cid,)).fetchone()[0]
    bad = one(conn, cid, {"source": "provider", "ref": f"NPI {npi}", "fact": "active, not excluded"}, chunks)
    assert bad.verdict == "mismatch" and "is excluded" in bad.contradictions[0]
    good = one(conn, cid, {"source": "provider", "ref": f"NPI {npi}", "fact": "on the exclusion list: excluded"}, chunks)
    assert good.verdict == "supported"
    cid2 = labels["prv_not_enrolled"]["claim_id"]
    npi2 = conn.execute("SELECT billing_npi FROM claims WHERE claim_id = ?", (cid2,)).fetchone()[0]
    c = one(conn, cid2, {"source": "provider", "ref": f"NPI {npi2}", "fact": "active enrollment"}, chunks)
    assert c.verdict == "mismatch" and "not_enrolled" in c.contradictions[0]


def test_policy_quotes_and_numbers(world):
    conn, labels, chunks = world
    cid = labels["nc_bath_seat"]["claim_id"]
    ok = one(conn, cid, {"source": "policy", "ref": "NCD 280.1",
                         "fact": "Bathtub Seats: 'Deny - comfort or convenience item; hygienic equipment'"}, chunks)
    assert ok.verdict == "supported"
    made_up = one(conn, cid, {"source": "policy", "ref": "NCD 280.1",
                              "fact": "'Bathtub seats are covered for members with unsteady gait'"}, chunks)
    assert made_up.verdict == "mismatch"
    wrong_threshold = one(conn, cid, {"source": "policy", "ref": "NCD 240.4", "fact": "AHI of at least 12 events"},
                          chunks)
    assert wrong_threshold.verdict == "mismatch" and "num:12" in wrong_threshold.missing


def test_loose_ref_and_unchecked(world):
    conn, labels, chunks = world
    cid, line, *_ = cpap(conn, labels)
    other = labels["dup_exact"]["claim_id"]
    # a fact true of the member's records but cited to another claim's line: not this claim
    loose = one(conn, cid, {"source": "claim", "ref": f"{other} line 1", "fact": f"billed ${line['billed_amount']:.2f}"},
                chunks)
    assert loose.verdict in ("loose_ref", "mismatch")
    unchecked = one(conn, cid, {"source": "claim_history", "ref": "member", "fact": "no prior CPAP claims"}, chunks)
    assert unchecked.verdict == "unchecked" and unchecked.atoms == []


def test_query_bounds_and_threshold_restatements_are_not_errors(world):
    conn, labels, chunks = world
    cid, _line, att_id, _study, _npi = cpap(conn, labels)
    items = [{"source": "claim_history", "ref": "member history", "fact": "no CPAP claims since 2025-01-01"},
             {"source": "claim", "ref": f"{cid} {att_id}", "fact": "not at or below 88%"},  # restates the NCD
             {"source": "policy", "ref": "NCD 240.4", "fact": "AHI >= 15"}]
    verdicts = [c.verdict for c in check_evidence(conn, cid, items, chunks)]
    assert verdicts == ["unchecked", "loose_ref", "supported"]


def test_atoms():
    a = atoms("DOS 11/03/2026, $1,134.56, AHI 9.5, SpO2 86%, E0601 and G47.33, ACUP-VISIT, NPI 1234567890, "
              "NCD 240.4, 42 CFR 410.27.")
    assert {"date:2026-11-03", "money:1134.56", "num:9.5", "num:86", "code:E0601", "code:G47.33",
            "code:ACUP-VISIT", "id:1234567890", "num:410.27"} <= set(a)
    assert "num:240.4" not in a


def test_policy_fact_restating_the_claims_readings_is_not_a_mismatch(world):
    conn, labels, chunks = world
    cid, _line, _att_id, study, _npi = cpap(conn, labels)
    c = one(conn, cid, {"source": "policy", "ref": "NCD 240.4",
                        "fact": f"requires AHI >= 15; not met by the study's AHI of {study['ahi']}"}, chunks)
    assert c.verdict == "loose_ref" and f"num:{float(study['ahi']):g}" in c.elsewhere
