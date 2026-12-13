"""The HTTP API: the same gate as the CLI. No API calls: triage runs use a fake run function."""

import json
import shutil
import sqlite3

import pytest

pytest.importorskip("fastapi", reason="api extra not installed")
from fastapi.testclient import TestClient  # noqa: E402

from claims_triage.api import create_app  # noqa: E402
from claims_triage.data.generate import generate  # noqa: E402
from claims_triage.schemas import Action, Evidence, Proposal  # noqa: E402

EVIDENCE = [Evidence(source="claim", ref="CLM-000001", fact="a fact")]


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    d = tmp_path_factory.mktemp("api")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    labels = [json.loads(x) for x in (d / "labels.jsonl").read_text(encoding="utf-8").splitlines()]
    return d / "claims.sqlite", labels


class FakeRun:
    """Stands in for the agent: queues the given action, records what it was called with."""

    def __init__(self, action=Action.RECOMMEND_PAY):
        self.action, self.calls = action, []

    def __call__(self, claim_id, conn, queue, rejected, prompt_version):
        self.calls.append({"claim_id": claim_id, "rejected": rejected, "prompt_version": prompt_version})
        conn.execute("SELECT 1 FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()  # a live connection
        p = Proposal(claim_id=claim_id, action=self.action, rationale="the records support it",
                     evidence=EVIDENCE, confidence=0.9)
        queued = queue.add(p, f"R-{len(self.calls)}")
        return {"run_id": f"R-{len(self.calls)}", "claim_id": claim_id, "outcome": "proposed",
                "proposal": p.model_dump(mode="json"), "queued": queued, "steps": 4,
                "tool_calls": [{"name": "get_claim", "input": {"claim_id": claim_id}, "is_error": False}],
                "model": "fake", "prompt_version": prompt_version, "agent_cost_usd": 0.0, "policy_cost_usd": 0.0,
                "latency_ms": 1}


@pytest.fixture
def api(base, tmp_path):
    src, labels = base
    db = tmp_path / "claims.sqlite"
    shutil.copy(src, db)
    fake = FakeRun()
    client = TestClient(create_app(db, tmp_path / "queue.sqlite", run_fn=fake))
    return client, fake, db, [r["claim_id"] for r in labels]


def claim_status(db, claim_id):
    with sqlite3.connect(db) as c:
        return c.execute("SELECT status FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()[0]


def test_health_and_claims(api):
    client, _, _, ids = api
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["claims"]["pended"] >= len(ids) and h["proposals"] == {}
    pended = client.get("/claims").json()
    assert {c["claim_id"] for c in pended} >= set(ids[:50]) or len(pended) == 50
    one = client.get(f"/claims/{ids[0]}").json()
    assert one["claim_id"] == ids[0] and "lines" in one
    assert client.get("/claims/CLM-999999").status_code == 404
    assert client.get("/claims/not-a-claim").status_code == 404


def test_triage_needs_paid_confirmation(api):
    client, fake, _, ids = api
    r = client.post("/triage", json={"claim_id": ids[0]})
    assert r.status_code == 402 and "confirm_paid" in r.json()["detail"] and fake.calls == []
    assert client.post("/triage", json={"claim_id": "CLM-1", "confirm_paid": True}).status_code == 422
    assert client.post("/triage", json={"claim_id": "CLM-999999", "confirm_paid": True}).status_code == 404
    bad = client.post("/triage", json={"claim_id": ids[0], "prompt_version": "v9", "confirm_paid": True})
    assert bad.status_code == 422 and fake.calls == []


def test_approve_executes_only_after_a_person_approves(api):
    client, fake, db, ids = api
    run = client.post("/triage", json={"claim_id": ids[0], "confirm_paid": True}).json()
    assert run["outcome"] == "proposed" and run["queued"]["status"] == "pending_approval"
    pid = run["queued"]["proposal_id"]
    assert claim_status(db, ids[0]) == "pended"  # proposing changes nothing
    assert [p["proposal_id"] for p in client.get("/approvals").json()] == [pid]

    assert client.post(f"/approvals/{pid}/approve", json={"reviewer": ""}).status_code == 422
    out = client.post(f"/approvals/{pid}/approve", json={"reviewer": "examiner-1", "note": "ok"}).json()
    assert out["executed"]["claim_status"] == {"from": "pended", "to": "paid"}
    assert claim_status(db, ids[0]) == "paid"
    again = client.post(f"/approvals/{pid}/approve", json={"reviewer": "examiner-1"})
    assert again.status_code == 409  # already applied
    detail = client.get(f"/approvals/{pid}").json()
    assert detail["status"] == "applied" and [e["event"] for e in detail["audit"]][-2:] == ["approved", "applied"]
    assert client.get("/audit", params={"claim_id": ids[0]}).json()


def test_approve_without_execute_leaves_the_claim(api):
    client, _, db, ids = api
    pid = client.post("/triage", json={"claim_id": ids[1], "confirm_paid": True}).json()["queued"]["proposal_id"]
    out = client.post(f"/approvals/{pid}/approve", json={"reviewer": "examiner-1", "execute": False}).json()
    assert "executed" not in out and out["proposal"]["status"] == "approved"
    assert claim_status(db, ids[1]) == "pended"


def test_reject_needs_a_note_and_a_paid_rerun_reads_it(api):
    client, fake, db, ids = api
    pid = client.post("/triage", json={"claim_id": ids[2], "confirm_paid": True}).json()["queued"]["proposal_id"]
    assert client.post(f"/approvals/{pid}/reject", json={"reviewer": "examiner-1", "note": ""}).status_code == 422
    unpaid = client.post(f"/approvals/{pid}/reject", json={"reviewer": "e", "note": "wrong", "rerun": True})
    assert unpaid.status_code == 402
    out = client.post(f"/approvals/{pid}/reject", json={"reviewer": "examiner-1", "note": "the note says otherwise",
                                                        "rerun": True, "confirm_paid": True}).json()
    assert out["proposal"]["status"] == "rejected"
    assert fake.calls[-1]["rejected"] == {"action": "recommend_pay", "note": "the note says otherwise"}
    assert out["rerun"]["queued"]["status"] == "pending_approval"
    assert claim_status(db, ids[2]) == "pended"


def test_unknown_proposal_and_missing_store(api, tmp_path):
    client, *_ = api
    assert client.get("/approvals/P-nope").status_code == 404
    assert client.post("/approvals/P-nope/approve", json={"reviewer": "e"}).status_code == 404
    missing = TestClient(create_app(tmp_path / "none.sqlite", tmp_path / "q.sqlite", run_fn=FakeRun()))
    assert missing.get("/health").status_code == 503
