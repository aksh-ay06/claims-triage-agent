import pytest

from claims_triage.cli import build_parser
from claims_triage.schemas import CONSEQUENTIAL, Action, needs_approval


def test_consequential_actions_need_approval():
    assert needs_approval(Action.RECOMMEND_PAY)
    assert needs_approval(Action.RECOMMEND_DENY)
    assert needs_approval(Action.REQUEST_RECORDS)
    assert needs_approval(Action.REFER_TO_SIU)
    assert not needs_approval(Action.ROUTE_TO_CLINICAL_REVIEW)
    assert not needs_approval(Action.NEED_MORE_INFO)
    assert len(CONSEQUENTIAL) == 4


def test_cli_parses_planned_commands():
    p = build_parser()
    assert p.parse_args(["data", "generate", "--seed", "3"]).seed == 3
    assert p.parse_args(["run", "CLM-000123"]).claim_id == "CLM-000123"
    assert p.parse_args(["approvals", "reject", "P-1", "--note", "x"]).note == "x"
    with pytest.raises(SystemExit):
        p.parse_args(["approvals", "reject", "P-1"])  # a rejection needs a note
