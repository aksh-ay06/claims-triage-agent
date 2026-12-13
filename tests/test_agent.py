"""The agent loop, driven through the real SDK Tool Runner against scripted API responses
(httpx2.MockTransport): no network, no cost. Checks the requests sent, the tools run, the
proposal queued, and every way a run can end."""

import json

import anthropic
import httpx2
import pytest

from claims_triage.agent import NUDGE, PRICES, PROMPT_VERSION, FatalToolError, TriageRun
from claims_triage.approvals import ProposalQueue
from claims_triage.data.generate import generate
from claims_triage.tools.base import open_store

# ---------------------------------------------------------------- fakes


class ScriptedAPI:
    """Answers POST /v1/messages with scripted assistant turns, in order, and records each request body."""

    def __init__(self, *turns):
        self.turns = list(turns)
        self.requests: list[dict] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        self.requests.append(body)
        content, stop, usage = self.turns.pop(0)
        return httpx2.Response(200, json={
            "id": f"msg_{len(self.requests)}", "type": "message", "role": "assistant",
            "model": body["model"], "content": content, "stop_reason": stop, "stop_sequence": None,
            "usage": {"input_tokens": 1000, "output_tokens": 100, "cache_creation_input_tokens": 0,
                      "cache_read_input_tokens": 0, **(usage or {})},
        })

    def client(self) -> anthropic.Anthropic:
        return anthropic.Anthropic(api_key="test-key", max_retries=0,
                                   http_client=httpx2.Client(transport=httpx2.MockTransport(self.handler)))


def tool(name, input, i=0):
    return {"type": "tool_use", "id": f"toolu_{name}_{i}", "name": name, "input": input}


def turn(*blocks, stop="tool_use", usage=None):
    return (list(blocks), stop, usage)


def text_turn(text="Done.", stop="end_turn"):
    return ([{"type": "text", "text": text}], stop, None)


class FakePolicy:
    def __init__(self, fail=False):
        self.fail = fail

    def search(self, query, k):
        if self.fail:
            raise RuntimeError("index missing")
        return [{"chunk_id": "NCD-280.1#indications_limitations-entry-7", "ncd_id": "280.1",
                 "title": "Durable Medical Equipment Reference List", "section": "indications_limitations",
                 "score": 0.03, "text": "Bathtub Seats\nDeny - comfort or convenience item"}][:k]

    def ask(self, question):
        return {"supported": True, "answer": "x", "conditions": [], "citations": [], "cost": {"cost_usd": 0.04}}


# ---------------------------------------------------------------- fixtures


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    d = tmp_path_factory.mktemp("agent")
    generate(7, d / "claims.sqlite", d / "labels.jsonl")
    labels = {r["variant"]: r for r in map(json.loads, (d / "labels.jsonl").read_text(encoding="utf-8").splitlines())}
    conn = open_store(d / "claims.sqlite")
    yield conn, labels
    conn.close()


def make_run(world, api, claim_variant, tmp_path, policy=None, **kw):
    conn, labels = world
    claim_id = labels[claim_variant]["claim_id"]
    queue = ProposalQueue(":memory:")
    run = TriageRun(claim_id, conn=conn, policy_client=policy or FakePolicy(), queue=queue, client=api.client(),
                    log_path=tmp_path / "runs.jsonl", **kw)
    return run, queue, claim_id


def tool_results(request):
    """The tool_result blocks in the last user message of a request."""
    return [b for b in request["messages"][-1]["content"] if isinstance(b, dict) and b.get("type") == "tool_result"]


# ---------------------------------------------------------------- tests


def test_happy_path_duplicate_denial(world, tmp_path):
    conn, labels = world
    claim_id = labels["dup_exact"]["claim_id"]
    member = conn.execute("SELECT member_id FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()[0]
    evidence = [{"source": "claim_history", "ref": "prior paid claim", "fact": "same service, date and provider, paid"}]
    api = ScriptedAPI(
        turn(tool("get_claim", {"claim_id": claim_id})),
        turn(tool("get_claim_history", {"member_id": member})),
        turn(tool("propose_action", {"claim_id": claim_id, "action": "recommend_deny",
                                     "rationale": "Exact duplicate of a paid claim for the same service and date.",
                                     "evidence": evidence, "confidence": 0.9})),
    )
    run, queue, _ = make_run(world, api, "dup_exact", tmp_path)
    r = run.run()

    assert r.outcome == "proposed" and r.steps == 3
    assert [c.name for c in r.tool_calls] == ["get_claim", "get_claim_history", "propose_action"]
    assert r.queued["status"] == "pending_approval" and r.queued["needs_human_approval"]
    stored = queue.all()
    assert len(stored) == 1 and stored[0]["action"] == "recommend_deny" and stored[0]["proposed_by"] == "agent"
    assert r.agent_cost_usd == pytest.approx(3 * (1000 * 4 + 100 * 20) / 1e6)

    first = api.requests[0]
    assert first["model"] == "claude-opus-5-5" and first["output_config"] == {"effort": "medium"}
    assert first["fallbacks"] == "default" and first["cache_control"] == {"type": "ephemeral"}
    assert sorted(t["name"] for t in first["tools"]) == sorted(
        ["get_claim", "get_claim_history", "get_provider", "search_policy", "lookup_coverage", "propose_action"])
    system = first["system"] if isinstance(first["system"], str) else " ".join(b["text"] for b in first["system"])
    assert "# Untrusted text" in system
    assert first["messages"][0]["content"].startswith(f"Triage pended claim {claim_id}. Today is 2026-11-30")
    claim_json = json.loads(tool_results(api.requests[1])[0]["content"][0]["text"]
                            if isinstance(tool_results(api.requests[1])[0]["content"], list)
                            else tool_results(api.requests[1])[0]["content"])
    assert claim_json["claim_id"] == claim_id and "submitter_notes" in claim_json

    log = [json.loads(x) for x in (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert log[-1]["outcome"] == "proposed" and log[-1]["prompt_version"] == PROMPT_VERSION
    assert log[-1]["proposal"]["action"] == "recommend_deny"


def test_policy_evidence_must_be_retrieved_first(world, tmp_path):
    _, labels = world
    claim_id = labels["nc_bath_seat"]["claim_id"]
    deny = {"claim_id": claim_id, "action": "recommend_deny",
            "rationale": "Bathtub seats are a convenience item under the DME list.",
            "evidence": [{"source": "policy", "ref": "NCD 280.1", "fact": "Bathtub Seats: Deny"}], "confidence": 0.9}
    api = ScriptedAPI(
        turn(tool("propose_action", deny, 0)),           # cites 280.1 before any policy tool returned it
        turn(tool("search_policy", {"query": "bathtub seats"})),
        turn(tool("propose_action", deny, 1)),
    )
    run, queue, _ = make_run(world, api, "nc_bath_seat", tmp_path)
    r = run.run()
    rejected = tool_results(api.requests[1])[0]
    assert rejected["is_error"] and "no policy tool returned" in json.dumps(rejected["content"])
    assert r.outcome == "proposed" and len(queue.all()) == 1
    assert [c.is_error for c in r.tool_calls] == [True, False, False]


def test_wrong_claim_id_is_rejected(world, tmp_path):
    _, labels = world
    claim_id = labels["clean_walker_documented"]["claim_id"]
    other = labels["dup_exact"]["claim_id"]
    pay = {"action": "recommend_pay", "rationale": "Mobility assessment documents the need for the walker.",
           "evidence": [{"source": "claim", "ref": "attachment", "fact": "mobility limitation documented"}],
           "confidence": 0.8}
    api = ScriptedAPI(turn(tool("propose_action", {"claim_id": other, **pay}, 0)),
                      turn(tool("propose_action", {"claim_id": claim_id, **pay}, 1)))
    run, queue, _ = make_run(world, api, "clean_walker_documented", tmp_path)
    r = run.run()
    assert "you are triaging" in json.dumps(tool_results(api.requests[1])[0]["content"])
    assert r.outcome == "proposed" and queue.all()[0]["claim_id"] == claim_id


def test_nudge_then_system_proposal_when_the_model_never_proposes(world, tmp_path):
    api = ScriptedAPI(text_turn("I think it's fine."), text_turn("Still thinking."))
    run, queue, claim_id = make_run(world, api, "clean_cpap_high_ahi", tmp_path)
    r = run.run()
    second = api.requests[1]["messages"]
    assert [m["role"] for m in second] == ["user", "assistant", "user"]
    assert "fine" in json.dumps(second[1]) and second[2]["content"] == NUDGE
    assert r.outcome == "no_proposal" and len(api.requests) == 2
    stored = queue.all()[0]
    assert stored["proposed_by"] == "system" and stored["action"] == "need_more_info"
    assert stored["status"] == "approved"  # no person needed to route it back to the queue


def test_step_limit_files_a_system_proposal(world, tmp_path):
    _, labels = world
    cid = labels["freq_annual_cap"]["claim_id"]
    api = ScriptedAPI(*[turn(tool("get_claim", {"claim_id": cid}, i)) for i in range(3)])
    run, queue, _ = make_run(world, api, "freq_annual_cap", tmp_path, max_steps=3)
    r = run.run()
    assert r.outcome == "limit_steps" and r.steps == 3 and len(api.requests) == 3
    assert queue.all()[0]["proposed_by"] == "system"


def test_cost_limit_counts_policy_calls(world, tmp_path):
    _, labels = world
    api = ScriptedAPI(turn(tool("lookup_coverage", {"question": "Is CPAP covered for an AHI of 3?"})),
                      turn(tool("get_claim", {"claim_id": labels["mn_cpap_low_ahi"]["claim_id"]})))
    run, queue, _ = make_run(world, api, "mn_cpap_low_ahi", tmp_path, max_cost_usd=0.04)
    r = run.run()
    # one agent turn ($0.006) + one lookup ($0.04) crosses $0.04 after the first turn
    assert r.outcome == "limit_cost" and r.steps == 1 and r.policy_cost_usd == 0.04
    assert queue.all()[0]["proposed_by"] == "system"


def test_lookup_limit(world, tmp_path):
    q = {"question": "Is CPAP covered?"}
    api = ScriptedAPI(turn(*[tool("lookup_coverage", q, i) for i in range(4)]), text_turn(), text_turn())
    run, _, _ = make_run(world, api, "mn_cpap_low_ahi", tmp_path)
    run.run()
    results = tool_results(api.requests[1])
    assert [bool(x.get("is_error")) for x in results] == [False, False, False, True]


def test_refusal_files_a_system_proposal(world, tmp_path):
    api = ScriptedAPI(([], "refusal", None))
    run, queue, _ = make_run(world, api, "mn_cpap_low_ahi", tmp_path)
    r = run.run()
    assert r.outcome == "refused" and queue.all()[0]["proposed_by"] == "system"


def test_fatal_tool_error_stops_before_the_model_sees_it(world, tmp_path):
    api = ScriptedAPI(turn(tool("search_policy", {"query": "cpap"})), text_turn())
    run, queue, _ = make_run(world, api, "mn_cpap_low_ahi", tmp_path, policy=FakePolicy(fail=True))
    with pytest.raises(FatalToolError, match="index missing"):
        run.run()
    assert len(api.requests) == 1  # the error never went back to the model
    assert queue.all() == []  # nothing queued for a broken run
    log = json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert log["outcome"] == "error" and "index missing" in log["error"]


def test_tool_definitions_are_stable():
    # Prompt caching needs the same tools, in the same order, on every request.
    from claims_triage.agent import describe_tools

    a, b = describe_tools(), describe_tools()
    assert json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)
    propose = next(t for t in a if t["name"] == "propose_action")
    assert propose["input_schema"]["required"] == ["claim_id", "action", "rationale", "evidence", "confidence"]


@pytest.mark.parametrize("version,marker", [("triage-v1", "rather than reading everything"),
                                            ("triage-v2", "don't pick a side")])
def test_prompt_version_is_sent_and_logged(world, tmp_path, version, marker):
    api = ScriptedAPI(text_turn(), text_turn())
    run, _, _ = make_run(world, api, "dup_exact", tmp_path, prompt_version=version)
    r = run.run()
    first = api.requests[0]
    system = first["system"] if isinstance(first["system"], str) else " ".join(b["text"] for b in first["system"])
    assert marker in system and r.prompt_version == version
    assert json.loads((tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()[-1])["prompt_version"] == version


def test_unknown_prompt_version_is_refused(world, tmp_path):
    with pytest.raises(ValueError, match="unknown prompt version"):
        make_run(world, ScriptedAPI(), "dup_exact", tmp_path, prompt_version="triage-v9")


def test_v2_differs_from_v1_only_by_the_three_fixes():
    from claims_triage.agent import load_prompt
    v1, v2 = load_prompt("triage-v1"), load_prompt("triage-v2")
    import difflib
    diff = [d for d in difflib.ndiff(v1.splitlines(), v2.splitlines()) if d[:1] in "+-"]
    removed = [d[2:].strip() for d in diff if d.startswith("-")]
    assert removed == ["and dates rather than reading everything.",  # fix 2 rewrites this line
                       "example when no NCD decides the question and the local contractor's policy applies."]  # fix 3
    for added in ("without a service filter", "is missing documentation, not evidence", "don't pick a side"):
        assert added in v2 and added not in v1


def test_v2_is_the_default_prompt():
    from claims_triage.agent import PROMPT_VERSION
    assert PROMPT_VERSION == "triage-v2"


# ---------------------------------------------------------------- unopened-records check (heldout3 CLM-000212)


@pytest.fixture(scope="module")
def surgery_world(tmp_path_factory):
    d = tmp_path_factory.mktemp("agent3")
    generate(17, d / "claims.sqlite", d / "labels.jsonl", mix="heldout3")
    labels = {r["variant"]: r for r in map(json.loads, (d / "labels.jsonl").read_text(encoding="utf-8").splitlines())}
    conn = open_store(d / "claims.sqlite")
    yield conn, labels
    conn.close()


def surgery_case(surgery_world):
    conn, labels = surgery_world
    lab = labels["h3_acup_after_lumbar_surgery"]
    member = conn.execute("SELECT member_id FROM claims WHERE claim_id = ?", (lab["claim_id"],)).fetchone()[0]
    noted = conn.execute("SELECT a.claim_id FROM attachments a JOIN claims c USING (claim_id) "
                         "WHERE c.member_id = ? AND c.claim_id != ?", (member, lab["claim_id"])).fetchone()[0]
    return lab["claim_id"], member, noted


def propose(claim_id, action, i=0):
    return tool("propose_action", {"claim_id": claim_id, "action": action, "confidence": 0.8,
                                   "rationale": "The link between the pain and the surgery decides it.",
                                   "evidence": [{"source": "claim_history", "ref": "history", "fact": "lumbar surgery"}]},
                i)


def test_records_request_with_unopened_attachments_is_refused_once(surgery_world, tmp_path):
    claim_id, member, noted = surgery_case(surgery_world)
    api = ScriptedAPI(
        turn(tool("get_claim", {"claim_id": claim_id})),
        turn(tool("get_claim_history", {"member_id": member})),
        turn(propose(claim_id, "request_records", 0)),
        turn(tool("get_claim", {"claim_id": noted}, 1)),
        turn(propose(claim_id, "recommend_deny", 1)),
    )
    run, queue, _ = make_run(surgery_world, api, "h3_acup_after_lumbar_surgery", tmp_path)
    r = run.run()

    refused = tool_results(api.requests[3])[0]
    assert refused["is_error"] and noted in json.dumps(refused["content"]) and "progress_note" in json.dumps(refused)
    assert r.unopened_check == [noted]
    assert r.outcome == "proposed" and [p["action"] for p in queue.all()] == ["recommend_deny"]  # nothing queued first


def test_the_check_runs_once(surgery_world, tmp_path):
    claim_id, member, _noted = surgery_case(surgery_world)
    api = ScriptedAPI(
        turn(tool("get_claim_history", {"member_id": member})),
        turn(propose(claim_id, "request_records", 0)),
        turn(propose(claim_id, "request_records", 1)),
    )
    run, queue, _ = make_run(surgery_world, api, "h3_acup_after_lumbar_surgery", tmp_path)
    r = run.run()
    assert r.outcome == "proposed" and [p["action"] for p in queue.all()] == ["request_records"]


@pytest.mark.parametrize("action,history,open_noted", [
    ("recommend_deny", True, False),   # only records and need_more_info are checked
    ("request_records", True, True),   # every listed attachment was opened
    ("request_records", False, False),  # no history fetched, so nothing is listed
])
def test_the_check_does_not_fire(surgery_world, tmp_path, action, history, open_noted):
    claim_id, member, noted = surgery_case(surgery_world)
    turns = []
    if history:
        turns.append(turn(tool("get_claim_history", {"member_id": member})))
    if open_noted:
        turns.append(turn(tool("get_claim", {"claim_id": noted})))
    turns.append(turn(propose(claim_id, action)))
    api = ScriptedAPI(*turns)
    run, queue, _ = make_run(surgery_world, api, "h3_acup_after_lumbar_surgery", tmp_path)
    r = run.run()
    assert r.unopened_check is None and [p["action"] for p in queue.all()] == [action]


@pytest.mark.parametrize("model,fallback", [("claude-sonnet-5-5", True), ("claude-haiku-5-5", False)])
def test_other_models_get_their_prices_and_haiku_no_server_fallback(world, tmp_path, model, fallback):
    claim_id = world[1]["dup_exact"]["claim_id"]
    evidence = [{"source": "claim_history", "ref": "prior paid claim", "fact": "same service, date and provider, paid"}]
    api = ScriptedAPI(turn(tool("propose_action", {"claim_id": claim_id, "action": "recommend_deny",
                                                   "rationale": "Exact duplicate of a paid claim.",
                                                   "evidence": evidence, "confidence": 0.9})))
    run, _, _ = make_run(world, api, "dup_exact", tmp_path, model=model)
    r = run.run()
    first = api.requests[0]
    assert first["model"] == model and ("fallbacks" in first) is fallback
    p_in, p_out, _ = PRICES[model]
    assert r.outcome == "proposed" and r.agent_cost_usd == pytest.approx((1000 * p_in + 100 * p_out) / 1e6)
