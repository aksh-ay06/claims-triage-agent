"""Proposal queue, human review, the executor, and the audit trail.

The gate is in code, not in the prompt:
- The agent can only add proposals (propose_action -> ProposalQueue.add). It has no tool that
  approves, rejects or executes, so nothing it reads or writes can change a claim.
- A consequential proposal (pay, deny, records request, SIU referral) starts as pending_approval and
  only a person, through `triage approvals approve`, can move it to approved. Any other action is
  approved by rule when queued.
- The executor applies approved proposals only, and only to a claim that is still pended; the first
  one applied wins and any other open proposal for that claim becomes superseded. It is the only code
  that writes to the claims store.
- Every step (proposed, approved, rejected, applied, superseded) is an append-only audit event.

The queue is its own SQLite file, separate from the claims store.
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .data.store import connect_rw, dumps
from .schemas import Action, Proposal, ProposalStatus, needs_approval

DEFAULT_QUEUE = Path("data/approvals.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    claim_id    TEXT NOT NULL,
    action      TEXT NOT NULL,
    status      TEXT NOT NULL,     -- pending_approval | approved | rejected | applied | superseded
    proposed_by TEXT NOT NULL,     -- agent | system (a run that hit a limit)
    rationale   TEXT NOT NULL,
    evidence    TEXT NOT NULL,     -- JSON list
    confidence  REAL NOT NULL,
    created_at  TEXT NOT NULL,
    decided_by  TEXT,
    decided_at  TEXT,
    note        TEXT
);
CREATE TABLE IF NOT EXISTS audit_events (
    event_id    INTEGER PRIMARY KEY AUTOINCREMENT,
    ts          TEXT NOT NULL,
    proposal_id TEXT NOT NULL,
    claim_id    TEXT NOT NULL,
    event       TEXT NOT NULL,     -- proposed | approved | rejected | applied | superseded
    actor       TEXT NOT NULL,     -- agent | system | rule | executor | the reviewer's name
    detail      TEXT NOT NULL      -- JSON
);
CREATE TRIGGER IF NOT EXISTS audit_no_update BEFORE UPDATE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS audit_no_delete BEFORE DELETE ON audit_events
BEGIN SELECT RAISE(ABORT, 'audit events are append-only'); END;
"""

# What the executor does to the claim for each action. A records request is recorded, never sent.
CLAIM_STATUS = {
    Action.RECOMMEND_PAY: "paid",
    Action.RECOMMEND_DENY: "denied",
    Action.REQUEST_RECORDS: "records_requested",
    Action.REFER_TO_SIU: "siu_review",
    Action.ROUTE_TO_CLINICAL_REVIEW: "clinical_review",
    Action.NEED_MORE_INFO: "examiner_review",
}


class ReviewError(Exception):
    """A review or execution step that isn't allowed in the proposal's current state."""


def queue_path() -> Path:
    return Path(os.environ.get("TRIAGE_QUEUE", DEFAULT_QUEUE))


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class ProposalQueue:
    def __init__(self, path: Path | str | None = None):
        """path=':memory:' gives a throwaway queue (tests, evals: evals never execute anything)."""
        path = path if path is not None else queue_path()
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path))
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)

    # ------------------------------------------------------------ agent side

    def add(self, proposal: Proposal, run_id: str, proposed_by: str = "agent") -> dict:
        consequential = needs_approval(proposal.action)
        status = ProposalStatus.PENDING_APPROVAL if consequential else ProposalStatus.APPROVED
        row = {
            "proposal_id": "P-" + uuid.uuid4().hex[:10],
            "run_id": run_id,
            "claim_id": proposal.claim_id,
            "action": proposal.action.value,
            "status": status.value,
            "proposed_by": proposed_by,
            "rationale": proposal.rationale,
            "evidence": dumps([e.model_dump() for e in proposal.evidence]),
            "confidence": proposal.confidence,
            "created_at": now(),
            "decided_by": None if consequential else "rule: no approval needed",
            "decided_at": None if consequential else now(),
            "note": None,
        }
        with self.conn:
            self.conn.execute(f"INSERT INTO proposals VALUES ({', '.join(':' + k for k in row)})", row)
            self._event(row["proposal_id"], row["claim_id"], "proposed", proposed_by,
                        {"action": row["action"], "run_id": run_id, "confidence": row["confidence"]})
            if not consequential:
                self._event(row["proposal_id"], row["claim_id"], "approved", "rule", {"reason": "no approval needed"})
        return {"proposal_id": row["proposal_id"], "status": row["status"],
                "needs_human_approval": consequential}

    # ------------------------------------------------------------ reviewer side

    def approve(self, proposal_id: str, reviewer: str, note: str | None = None) -> dict:
        p = self._require(proposal_id)
        if p["status"] != ProposalStatus.PENDING_APPROVAL.value:
            raise ReviewError(f"{proposal_id} is {p['status']}; only pending_approval proposals can be approved")
        self._decide(p, ProposalStatus.APPROVED, reviewer, note)
        return self.get(proposal_id)

    def reject(self, proposal_id: str, reviewer: str, note: str) -> dict:
        p = self._require(proposal_id)
        if not (note or "").strip():
            raise ReviewError("a rejection needs a note saying what is wrong; a rerun of the agent will read it")
        if p["status"] not in (ProposalStatus.PENDING_APPROVAL.value, ProposalStatus.APPROVED.value):
            raise ReviewError(f"{proposal_id} is {p['status']}; it can't be rejected now")
        self._decide(p, ProposalStatus.REJECTED, reviewer, note)
        return self.get(proposal_id)

    def _decide(self, p: dict, status: ProposalStatus, reviewer: str, note: str | None) -> None:
        reviewer = (reviewer or "").strip()
        if not reviewer:
            raise ReviewError("say who is deciding (--reviewer)")
        with self.conn:
            # The WHERE on status makes a concurrent second decision a no-op instead of an overwrite.
            cur = self.conn.execute(
                "UPDATE proposals SET status = ?, decided_by = ?, decided_at = ?, note = ? "
                "WHERE proposal_id = ? AND status = ?",
                (status.value, reviewer, now(), note, p["proposal_id"], p["status"]))
            if cur.rowcount != 1:
                raise ReviewError(f"{p['proposal_id']} changed while you were deciding; show it again")
            self._event(p["proposal_id"], p["claim_id"], status.value, reviewer, {"note": note})

    # ------------------------------------------------------------ executor

    def execute(self, proposal_id: str, claims_db: Path) -> dict:
        """Apply one approved proposal to the claims store."""
        p = self._require(proposal_id)
        if p["status"] != ProposalStatus.APPROVED.value:
            raise ReviewError(f"{proposal_id} is {p['status']}; only approved proposals are executed")
        action = Action(p["action"])
        new_status = CLAIM_STATUS[action]
        claims = connect_rw(claims_db)
        try:
            row = claims.execute("SELECT status, billing_npi FROM claims WHERE claim_id = ?", (p["claim_id"],)).fetchone()
            if row is None:
                raise ReviewError(f"claim {p['claim_id']} is not in {claims_db}")
            if row[0] != "pended":
                raise ReviewError(f"claim {p['claim_id']} is {row[0]}, not pended; supersede or reject {proposal_id}")
            detail = {"action": action.value, "claim_status": {"from": "pended", "to": new_status}}
            if action is Action.REQUEST_RECORDS:
                detail["outbound"] = {"to_npi": row[1], "sent": False,
                                      "what": "records request (synthetic: recorded, never sent)"}
            with claims:
                cur = claims.execute("UPDATE claims SET status = ? WHERE claim_id = ? AND status = 'pended'",
                                     (new_status, p["claim_id"]))
                if cur.rowcount != 1:
                    raise ReviewError(f"claim {p['claim_id']} changed during execution; nothing applied")
        finally:
            claims.close()
        with self.conn:
            self.conn.execute("UPDATE proposals SET status = ? WHERE proposal_id = ?",
                              (ProposalStatus.APPLIED.value, proposal_id))
            self._event(proposal_id, p["claim_id"], "applied", "executor", detail)
            others = self.conn.execute(
                "SELECT proposal_id FROM proposals WHERE claim_id = ? AND proposal_id != ? AND status IN (?, ?)",
                (p["claim_id"], proposal_id, ProposalStatus.PENDING_APPROVAL.value, ProposalStatus.APPROVED.value),
            ).fetchall()
            for (other,) in others:
                self.conn.execute("UPDATE proposals SET status = ? WHERE proposal_id = ?",
                                  (ProposalStatus.SUPERSEDED.value, other))
                self._event(other, p["claim_id"], "superseded", "executor", {"by": proposal_id})
        return {"proposal_id": proposal_id, **detail, "superseded": [o[0] for o in others]}

    def execute_approved(self, claims_db: Path) -> list[dict]:
        """Apply every approved proposal, oldest first. A proposal that can't apply is left as it is."""
        done = []
        ids = [r[0] for r in self.conn.execute(
            "SELECT proposal_id FROM proposals WHERE status = ? ORDER BY created_at, proposal_id",
            (ProposalStatus.APPROVED.value,))]
        for pid in ids:
            if self.get(pid)["status"] != ProposalStatus.APPROVED.value:
                continue  # superseded by one applied earlier in this pass
            try:
                done.append(self.execute(pid, claims_db))
            except ReviewError as e:
                done.append({"proposal_id": pid, "skipped": str(e)})
        return done

    # ------------------------------------------------------------ reading

    def get(self, proposal_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        if r is None:
            return None
        d = dict(r)
        d["evidence"] = json.loads(d["evidence"])
        return d

    def all(self, status: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM proposals", []
        if status:
            sql += " WHERE status = ?"
            args.append(status)
        return [dict(r) for r in self.conn.execute(sql + " ORDER BY created_at, proposal_id", args)]

    def events(self, claim_id: str | None = None, proposal_id: str | None = None) -> list[dict]:
        sql, args = "SELECT * FROM audit_events WHERE 1 = 1", []
        if claim_id:
            sql += " AND claim_id = ?"
            args.append(claim_id)
        if proposal_id:
            sql += " AND proposal_id = ?"
            args.append(proposal_id)
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in self.conn.execute(sql + " ORDER BY event_id", args)]

    def _require(self, proposal_id: str) -> dict:
        p = self.get(proposal_id)
        if p is None:
            raise ReviewError(f"no proposal {proposal_id}")
        return p

    def _event(self, proposal_id: str, claim_id: str, event: str, actor: str, detail: dict) -> None:
        self.conn.execute("INSERT INTO audit_events (ts, proposal_id, claim_id, event, actor, detail) "
                          "VALUES (?, ?, ?, ?, ?, ?)", (now(), proposal_id, claim_id, event, actor, dumps(detail)))

    def close(self) -> None:
        self.conn.close()
