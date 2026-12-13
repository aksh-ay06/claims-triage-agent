"""Policy tools over Project 1 in-process, with its real index and a fake Anthropic client: no API
calls. Skipped when the policy extra or Project 1's chunks are missing. Loading the index takes
~35 s (torch and the embedding model)."""

import json
from types import SimpleNamespace

import pytest

from claims_triage.tools.policy import ProjectOnePolicy, lookup_coverage, search_policy

p1 = pytest.importorskip("coverage_assistant", reason="policy extra not installed")
from coverage_assistant.cli import CHUNKS  # noqa: E402
from coverage_assistant.schemas import Answer, Citation  # noqa: E402

pytestmark_p1 = pytest.mark.skipif(not CHUNKS.exists(), reason="Project 1 chunks not built")

ACUP_RULES = "NCD-30.3.3#indications_limitations-0"
ACUP_QUOTE = "No more than 20 acupuncture treatments may be administered annually"


class FakeAnthropic:
    """Mimics client.beta.messages.parse (as in Project 1's tests): scripted answers, records calls."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls = []
        self.beta = SimpleNamespace(messages=SimpleNamespace(parse=self._parse))

    def _parse(self, **kw):
        self.calls.append(kw)
        return SimpleNamespace(parsed_output=self.answers.pop(0), stop_reason="end_turn",
                               usage=SimpleNamespace(input_tokens=3000, output_tokens=300),
                               model=kw["model"], _request_id="req_test")


@pytest.fixture(scope="module")
def retriever_state():
    # Build the default (hybrid) index once; each test gets a ProjectOnePolicy sharing it.
    base = ProjectOnePolicy()
    base._load()
    return base._state


def policy_with(state, client, tmp_path):
    p = ProjectOnePolicy(client=client, model="claude-opus-5-5", log_path=tmp_path / "policy.jsonl")
    p._state = state
    return p


@pytestmark_p1
def test_search_finds_the_ncd(retriever_state, tmp_path):
    p = policy_with(retriever_state, None, tmp_path)
    out = search_policy(p, "acupuncture chronic low back pain visits", k=5)
    assert "30.3.3" in [r["ncd_id"] for r in out["results"]]
    out = search_policy(p, "bathtub seats", k=5)
    assert "280.1" in [r["ncd_id"] for r in out["results"]]
    json.dumps(out)


@pytestmark_p1
def test_lookup_returns_a_verified_cited_answer(retriever_state, tmp_path):
    good = Answer(supported=True, answer="Up to 20 treatments a year.", conditions=["chronic low back pain"],
                  citations=[Citation(chunk_id=ACUP_RULES, quote=ACUP_QUOTE)])
    client = FakeAnthropic(good)
    out = lookup_coverage(policy_with(retriever_state, client, tmp_path),
                          "How many acupuncture treatments for chronic low back pain are covered per year?")
    assert out["supported"] and out["check"] == {"attempts": 1, "downgraded": False, "refused": False}
    assert out["citations"][0]["ncd_id"] == "30.3.3" and out["citations"][0]["quote"] == ACUP_QUOTE
    assert "30.3.3" in out["context_ncd_ids"]
    assert out["cost"]["cost_usd"] == round((3000 * 4 + 300 * 20) / 1e6, 6)
    assert len(client.calls) == 1
    assert (tmp_path / "policy.jsonl").exists()  # Project 1's request log, written to this project's logs
    json.dumps(out)


@pytestmark_p1
def test_lookup_downgrades_an_unverifiable_answer(retriever_state, tmp_path):
    made_up = Answer(supported=True, answer="Unlimited visits.",
                     citations=[Citation(chunk_id=ACUP_RULES, quote="unlimited acupuncture visits are covered")])
    client = FakeAnthropic(made_up, made_up)  # fails the check, then fails the retry
    out = lookup_coverage(policy_with(retriever_state, client, tmp_path),
                          "How many acupuncture treatments for chronic low back pain are covered per year?")
    assert not out["supported"] and out["check"]["downgraded"] and out["check"]["attempts"] == 2
    assert out["citations"] == []


class GatewayAnthropic(FakeAnthropic):
    """Through the LLM gateway: with_raw_response.parse also returns the gateway's headers."""

    def __init__(self, *answers, headers):
        super().__init__(*answers)
        parse = self._parse
        self.beta.messages.with_raw_response = SimpleNamespace(
            parse=lambda **kw: SimpleNamespace(parse=lambda: parse(**kw), headers=headers))


@pytestmark_p1
def test_lookup_reports_the_gateway_cost_of_a_cached_answer(retriever_state, tmp_path):
    good = Answer(supported=True, answer="Up to 20 treatments a year.", conditions=["chronic low back pain"],
                  citations=[Citation(chunk_id=ACUP_RULES, quote=ACUP_QUOTE)])
    client = GatewayAnthropic(good, headers={"x-gateway-cost-usd": "0", "x-gateway-cache": "exact"})
    out = lookup_coverage(policy_with(retriever_state, client, tmp_path),
                          "How many acupuncture treatments for chronic low back pain are covered per year?")
    assert out["cost"]["cost_usd"] == 0.0  # the run's policy_cost_usd adds this up
    assert out["cost"]["cost_source"] == "gateway" and out["cost"]["gateway_cache"] == ["exact"]

