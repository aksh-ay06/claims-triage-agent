"""Data shapes shared by the tools, the approval queue and the evals."""

from __future__ import annotations

from enum import Enum
from typing import Literal

from pydantic import BaseModel, Field


class Action(str, Enum):
    """The fixed list of actions the agent may propose. It never executes any of them."""

    RECOMMEND_PAY = "recommend_pay"
    RECOMMEND_DENY = "recommend_deny"
    REQUEST_RECORDS = "request_records"
    REFER_TO_SIU = "refer_to_siu"
    ROUTE_TO_CLINICAL_REVIEW = "route_to_clinical_review"
    NEED_MORE_INFO = "need_more_info"


# Actions that only take effect after a person approves them.
CONSEQUENTIAL = frozenset(
    {Action.RECOMMEND_PAY, Action.RECOMMEND_DENY, Action.REQUEST_RECORDS, Action.REFER_TO_SIU}
)


class ProposalStatus(str, Enum):
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"  # the executor carried it out
    SUPERSEDED = "superseded"  # another proposal for the same claim was applied first


class Evidence(BaseModel):
    source: Literal["claim", "claim_history", "provider", "policy"] = Field(description="Where the fact comes from.")
    ref: str = Field(description="Record ID or citation, e.g. 'CLM-000123 line 2' or 'NCD 240.4 §B'.")
    fact: str


class Proposal(BaseModel):
    claim_id: str
    action: Action
    rationale: str
    evidence: list[Evidence] = Field(default_factory=list)
    confidence: float = Field(ge=0.0, le=1.0)


def needs_approval(action: Action) -> bool:
    return action in CONSEQUENTIAL
