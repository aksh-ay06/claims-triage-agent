"""Provider tool: one provider's record and the prior authorizations on file for it."""

from __future__ import annotations

import sqlite3

from .base import MEMBER_ID, NPI, ToolError, check


def get_provider(conn: sqlite3.Connection, npi: str, member_id: str | None = None) -> dict:
    """Get a provider's record: specialty, enrollment status, participation, exclusion-list status,
    and the prior authorizations on file for this provider.

    Args:
        npi: The provider's 10-digit NPI, from the claim's billing_npi or rendering_npi.
        member_id: Only prior authorizations for this member, e.g. MBR-00042. Omit for all.
    """
    npi = check(NPI, npi, "npi", "1234567890")
    p = conn.execute("SELECT * FROM providers WHERE npi = ?", (npi,)).fetchone()
    if p is None:
        raise ToolError(f"no provider with NPI {npi}")
    sql, args = "SELECT * FROM prior_auths WHERE npi = ?", [npi]
    if member_id:
        sql += " AND member_id = ?"
        args.append(check(MEMBER_ID, member_id, "member_id", "MBR-00042"))
    pas = conn.execute(sql + " ORDER BY start_date, pa_id", args).fetchall()
    return {
        "npi": p["npi"],
        "name": p["name"],
        "specialty": p["specialty"],
        "state": p["state"],
        "enrollment_status": p["enrollment_status"],
        "par_status": p["par_status"],
        "exclusion": {"excluded": bool(p["excluded"]), "exclusion_date": p["exclusion_date"]},
        "prior_auths": [{
            "pa_id": r["pa_id"], "member_id": r["member_id"], "service_code": r["service_code"],
            "status": r["status"], "start_date": r["start_date"], "end_date": r["end_date"],
        } for r in pas],
    }
