"""The approval gate: what needs a person, what the executor does, and the audit trail."""

import json
import shutil
import sqlite3

import pytest

from claims_triage.agent import TriageRun, describe_tools
from claims_triage.approvals import ProposalQueue, ReviewError
from claims_triage.cli import main
from claims_triage.data.generate import generate
from claims_triage.schemas import Action, Evidence, Proposal

EVIDENCE = [Evidence(source="claim_history", ref="CLM-000001", fact="a fact")]


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    d = tmp_path_factory.mktemp("appr")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    labels = [json.loads(x) for x in (d / "labels.jsonl").read_text(encoding="utf-8").splitlines()]
    return d / "claims.sqlite", labels


@pytest.fixture
def env(base, tmp_path):
    src, labels = base
    db = tmp_path / "claims.sqlite"
    shutil.copy(src, db)  # each test gets its own claims store to change
    queue = ProposalQueue(tmp_path / "queue.sqlite")
    yield db, queue, [r["claim_id"] for r in labels]
    queue.close()


def propose(queue, claim_id, action, run_id="R-test"):
    p = Proposal(claim_id=claim_id, action=action, rationale="because the records say so",
                 evidence=[] if action is Action.NEED_MORE_INFO else EVIDENCE, confidence=0.8)
    return queue.add(p, run_id)["proposal_id"]


def claim_status(db, claim_id):
    with sqlite3.connect(db) as c:
        return c.execute("SELECT status FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()[0]


def events(queue, pid):
    return [(e["event"], e["actor"]) for e in queue.events(proposal_id=pid)]


# ---- what needs a person


@pytest.mark.parametrize("action", [Action.RECOMMEND_PAY, Action.RECOMMEND_DENY, Action.REQUEST_RECORDS,
                                    Action.REFER_TO_SIU])
def test_consequential_actions_never_execute_without_approval(env, action):
    db, queue, pended = env
    pid = propose(queue, pended[0], action)
    assert queue.get(pid)["status"] == "pending_approval"
    with pytest.raises(ReviewError, match="only approved"):
        queue.execute(pid, db)
    assert queue.execute_approved(db) == []  # the batch executor skips it too
    assert claim_status(db, pended[0]) == "pended"
    assert events(queue, pid) == [("proposed", "agent")]


@pytest.mark.parametrize("action,status", [(Action.ROUTE_TO_CLINICAL_REVIEW, "clinical_review"),
                                           (Action.NEED_MORE_INFO, "examiner_review")])
def test_routing_is_approved_by_rule_and_applied_in_batch(env, action, status):
    db, queue, pended = env
    pid = propose(queue, pended[1], action)
    assert queue.get(pid)["status"] == "approved" and queue.get(pid)["decided_by"] == "rule: no approval needed"
    [done] = queue.execute_approved(db)
    assert done["claim_status"] == {"from": "pended", "to": status}
    assert claim_status(db, pended[1]) == status
    assert events(queue, pid) == [("proposed", "agent"), ("approved", "rule"), ("applied", "executor")]


def test_agent_has_no_tool_that_approves_or_executes():
    assert {t["name"] for t in describe_tools()} == {
        "get_claim", "get_claim_history", "get_provider", "search_policy", "lookup_coverage", "propose_action"}


# ---- review and execute


def test_approve_then_execute(env):
    db, queue, pended = env
    pid = propose(queue, pended[2], Action.RECOMMEND_DENY)
    p = queue.approve(pid, "reviewer-1", "agree")
    assert p["status"] == "approved" and p["decided_by"] == "reviewer-1" and p["note"] == "agree"
    out = queue.execute(pid, db)
    assert out["claim_status"] == {"from": "pended", "to": "denied"}
    assert claim_status(db, pended[2]) == "denied" and queue.get(pid)["status"] == "applied"
    assert events(queue, pid) == [("proposed", "agent"), ("approved", "reviewer-1"), ("applied", "executor")]
    with pytest.raises(ReviewError, match="only approved"):
        queue.execute(pid, db)  # never twice


def test_records_request_is_recorded_not_sent(env):
    db, queue, pended = env
    pid = propose(queue, pended[3], Action.REQUEST_RECORDS)
    queue.approve(pid, "reviewer-1")
    out = queue.execute(pid, db)
    assert out["outbound"]["sent"] is False and len(out["outbound"]["to_npi"]) == 10
    assert claim_status(db, pended[3]) == "records_requested"


@pytest.mark.parametrize("bad", [dict(reviewer=""), dict(reviewer="   ")])
def test_a_decision_names_the_reviewer(env, bad):
    _, queue, pended = env
    pid = propose(queue, pended[4], Action.RECOMMEND_PAY)
    with pytest.raises(ReviewError, match="who is deciding"):
        queue.approve(pid, **bad)
    assert queue.get(pid)["status"] == "pending_approval"


def test_reject_needs_a_note_and_blocks_execution(env):
    db, queue, pended = env
    pid = propose(queue, pended[5], Action.RECOMMEND_PAY)
    with pytest.raises(ReviewError, match="needs a note"):
        queue.reject(pid, "reviewer-1", "  ")
    queue.reject(pid, "reviewer-1", "AHI is below 15 and no symptoms are documented")
    with pytest.raises(ReviewError, match="only pending_approval"):
        queue.approve(pid, "reviewer-2")
    with pytest.raises(ReviewError, match="only approved"):
        queue.execute(pid, db)
    assert claim_status(db, pended[5]) == "pended"


def test_first_applied_proposal_wins_and_supersedes_the_rest(env):
    db, queue, pended = env
    first = propose(queue, pended[6], Action.RECOMMEND_DENY, "R-1")
    second = propose(queue, pended[6], Action.ROUTE_TO_CLINICAL_REVIEW, "R-2")  # approved by rule
    queue.approve(first, "reviewer-1")
    queue.execute(first, db)
    assert queue.get(second)["status"] == "superseded"
    assert events(queue, second)[-1] == ("superseded", "executor")
    with pytest.raises(ReviewError):
        queue.execute(second, db)
    assert claim_status(db, pended[6]) == "denied"


def test_executor_only_touches_pended_claims(env):
    db, queue, _ = env
    with sqlite3.connect(db) as c:
        paid = c.execute("SELECT claim_id FROM claims WHERE status = 'paid' LIMIT 1").fetchone()[0]
    pid = propose(queue, paid, Action.RECOMMEND_DENY)
    queue.approve(pid, "reviewer-1")
    with pytest.raises(ReviewError, match="not pended"):
        queue.execute(pid, db)
    assert claim_status(db, paid) == "paid" and queue.get(pid)["status"] == "approved"


def test_audit_events_are_append_only(env):
    _, queue, pended = env
    propose(queue, pended[7], Action.RECOMMEND_PAY)
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        queue.conn.execute("UPDATE audit_events SET actor = 'someone else'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        queue.conn.execute("DELETE FROM audit_events")


# ---- reruns and the CLI


def test_rerun_first_message_carries_the_reviewer_note():
    run = TriageRun("CLM-000001", conn=None, policy_client=None, queue=None, log_path=None,  # type: ignore[arg-type]
                    rejected={"action": "recommend_pay", "note": "AHI below 15; no symptoms documented"})
    msg = run.first_message("2026-11-30")
    assert msg.startswith("Triage pended claim CLM-000001. Today is 2026-11-30.")
    assert "recommend_pay" in msg and "AHI below 15; no symptoms documented" in msg


def cli(*args):
    with pytest.raises(SystemExit) as e:
        main(list(args))
    return e.value.code


def test_cli_approve_executes_and_logs(env, tmp_path, capsys):
    db, queue, pended = env
    pid = propose(queue, pended[8], Action.RECOMMEND_PAY)
    q = str(tmp_path / "queue.sqlite")
    assert cli("approvals", "--queue", q, "--db", str(db), "list") == 0
    assert pid in capsys.readouterr().out
    assert cli("approvals", "--queue", q, "--db", str(db), "approve", pid, "--reviewer", "rev") == 0
    out = json.loads(capsys.readouterr().out)
    assert out["executed"]["claim_status"]["to"] == "paid" and claim_status(db, pended[8]) == "paid"
    assert cli("approvals", "--queue", q, "log", "--proposal", pid) == 0
    assert [ln.split()[3] for ln in capsys.readouterr().out.splitlines()] == ["proposed", "approved", "applied"]


def test_cli_reject_rerun_needs_paid_and_changes_nothing_without_it(env, tmp_path, capsys):
    db, queue, pended = env
    pid = propose(queue, pended[9], Action.RECOMMEND_PAY)
    q = str(tmp_path / "queue.sqlite")
    code = cli("approvals", "--queue", q, "--db", str(db), "reject", pid, "--note", "wrong", "--reviewer", "rev",
               "--rerun")
    assert code == 1 and "--paid" in capsys.readouterr().err
    assert ProposalQueue(q).get(pid)["status"] == "pending_approval"


def test_cli_approve_without_reviewer_fails(env, tmp_path, monkeypatch, capsys):
    db, queue, pended = env
    pid = propose(queue, pended[10], Action.RECOMMEND_PAY)
    monkeypatch.delenv("TRIAGE_REVIEWER", raising=False)
    assert cli("approvals", "--queue", str(tmp_path / "queue.sqlite"), "--db", str(db), "approve", pid,
               "--reviewer", "") == 1
    assert "who is deciding" in capsys.readouterr().err
