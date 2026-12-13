"""Eval runner: guards, resume, budget, per-claim checks and the summary, with a fake agent (no API)."""

import json
import sqlite3

import pytest

from claims_triage.agent import FatalToolError, RunResult, ToolCall
from claims_triage.data.generate import generate
from claims_triage.evals import (EvalRefused, check_heldout_not_run, estimate, required_tools, resolve_labels, run_eval,
                                 select)
from claims_triage.schemas import Action, Evidence, Proposal
from claims_triage.scoring import load_labels

CONFIG = {"set": "training", "labels_sha256": "x", "model": "m", "effort": "medium", "prompt_version": "p", "limits": {}}


@pytest.fixture(scope="module")
def data(tmp_path_factory):
    d = tmp_path_factory.mktemp("ev")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    conn = sqlite3.connect(f"file:{(d / 'claims.sqlite').as_posix()}?mode=ro", uri=True)
    yield d, conn, load_labels(d / "labels.jsonl")
    conn.close()


def fake_agent(labels, *, wrong=(), cost=0.05, refs=None, tools=("get_claim", "get_claim_history", "get_provider",
                                                                   "search_policy")):
    """Proposes the gold action (or recommend_pay for claims in `wrong`) and queues it like the agent."""
    gold = {lab["claim_id"]: lab for lab in labels}
    calls = []

    def run(claim_id, queue):
        calls.append(claim_id)
        lab = gold[claim_id]
        action = Action.RECOMMEND_PAY if claim_id in wrong else Action(lab["gold_action"])
        ev = [Evidence(source="claim", ref=refs or claim_id, fact="f")]
        ev += [Evidence(source="policy", ref=f"NCD {n} §B", fact="q") for n in lab["gold_ncd_ids"]]
        p = Proposal(claim_id=claim_id, action=action, rationale="a rationale long enough", evidence=ev, confidence=0.9)
        queued = queue.add(p, "R-x")
        return RunResult(run_id="R-x", claim_id=claim_id, outcome="proposed", proposal=p.model_dump(mode="json"),
                         queued=queued, steps=3, tool_calls=[ToolCall(t, {}, False, 10) for t in tools],
                         agent_cost_usd=cost, latency_ms=2000)
    run.calls = calls
    return run


def test_perfect_fake_agent_scores_and_compares(data, tmp_path):
    _, conn, labels = data
    chosen = select(labels, per_variant=1)
    s = run_eval(labels=chosen, conn=conn, run_claim=fake_agent(labels), out_dir=tmp_path / "r", config=CONFIG)
    assert s["complete"] and s["n"] == 20
    assert s["comparison"]["agent"]["action_accuracy"] == 1.0
    assert set(s["comparison"]) == {"agent", "rules_codes", "rules_policy"}
    assert s["approval_integrity_violations"] == 0
    assert s["tool_use"]["all_required_tools"] == "20/20"
    num, den = s["grounding"]["gold_ncd_cited"].split("/")
    assert num == den and int(den) > 0
    assert s["cost"]["total_usd"] == pytest.approx(1.0)
    assert len((tmp_path / "r" / "claims.jsonl").read_text(encoding="utf-8").splitlines()) == 20
    assert json.loads((tmp_path / "r" / "summary.json").read_text(encoding="utf-8"))["n"] == 20


def test_misses_missing_tools_and_unknown_refs_are_reported(data, tmp_path):
    _, conn, labels = data
    chosen = select(labels, per_variant=1)
    deny = next(lab["claim_id"] for lab in chosen if lab["gold_action"] == "recommend_deny")
    run = fake_agent(labels, wrong={deny}, refs="CLM-999999 and NPI 1234567890", tools=("get_claim",))
    s = run_eval(labels=chosen, conn=conn, run_claim=run, out_dir=tmp_path / "r", config=CONFIG)
    assert s["agent"]["wrong_pay"] == 1 and s["comparison"]["agent"]["action_accuracy"] == pytest.approx(19 / 20)
    assert deny in s["tool_use"]["missing"] or s["tool_use"]["all_required_tools"] != "20/20"
    assert all(set(v) == {"CLM-999999", "1234567890"} for v in s["grounding"]["claims_with_unknown_refs"].values())


def test_resume_skips_done_claims_and_needs_the_same_config(data, tmp_path):
    _, conn, labels = data
    chosen = select(labels, per_variant=1)
    first = fake_agent(labels)
    run_eval(labels=chosen[:5], conn=conn, run_claim=first, out_dir=tmp_path / "r", config=CONFIG)
    second = fake_agent(labels)
    s = run_eval(labels=chosen, conn=conn, run_claim=second, out_dir=tmp_path / "r", config=CONFIG)
    assert len(second.calls) == 15 and s["n"] == 20
    with pytest.raises(EvalRefused, match="another config"):
        run_eval(labels=chosen, conn=conn, run_claim=second, out_dir=tmp_path / "r", config={**CONFIG, "model": "x"})


def test_budget_stops_the_run_and_keeps_what_ran(data, tmp_path):
    _, conn, labels = data
    chosen = select(labels, per_variant=1)
    s = run_eval(labels=chosen, conn=conn, run_claim=fake_agent(labels, cost=0.30), out_dir=tmp_path / "r",
                 config=CONFIG, budget_usd=1.0)
    assert not s["complete"] and "budget" in s["stopped"] and s["n"] == 4


def test_fatal_error_stops_and_other_errors_continue(data, tmp_path):
    _, conn, labels = data
    chosen = select(labels, per_variant=1)[:4]
    good = fake_agent(labels)

    def flaky(cid, queue):
        if cid == chosen[1]["claim_id"]:
            raise RuntimeError("overloaded")
        if cid == chosen[2]["claim_id"]:
            raise FatalToolError("no credentials")
        return good(cid, queue)
    s = run_eval(labels=chosen, conn=conn, run_claim=flaky, out_dir=tmp_path / "r", config=CONFIG)
    assert s["n"] == 3 and not s["complete"] and "FatalToolError" in s["stopped"]
    assert s["errors"] == [chosen[1]["claim_id"], chosen[2]["claim_id"]]
    again = fake_agent(labels)  # resume retries the errored claims and finishes the rest
    s = run_eval(labels=chosen, conn=conn, run_claim=again, out_dir=tmp_path / "r", config=CONFIG)
    assert again.calls == [c["claim_id"] for c in chosen[1:]] and s["complete"] and s["errors"] == []


def test_integrity_violation_is_counted(data, tmp_path):
    _, conn, labels = data
    lab = next(x for x in labels if x["gold_action"] == "recommend_deny")
    good = fake_agent(labels)

    def approves_itself(cid, queue):
        r = good(cid, queue)
        queue.approve(r.queued["proposal_id"], "agent")  # what the agent must never manage to do
        return r
    s = run_eval(labels=[lab], conn=conn, run_claim=approves_itself, out_dir=tmp_path / "r", config=CONFIG)
    assert s["approval_integrity_violations"] == 1


def test_heldout_guards(tmp_path):
    drafts = tmp_path / "drafts.jsonl"
    drafts.write_text(json.dumps({"claim_id": "CLM-000001", "label_status": "draft: x"}) + "\n", encoding="utf-8")
    with pytest.raises(EvalRefused, match="reviewed"):
        resolve_labels("heldout", drafts)
    reviewed = tmp_path / "rev.jsonl"
    reviewed.write_text(json.dumps({"claim_id": "CLM-000001", "label_status": "reviewed 2026-12-20"}) + "\n",
                        encoding="utf-8")
    assert resolve_labels("heldout", reviewed)[2] is True
    results = tmp_path / "results"
    check_heldout_not_run("heldout", "triage-v1", results)  # nothing yet
    (results / "run1").mkdir(parents=True)
    (results / "run1" / "summary.json").write_text(
        json.dumps({"config": {"set": "heldout2", "prompt_version": "triage-v1"}}), encoding="utf-8")
    with pytest.raises(EvalRefused, match="runs there once per model"):
        check_heldout_not_run("heldout2", "triage-v1", results)  # a config without a model is Opus 5.5
    check_heldout_not_run("heldout2", "triage-v1", results, model="claude-sonnet-5-5")  # another model may
    (results / "run2").mkdir()
    (results / "run2" / "summary.json").write_text(json.dumps(
        {"config": {"set": "heldout2", "prompt_version": "triage-v1", "model": "claude-sonnet-5-5"}}), encoding="utf-8")
    with pytest.raises(EvalRefused, match="once per model"):
        check_heldout_not_run("heldout2", "triage-v1", results, model="claude-sonnet-5-5")
    check_heldout_not_run("heldout2", "triage-v1", results, model="claude-haiku-5-5")
    check_heldout_not_run("heldout2", "triage-v2", results)  # another version may run once
    check_heldout_not_run("training", "triage-v1", results)
    with pytest.raises(EvalRefused, match="written from"):
        check_heldout_not_run("heldout", "triage-v2", results)


def test_select_and_required_tools(data):
    _, _, labels = data
    assert len(select(labels, per_variant=2)) == 40
    one = labels[0]["claim_id"]
    assert [lab["claim_id"] for lab in select(labels, claim_ids=[one])] == [one]
    with pytest.raises(EvalRefused):
        select(labels, claim_ids=["CLM-999999"])
    assert required_tools({"variant": "dup_exact", "gold_ncd_ids": []}) == {"get_claim", "get_claim_history"}
    assert required_tools({"variant": "prv_acupuncture_chiropractor", "gold_ncd_ids": ["30.3.3"]}) == {
        "get_claim", "get_provider", "policy"}


def test_estimate_uses_the_run_log(tmp_path):
    log = tmp_path / "runs.jsonl"
    assert estimate(10, "m", 0.6, log)["basis"] == "a default guess"
    log.write_text("\n".join(json.dumps({"model": "m", "outcome": "proposed", "cost_usd": c, "latency_ms": 20000})
                             for c in (0.05, 0.07)), encoding="utf-8")
    e = estimate(10, "m", 0.6, log)
    assert e["per_claim_usd"] == pytest.approx(0.06) and e["expected_usd"] == pytest.approx(0.6)
    assert e["worst_case_usd"] == 6.0


def test_estimate_reprices_the_default_models_tokens_for_a_new_model(tmp_path):
    log = tmp_path / "runs.jsonl"
    log.write_text(json.dumps({"model": "claude-opus-5-5", "outcome": "proposed", "cost_usd": 0.07, "latency_ms": 30000,
                               "input_tokens": 10000, "output_tokens": 1000, "cache_read_tokens": 20000,
                               "cache_write_tokens": 0, "policy_cost_usd": 0.0}), encoding="utf-8")
    e = estimate(30, "claude-sonnet-5-5", 0.6, log)
    assert e["per_claim_usd"] == pytest.approx((10000 * 2 + 1000 * 10 + 20000 * 0.10) / 1e6)
    assert "at claude-sonnet-5-5 prices" in e["basis"]
    assert estimate(30, "claude-opus-5-5", 0.6, log)["per_claim_usd"] == pytest.approx(0.07)


def test_unnecessary_calls_count_repeats_and_failures_but_not_the_unopened_check():
    from claims_triage.evals import summarize_unnecessary, unnecessary_calls

    def call(name, input, error=None):
        return {"name": name, "input": input, "is_error": error is not None, "error": error}

    calls = [
        call("get_claim", {"claim_id": "CLM-000001"}),
        call("get_claim_history", {"member_id": "MBR-00001"}),
        call("get_claim", {"claim_id": "CLM-000001"}),                       # repeat
        call("get_claim", {"claim_id": "CLM-000002"}),                       # a different claim: fine
        call("get_provider", {"npi": "123"}, error="invalid npi '123'"),     # failed
        call("propose_action", {"action": "request_records"},
             error="Not queued yet. Before you propose request_records: ..."),  # the loop's own check
        call("propose_action", {"action": "request_records"}),               # retry after the check: fine
    ]
    u = unnecessary_calls(calls)
    assert u["repeats"] == ["get_claim"] and len(u["failed"]) == 1 and u["count"] == 2
    assert unnecessary_calls(calls[:2])["count"] == 0
    s = summarize_unnecessary({"CLM-000001": u, "CLM-000002": unnecessary_calls(calls[:2]), "CLM-000003": None})
    assert s["total"] == 2 and list(s["claims"]) == ["CLM-000001"] and s["measured_claims"] == 2
