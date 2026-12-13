"""propose_action: the agent's only write path. It checks the proposal and queues it; it executes nothing."""

from __future__ import annotations

import re

from ..schemas import Action, Evidence, Proposal
from .base import ToolError

NCD_ID = re.compile(r"\b\d{2,3}(?:\.\d+)+\b")


def check_proposal(expected_claim_id: str, claim_id: str, action: Action, rationale: str,
                   evidence: list[Evidence], confidence: float, retrieved_ncds: set[str]) -> Proposal:
    """Validate a proposal against the run it came from. Raises ToolError with a fixable message."""
    if claim_id != expected_claim_id:
        raise ToolError(f"you are triaging {expected_claim_id}; propose an action for that claim only")
    if len(rationale.strip()) < 20:
        raise ToolError("rationale is too short; say why this action fits, in a sentence or two")
    if not 0.0 <= confidence <= 1.0:
        raise ToolError("confidence must be between 0 and 1")
    if action is not Action.NEED_MORE_INFO and not evidence:
        raise ToolError(f"{action.value} needs at least one evidence item from the records or the policy")
    for e in evidence:
        if e.source != "policy":
            continue
        cited = set(NCD_ID.findall(e.ref))
        if not cited:
            raise ToolError(f"policy evidence ref {e.ref!r} names no NCD; use the form 'NCD 240.4' or a chunk_id")
        unseen = cited - retrieved_ncds
        if unseen:
            seen = ", ".join(sorted(retrieved_ncds)) or "none yet"
            raise ToolError(f"policy evidence cites NCD {', '.join(sorted(unseen))}, which no policy tool returned "
                            f"in this run (returned so far: {seen}); look it up or drop it")
    return Proposal(claim_id=claim_id, action=action, rationale=rationale.strip(), evidence=evidence,
                    confidence=confidence)
