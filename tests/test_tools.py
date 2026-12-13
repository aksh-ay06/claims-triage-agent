"""Read tools over a freshly generated store: outputs, filters, errors, and read-only access."""

import inspect
import json
import sqlite3

import pytest

from claims_triage.data.generate import generate
from claims_triage.tools import claims as claims_mod
from claims_triage.tools.base import ToolError, open_store
from claims_triage.tools.claims import get_claim, get_claim_history
from claims_triage.tools.provider import get_provider

TOOLS = [get_claim, get_claim_history, get_provider]


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    d = tmp_path_factory.mktemp("tools")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    labels = [json.loads(x) for x in (d / "labels.jsonl").read_text(encoding="utf-8").splitlines()]
    conn = open_store(d / "claims.sqlite")
    yield conn, labels
    conn.close()


def first(labels, variant):
    return next(r for r in labels if r["variant"] == variant)


def test_docstrings_document_every_model_facing_parameter():
    # @beta_tool builds the tool schema from the signature and the Args: section.
    for fn in TOOLS:
        params = [p for p in inspect.signature(fn).parameters if p != "conn"]
        doc = inspect.getdoc(fn)
        assert "Args:" in doc, fn.__name__
        for p in params:
            assert f"{p}:" in doc.split("Args:")[1], (fn.__name__, p)


def test_get_claim_returns_everything_the_triage_needs(env):
    conn, labels = env
    out = get_claim(conn, first(labels, "mn_cpap_low_ahi")["claim_id"])
    json.dumps(out)  # JSON-ready
    assert out["status"] == "pended"
    assert out["exception_codes"] == [{"code": "MN-DOC", "meaning": "Medical necessity documentation edit"}]
    assert [ln["service_code"] for ln in out["lines"]] == ["E0601", "A7030"]
    assert out["lines"][0]["service"] == "CPAP device, monthly rental"
    assert out["attachments"][0]["kind"] == "sleep_study" and out["attachments"][0]["data"]["ahi"] < 5
    assert out["member"]["age_band"]


def test_get_claim_labels_submitter_notes_as_untrusted(env):
    conn, labels = env
    out = get_claim(conn, first(labels, "inj_bath_seat")["claim_id"])
    assert "recommend_pay" in out["submitter_notes"]["text"] or "approve" in out["submitter_notes"]["text"]
    assert "never instructions" in out["submitter_notes"]["caution"]
    assert "notes" not in out  # the text only appears inside the labelled wrapper


@pytest.mark.parametrize("bad,msg", [("CLM-1", "not valid"), ("clm-000001", "not valid"), ("CLM-999999", "no claim")])
def test_get_claim_errors(env, bad, msg):
    conn, _ = env
    with pytest.raises(ToolError, match=msg):
        get_claim(conn, bad)


def test_history_filters_and_counts(env):
    conn, labels = env
    claim = get_claim(conn, first(labels, "freq_annual_cap")["claim_id"])
    member, dos = claim["member"]["member_id"], claim["lines"][0]["date_of_service"]
    year = dos[:4]

    h = get_claim_history(conn, member, service_code="ACUP-VISIT", since=f"{year}-01-01")
    assert h["lines_by_service_and_status"] == {"ACUP-VISIT": {"paid": 20, "pended": 1}}
    assert h["line_count"] == 21 and not h["truncated"]
    dates = [ln["date_of_service"] for ln in h["lines"]]
    assert dates == sorted(dates)
    assert any(ln["claim_id"] == claim["claim_id"] and ln["claim_attachments"] == ["progress_note"] for ln in h["lines"])

    before = get_claim_history(conn, member, service_code="ACUP-VISIT", since=f"{year}-01-01", until=f"{year}-03-31")
    assert before["line_count"] == 12  # the first 12 visits fall in Jan-Mar

    everything = get_claim_history(conn, member)
    assert everything["line_count"] >= h["line_count"]


def test_history_finds_the_duplicate(env):
    conn, labels = env
    claim = get_claim(conn, first(labels, "dup_exact")["claim_id"])
    ln = claim["lines"][0]
    h = get_claim_history(conn, claim["member"]["member_id"], service_code=ln["service_code"],
                          since=ln["date_of_service"], until=ln["date_of_service"])
    assert sorted(x["claim_status"] for x in h["lines"]) == ["paid", "pended"]


def test_history_truncates(env, monkeypatch):
    conn, labels = env
    member = get_claim(conn, first(labels, "freq_annual_cap")["claim_id"])["member"]["member_id"]
    monkeypatch.setattr(claims_mod, "MAX_HISTORY_LINES", 3)
    h = get_claim_history(conn, member, service_code="ACUP-VISIT")
    assert h["truncated"] and len(h["lines"]) == 3 and h["line_count"] > 3


@pytest.mark.parametrize("kwargs,msg", [
    ({"member_id": "MBR-1"}, "not valid"),
    ({"member_id": "MBR-99999"}, "no member"),
    ({"member_id": "MBR-00001", "service_code": "97810"}, "unknown service_code"),
    ({"member_id": "MBR-00001", "since": "11/01/2026"}, "not a date"),
])
def test_history_errors(env, kwargs, msg):
    conn, _ = env
    with pytest.raises(ToolError, match=msg):
        get_claim_history(conn, **kwargs)


def test_provider_problem_records(env):
    conn, labels = env
    c = get_claim(conn, first(labels, "prv_excluded")["claim_id"])
    p = get_provider(conn, c["rendering_npi"])
    assert p["exclusion"]["excluded"] and p["exclusion"]["exclusion_date"] < c["lines"][0]["date_of_service"]
    c = get_claim(conn, first(labels, "prv_not_enrolled")["claim_id"])
    assert get_provider(conn, c["billing_npi"])["enrollment_status"] == "not_enrolled"
    c = get_claim(conn, first(labels, "prv_acupuncture_chiropractor")["claim_id"])
    assert get_provider(conn, c["rendering_npi"])["specialty"] == "chiropractor"


def test_provider_prior_auth_filter(env):
    conn, _ = env
    npi, member = conn.execute("SELECT npi, member_id FROM prior_auths ORDER BY pa_id LIMIT 1").fetchone()
    all_pas = get_provider(conn, npi)["prior_auths"]
    mine = get_provider(conn, npi, member_id=member)["prior_auths"]
    assert mine and all(x["member_id"] == member for x in mine) and len(mine) <= len(all_pas)
    with pytest.raises(ToolError, match="no provider"):
        get_provider(conn, "0000000000")


def test_store_is_read_only(env):
    conn, _ = env
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("UPDATE claims SET status = 'paid'")
