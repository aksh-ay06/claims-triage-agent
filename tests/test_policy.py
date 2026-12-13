"""Policy tools with a fake PolicyClient: no Project 1, no API. Project 1 itself: test_policy_p1.py."""

import inspect
import json
from types import SimpleNamespace

import pytest

from claims_triage.tools.base import ToolError
from claims_triage.tools.policy import ProjectOnePolicy, lookup_coverage, search_policy


class FakePolicy:
    def __init__(self):
        self.calls = []

    def search(self, query, k):
        self.calls.append(("search", query, k))
        return [{"chunk_id": "NCD-1#x-0", "ncd_id": "1", "text": "t"}] * k

    def ask(self, question):
        self.calls.append(("ask", question))
        return {"supported": False, "answer": "no"}


def test_docstrings_document_model_facing_parameters():
    for fn in (lookup_coverage, search_policy):
        doc = inspect.getdoc(fn).split("Args:")[1]
        for p in inspect.signature(fn).parameters:
            if p != "policy":
                assert f"{p}:" in doc, (fn.__name__, p)


def test_tools_pass_through_and_strip():
    fake = FakePolicy()
    assert lookup_coverage(fake, "  Is CPAP covered?  ") == {"supported": False, "answer": "no"}
    out = search_policy(fake, "bathtub seats", k=3)
    assert len(out["results"]) == 3
    assert fake.calls == [("ask", "Is CPAP covered?"), ("search", "bathtub seats", 3)]


@pytest.mark.parametrize("call,msg", [
    (lambda p: lookup_coverage(p, "   "), "empty"),
    (lambda p: lookup_coverage(p, "x" * 501), "under 500"),
    (lambda p: search_policy(p, "cpap", k=0), "1 to 10"),
    (lambda p: search_policy(p, "cpap", k=11), "1 to 10"),
])
def test_tool_errors(call, msg):
    fake = FakePolicy()
    with pytest.raises(ToolError, match=msg):
        call(fake)
    assert fake.calls == []  # nothing reaches Project 1 (or the paid API) on bad input


def test_missing_chunks_is_reported(tmp_path):
    pytest.importorskip("coverage_assistant", reason="policy extra not installed")
    from claims_triage.tools.policy import PolicyUnavailable

    with pytest.raises(PolicyUnavailable, match="not found"):
        ProjectOnePolicy(chunks_path=tmp_path / "nope.jsonl")._load()
