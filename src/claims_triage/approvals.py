"""Proposal queue. The agent's only write path ends here.

Built so far: adding a proposal. A consequential action is stored as pending_approval; any other
action is stored as approved by rule (no person needed), for the executor to apply.
Not built yet: list/approve/reject for a reviewer, the plain-code executor, and its audit log.

The queue is its own SQLite file, separate from the read-only claims store.
"""

from __future__ import annotations

import os
import sqlite3
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .data.store import dumps
from .schemas import Proposal, ProposalStatus, needs_approval

DEFAULT_QUEUE = Path("data/approvals.sqlite")

SCHEMA = """
CREATE TABLE IF NOT EXISTS proposals (
    proposal_id TEXT PRIMARY KEY,
    run_id      TEXT NOT NULL,
    claim_id    TEXT NOT NULL,
    action      TEXT NOT NULL,
    status      TEXT NOT NULL,     -- pending_approval | approved | rejected | applied
    proposed_by TEXT NOT NULL,     -- agent | system (a run that hit a limit)
    rationale   TEXT NOT NULL,
    evidence    TEXT NOT NULL,     -- JSON list
    confidence  REAL NOT NULL,
    created_at  TEXT NOT NULL,
    decided_by  TEXT,
    decided_at  TEXT,
    note        TEXT
);
"""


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
        return {"proposal_id": row["proposal_id"], "status": row["status"],
                "needs_human_approval": consequential}

    def get(self, proposal_id: str) -> dict | None:
        r = self.conn.execute("SELECT * FROM proposals WHERE proposal_id = ?", (proposal_id,)).fetchone()
        return dict(r) if r else None

    def all(self) -> list[dict]:
        return [dict(r) for r in self.conn.execute("SELECT * FROM proposals ORDER BY created_at, proposal_id")]

    def close(self) -> None:
        self.conn.close()
