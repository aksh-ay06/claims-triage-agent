"""HTTP API over the same pieces as the CLI: `uvicorn claims_triage.api:app`.

    GET  /health                          the claims store, queue counts, prompt version
    GET  /claims?status=pended            claim headers (the exceptions queue by default)
    GET  /claims/{claim_id}               one claim in full, as the agent's get_claim tool sees it
    POST /triage                          run the agent on one claim (paid: needs "confirm_paid": true)
    GET  /approvals?status=...            proposals (pending_approval by default)
    GET  /approvals/{proposal_id}         one proposal with its audit trail
    POST /approvals/{proposal_id}/approve a person approves; the executor applies it unless execute is false
    POST /approvals/{proposal_id}/reject  a person rejects with a note; optional paid rerun reads the note
    GET  /audit?claim_id=&proposal_id=    the append-only audit log

The approval gate is the same as the CLI's: the agent only proposes, a person approves, and only the
executor changes a claim. This is a demo for one user on localhost: no authentication, so the
reviewer name is whatever the caller sends. A real deployment would take the reviewer from a login.
"""

from __future__ import annotations

import os
from collections import Counter
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Callable, Iterator, Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field

from .agent import DEFAULT_MODEL, MAX_COST_USD, PROMPT_VERSION, PROMPT_VERSIONS, FatalToolError, TriageRun
from .approvals import ProposalQueue, ReviewError, queue_path
from .tools.base import ToolError, db_path, open_store
from .tools.claims import get_claim
from .tools.policy import PolicyUnavailable

# A run function takes the claim id, a read-only store connection, the queue, an optional rejection
# and a prompt version, and returns the run's result. Tests pass a fake; the server runs the agent.
RunFn = Callable[..., object]

ClaimStatus = Literal["pended", "paid", "denied", "voided", "records_requested", "siu_review",
                      "clinical_review", "examiner_review"]
ProposalStatusName = Literal["pending_approval", "approved", "rejected", "applied", "superseded"]


class TriageRequest(BaseModel):
    claim_id: str = Field(pattern=r"^CLM-\d{6}$")
    prompt_version: str | None = None
    confirm_paid: bool = Field(default=False, description="the run calls Claude; it must be confirmed")


class ApproveRequest(BaseModel):
    reviewer: str = Field(min_length=1, max_length=80)
    note: str | None = Field(default=None, max_length=2000)
    execute: bool = True


class RejectRequest(BaseModel):
    reviewer: str = Field(min_length=1, max_length=80)
    note: str = Field(min_length=1, max_length=2000)
    rerun: bool = False
    confirm_paid: bool = False


def run_summary(r) -> dict:
    """What the CLI prints for a run, as JSON. Never includes credentials: none are in a run."""
    d = asdict(r) if not isinstance(r, dict) else r
    return {
        "run_id": d["run_id"], "claim_id": d["claim_id"], "outcome": d["outcome"],
        "proposal": d.get("proposal"), "queued": d.get("queued"),
        "tool_calls": [{"name": c["name"], "input": c["input"], "error": c.get("error") if c.get("is_error") else None}
                       for c in d.get("tool_calls", [])],
        "steps": d.get("steps"), "model": d.get("served_by") or d.get("model"),
        "prompt_version": d.get("prompt_version"),
        "cost_usd": round(d.get("agent_cost_usd", 0.0) + d.get("policy_cost_usd", 0.0), 6),
        "latency_ms": d.get("latency_ms"), "error": d.get("error"),
    }


def create_app(claims_db: Path | None = None, queue_db: Path | None = None, run_fn: RunFn | None = None) -> FastAPI:
    """Build the app. Tests pass their own stores and a fake run_fn; the server uses TRIAGE_DB,
    TRIAGE_QUEUE and the real agent with Project 1 as the policy tool."""
    db = Path(claims_db or db_path())
    qpath = Path(queue_db or queue_path())
    state: dict = {}

    def default_run(claim_id, conn, queue, rejected, prompt_version):
        if "policy" not in state:  # Project 1's index is built once, on the first run
            from .tools.policy import ProjectOnePolicy

            state["policy"] = ProjectOnePolicy()
        return TriageRun(claim_id, conn=conn, policy_client=state["policy"], queue=queue, rejected=rejected,
                         prompt_version=prompt_version).run()

    run = run_fn or default_run

    @contextmanager
    def store() -> Iterator:
        if not db.exists():
            raise HTTPException(503, f"claims store {db} not found: run `triage data generate` first")
        conn = open_store(db)
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def queue() -> Iterator[ProposalQueue]:
        q = ProposalQueue(qpath)
        try:
            yield q
        finally:
            q.close()

    def do_triage(claim_id: str, rejected: dict | None, prompt_version: str | None) -> dict:
        if prompt_version and prompt_version not in PROMPT_VERSIONS:
            raise HTTPException(422, f"unknown prompt version {prompt_version!r}; one of {list(PROMPT_VERSIONS)}")
        with store() as conn, queue() as q:
            try:
                get_claim(conn, claim_id)
            except ToolError as e:
                raise HTTPException(404, str(e)) from e
            try:
                r = run(claim_id, conn, q, rejected, prompt_version)
            except PolicyUnavailable as e:
                raise HTTPException(503, f"policy tool unavailable: {e}") from e
            except FatalToolError as e:
                raise HTTPException(502, f"run stopped: {e}") from e
        return run_summary(r)

    def paid_required() -> HTTPException:
        return HTTPException(402, f"a triage run calls Claude several times (capped at ${MAX_COST_USD:.2f} a claim); "
                                  "send \"confirm_paid\": true to run it")

    app = FastAPI(title="Claims exception triage", version="0.1.0",
                  description="Propose-only agent behind a human approval gate. Synthetic data, no PHI.")

    @app.get("/health")
    def health() -> dict:
        with store() as conn:
            counts = dict(conn.execute("SELECT status, COUNT(*) FROM claims GROUP BY status").fetchall())
        with queue() as q:
            proposals = dict(Counter(p["status"] for p in q.all()))
        return {"status": "ok", "claims_db": str(db), "claims": counts, "proposals": proposals,
                "prompt_version": os.environ.get("TRIAGE_PROMPT", PROMPT_VERSION), "model": DEFAULT_MODEL,
                "policy_loaded": "policy" in state}

    @app.get("/claims")
    def list_claims(status: ClaimStatus = "pended",
                    limit: int = Query(50, ge=1, le=500)) -> list[dict]:
        with store() as conn:
            rows = conn.execute(
                "SELECT claim_id, member_id, claim_type, received_date, status, exception_codes, total_billed "
                "FROM claims WHERE status = ? ORDER BY claim_id LIMIT ?", (status, limit)).fetchall()
        return [dict(r) for r in rows]

    @app.get("/claims/{claim_id}")
    def claim(claim_id: str) -> dict:
        with store() as conn:
            try:
                return get_claim(conn, claim_id)
            except ToolError as e:
                raise HTTPException(404, str(e)) from e

    @app.post("/triage")
    def triage(req: TriageRequest) -> dict:
        if not req.confirm_paid:
            raise paid_required()
        return do_triage(req.claim_id, None, req.prompt_version)

    @app.get("/approvals")
    def approvals(status: ProposalStatusName = "pending_approval",
                  all: bool = False) -> list[dict]:
        with queue() as q:
            return q.all(None if all else status)

    @app.get("/approvals/{proposal_id}")
    def proposal(proposal_id: str) -> dict:
        with queue() as q:
            p = q.get(proposal_id)
            if p is None:
                raise HTTPException(404, f"no proposal {proposal_id}")
            return {**p, "audit": q.events(proposal_id=proposal_id)}

    @app.post("/approvals/{proposal_id}/approve")
    def approve(proposal_id: str, req: ApproveRequest) -> dict:
        with queue() as q:
            if q.get(proposal_id) is None:
                raise HTTPException(404, f"no proposal {proposal_id}")
            try:
                out = {"proposal": q.approve(proposal_id, req.reviewer, req.note)}
                if req.execute:
                    if not db.exists():
                        raise HTTPException(503, f"claims store {db} not found")
                    out["executed"] = q.execute(proposal_id, db)
            except ReviewError as e:
                raise HTTPException(409, str(e)) from e
            return out

    @app.post("/approvals/{proposal_id}/reject")
    def reject(proposal_id: str, req: RejectRequest) -> dict:
        if req.rerun and not req.confirm_paid:
            raise paid_required()
        with queue() as q:
            if q.get(proposal_id) is None:
                raise HTTPException(404, f"no proposal {proposal_id}")
            try:
                p = q.reject(proposal_id, req.reviewer, req.note)
            except ReviewError as e:
                raise HTTPException(409, str(e)) from e
        out = {"proposal": p}
        if req.rerun:
            out["rerun"] = do_triage(p["claim_id"], {"action": p["action"], "note": p["note"]}, None)
        return out

    @app.get("/audit")
    def audit(claim_id: str | None = None, proposal_id: str | None = None) -> list[dict]:
        with queue() as q:
            return q.events(claim_id, proposal_id)

    return app


app = create_app()
