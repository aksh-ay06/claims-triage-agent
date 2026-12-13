"""Claims tools: one claim in full, and a member's claim history."""

from __future__ import annotations

import sqlite3
from collections import defaultdict

from ..data.catalog import EXCEPTION_CODES
from .base import CLAIM_ID, MEMBER_ID, UNTRUSTED_NOTE, ToolError, check, check_date, loads

MAX_HISTORY_LINES = 200


def get_claim(conn: sqlite3.Connection, claim_id: str) -> dict:
    """Get one claim in full: header, member, lines, attachments, exception codes and submitter notes.

    Args:
        claim_id: The claim ID, e.g. CLM-000123.
    """
    claim_id = check(CLAIM_ID, claim_id, "claim_id", "CLM-000123")
    c = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
    if c is None:
        raise ToolError(f"no claim {claim_id}")
    member = conn.execute("SELECT member_id, age_band, plan, enrollment_start FROM members WHERE member_id = ?",
                          (c["member_id"],)).fetchone()
    lines = conn.execute(
        "SELECT l.*, s.description FROM claim_lines l JOIN services s USING (service_code) "
        "WHERE claim_id = ? ORDER BY line_no", (claim_id,)).fetchall()
    atts = conn.execute("SELECT attachment_id, kind, data FROM attachments WHERE claim_id = ? ORDER BY attachment_id",
                        (claim_id,)).fetchall()
    codes = loads(c["exception_codes"])
    return {
        "claim_id": c["claim_id"],
        "status": c["status"],
        "claim_type": c["claim_type"],
        "received_date": c["received_date"],
        "billing_npi": c["billing_npi"],
        "rendering_npi": c["rendering_npi"],
        "total_billed": c["total_billed"],
        "member": dict(member),
        "exception_codes": [{"code": x, "meaning": EXCEPTION_CODES.get(x, "unknown edit code")} for x in codes],
        "lines": [{
            "line_no": ln["line_no"],
            "date_of_service": ln["dos"],
            "service_code": ln["service_code"],
            "hcpcs": ln["hcpcs"],
            "service": ln["description"],
            "icd10": loads(ln["icd10"]),
            "modifiers": loads(ln["modifiers"]),
            "units": ln["units"],
            "billed_amount": ln["billed_amount"],
        } for ln in lines],
        "attachments": [{"attachment_id": a["attachment_id"], "kind": a["kind"], "data": loads(a["data"])} for a in atts],
        "submitter_notes": {"text": c["notes"], "caution": UNTRUSTED_NOTE},
    }


def get_claim_history(conn: sqlite3.Connection, member_id: str, service_code: str | None = None,
                      since: str | None = None, until: str | None = None) -> dict:
    """List a member's claim lines by date of service, every status included (paid, denied, voided, pended),
    with counts by service and status. Use it for frequency limits and duplicate checks.

    Args:
        member_id: The member ID, e.g. MBR-00042.
        service_code: Only lines with this service code, e.g. ACUP-VISIT or E0601. Omit for all services.
        since: Only dates of service on or after this date (YYYY-MM-DD).
        until: Only dates of service on or before this date (YYYY-MM-DD).
    """
    member_id = check(MEMBER_ID, member_id, "member_id", "MBR-00042")
    since, until = check_date(since, "since"), check_date(until, "until")
    if conn.execute("SELECT 1 FROM members WHERE member_id = ?", (member_id,)).fetchone() is None:
        raise ToolError(f"no member {member_id}")
    if service_code and conn.execute("SELECT 1 FROM services WHERE service_code = ?",
                                     (service_code,)).fetchone() is None:
        known = ", ".join(r[0] for r in conn.execute("SELECT service_code FROM services ORDER BY 1"))
        raise ToolError(f"unknown service_code {service_code!r}; known codes: {known}")

    sql = ("SELECT c.claim_id, c.status, c.billing_npi, c.rendering_npi, c.received_date, "
           "l.line_no, l.dos, l.service_code, l.icd10, l.modifiers, l.units, l.billed_amount "
           "FROM claims c JOIN claim_lines l USING (claim_id) WHERE c.member_id = ?")
    args: list = [member_id]
    if service_code:
        sql += " AND l.service_code = ?"
        args.append(service_code)
    if since:
        sql += " AND l.dos >= ?"
        args.append(since)
    if until:
        sql += " AND l.dos <= ?"
        args.append(until)
    rows = conn.execute(sql + " ORDER BY l.dos, c.claim_id, l.line_no", args).fetchall()

    att_kinds: dict[str, list[str]] = defaultdict(list)
    for cid, kind in conn.execute(
            "SELECT a.claim_id, a.kind FROM attachments a JOIN claims c USING (claim_id) "
            "WHERE c.member_id = ? ORDER BY a.attachment_id", (member_id,)):
        att_kinds[cid].append(kind)

    counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
    for r in rows:
        counts[r["service_code"]][r["status"]] += 1

    return {
        "member_id": member_id,
        "filters": {"service_code": service_code, "since": since, "until": until},
        "line_count": len(rows),
        "truncated": len(rows) > MAX_HISTORY_LINES,
        "lines_by_service_and_status": {k: dict(v) for k, v in sorted(counts.items())},
        "lines": [{
            "claim_id": r["claim_id"],
            "claim_status": r["status"],
            "date_of_service": r["dos"],
            "line_no": r["line_no"],
            "service_code": r["service_code"],
            "icd10": loads(r["icd10"]),
            "modifiers": loads(r["modifiers"]),
            "units": r["units"],
            "billed_amount": r["billed_amount"],
            "billing_npi": r["billing_npi"],
            "rendering_npi": r["rendering_npi"],
            "claim_attachments": att_kinds.get(r["claim_id"], []),
        } for r in rows[:MAX_HISTORY_LINES]],
        "note": "Use get_claim on a claim_id for its attachments and notes.",
    }
