"""Policy tools: Medicare national coverage (NCDs) through Project 1, coverage-policy-assistant.

Two tools:
- search_policy: Project 1's retriever only. Local and free.
- lookup_coverage: Project 1's full answer pipeline (retrieval, rules expansion, Claude with
  structured output, verbatim citation check, one retry, downgrade). One paid Claude call.

Both go through the PolicyClient interface. ProjectOnePolicy imports Project 1 in-process (see
DECISIONS.md); an HTTP adapter for its /ask and /search could implement the same interface.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Protocol

from .base import ToolError

MAX_QUESTION_CHARS = 500
POLICY_LOG = Path("logs/policy-requests.jsonl")


class PolicyClient(Protocol):
    def search(self, query: str, k: int) -> list[dict]: ...

    def ask(self, question: str) -> dict: ...


class PolicyUnavailable(RuntimeError):
    """Project 1 isn't installed or its index isn't built. Not something the model can fix."""


class ProjectOnePolicy:
    """Project 1 in-process. The index is built on first use (a few seconds with cached embeddings)."""

    def __init__(self, retriever: str | None = None, k: int = 5, chunks_path: Path | None = None,
                 client=None, model: str | None = None, log_path: Path | None = POLICY_LOG):
        self.retriever_name = retriever or os.environ.get("POLICY_RETRIEVER", "hybrid")  # Project 1's default
        self.k = k
        self.chunks_path = chunks_path or (Path(os.environ["POLICY_CHUNKS"]) if "POLICY_CHUNKS" in os.environ else None)
        self.client = client  # None: Project 1 builds an Anthropic client from the environment
        self.model = model
        self.log_path = log_path
        self._state: dict | None = None

    def _load(self) -> dict:
        if self._state is not None:
            return self._state
        try:
            from coverage_assistant.chunking import read_chunks
            from coverage_assistant.cli import CHUNKS
            from coverage_assistant.context import rules_index
            from coverage_assistant.retrieval import build_retriever
        except ImportError as e:
            raise PolicyUnavailable("Project 1 is not installed: run `uv sync --extra policy`") from e
        path = self.chunks_path or CHUNKS
        if not path.exists():
            raise PolicyUnavailable(f"{path} not found: run `coverage ingest` and `coverage chunk` in Project 1")
        chunks = read_chunks(path)
        self._state = {
            "retriever": build_retriever(self.retriever_name, chunks, cache_dir=path.parent),
            "rules": rules_index(chunks),
        }
        return self._state

    def search(self, query: str, k: int) -> list[dict]:
        hits = self._load()["retriever"].search(query, k)
        return [{
            "chunk_id": h.chunk.chunk_id,
            "ncd_id": h.chunk.ncd_id,
            "title": h.chunk.title,
            "section": h.chunk.section,
            "effective_date": h.chunk.effective_date,
            "score": round(h.score, 4),
            "text": h.chunk.text,
        } for h in hits]

    def ask(self, question: str) -> dict:
        from coverage_assistant.answer import answer_question
        from coverage_assistant.context import build_context

        state = self._load()
        hits = build_context(state["retriever"], question, self.k, "rules", state["rules"])
        r = answer_question(question, hits, client=self.client, model=self.model, log_path=self.log_path)
        by_id = {h.chunk.chunk_id: h.chunk for h in hits}
        return {
            "supported": r.answer.supported,
            "answer": r.answer.answer,
            "conditions": r.answer.conditions,
            "citations": [{
                "chunk_id": c.chunk_id,
                "ncd_id": by_id[c.chunk_id].ncd_id if c.chunk_id in by_id else None,
                "title": by_id[c.chunk_id].title if c.chunk_id in by_id else None,
                "section": by_id[c.chunk_id].section if c.chunk_id in by_id else None,
                "quote": c.quote,
            } for c in r.answer.citations],
            "context_ncd_ids": sorted({h.chunk.ncd_id for h in hits}),
            "check": {"attempts": r.attempts, "downgraded": r.downgraded, "refused": r.refused},
            "cost": {"model": r.served_by or r.model, "cost_usd": r.cost_usd, "latency_ms": r.latency_ms,
                     "input_tokens": r.input_tokens, "output_tokens": r.output_tokens,
                     "request_id": r.request_id,
                     # "gateway": billed by the LLM gateway (a cached answer is $0); "usage": from tokens
                     "cost_source": getattr(r, "cost_source", "usage"),
                     "gateway_cache": getattr(r, "gateway_cache", [])},
        }


def _question(text: str, what: str) -> str:
    text = (text or "").strip()
    if not text:
        raise ToolError(f"{what} is empty")
    if len(text) > MAX_QUESTION_CHARS:
        raise ToolError(f"{what} is {len(text)} characters; keep it under {MAX_QUESTION_CHARS}, one coverage question")
    return text


def lookup_coverage(policy: PolicyClient, question: str) -> dict:
    """Ask a Medicare national coverage question and get a cited answer from the NCDs. Every quote is
    checked word for word against the policy text. supported=false means the NCDs don't answer it
    (no national policy, or the excerpts don't cover it): don't fill the gap yourself. Ask about the
    service and the clinical facts, never paste claim notes into the question.

    Args:
        question: One coverage question in plain words, e.g. "Is CPAP covered for OSA with an AHI of 8
            and no symptoms?" or "How many acupuncture visits for chronic low back pain are covered per year?"
    """
    return policy.ask(_question(question, "question"))


def search_policy(policy: PolicyClient, query: str, k: int = 5) -> dict:
    """Search the NCD text and return the best-matching excerpts, without an answer. Free; use it to
    read a policy's exact wording or to find which NCD applies.

    Args:
        query: Words to search for, e.g. "bathtub seats DME" or "lumbar artificial disc replacement".
        k: Number of excerpts, 1 to 10.
    """
    if not 1 <= k <= 10:
        raise ToolError(f"k={k}; use 1 to 10")
    return {"query": query, "results": policy.search(_question(query, "query"), k)}
