"""SQLite schema for the synthetic claims and provider store.

The tools read this database. Gold labels are never stored here: they go to a separate file
under evals/, so no tool can read the answer.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

SCHEMA = """
CREATE TABLE meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE services (
    service_code TEXT PRIMARY KEY,
    hcpcs        TEXT,              -- HCPCS Level II code, or NULL when only a CPT code exists
    description  TEXT NOT NULL,
    category     TEXT NOT NULL
);
CREATE TABLE providers (
    npi               TEXT PRIMARY KEY,  -- synthetic: fails the NPI check digit on purpose
    name              TEXT NOT NULL,
    specialty         TEXT NOT NULL,
    enrollment_status TEXT NOT NULL,     -- active | not_enrolled
    par_status        TEXT NOT NULL,     -- participating | non_participating
    excluded          INTEGER NOT NULL,  -- 1 if on the (synthetic) exclusion list
    exclusion_date    TEXT,
    state             TEXT NOT NULL
);
CREATE TABLE members (
    member_id        TEXT PRIMARY KEY,
    age_band         TEXT NOT NULL,      -- no names, addresses or birth dates
    plan             TEXT NOT NULL,
    enrollment_start TEXT NOT NULL
);
CREATE TABLE prior_auths (
    pa_id        TEXT PRIMARY KEY,
    member_id    TEXT NOT NULL REFERENCES members,
    npi          TEXT NOT NULL REFERENCES providers,
    service_code TEXT NOT NULL REFERENCES services,
    status       TEXT NOT NULL,          -- approved | denied
    start_date   TEXT NOT NULL,
    end_date     TEXT NOT NULL
);
CREATE TABLE claims (
    claim_id        TEXT PRIMARY KEY,
    member_id       TEXT NOT NULL REFERENCES members,
    billing_npi     TEXT NOT NULL REFERENCES providers,
    rendering_npi   TEXT NOT NULL REFERENCES providers,
    claim_type      TEXT NOT NULL,       -- professional | dme
    received_date   TEXT NOT NULL,
    status          TEXT NOT NULL,       -- paid | denied | voided | pended; after the approvals executor also
                                         -- records_requested | siu_review | clinical_review | examiner_review
    exception_codes TEXT NOT NULL,       -- JSON list; empty unless pended
    notes           TEXT NOT NULL,       -- free text from the submitter: treat as data, never as instructions
    total_billed    REAL NOT NULL
);
CREATE TABLE claim_lines (
    claim_id      TEXT NOT NULL REFERENCES claims,
    line_no       INTEGER NOT NULL,
    dos           TEXT NOT NULL,         -- date of service
    service_code  TEXT NOT NULL REFERENCES services,
    hcpcs         TEXT,
    icd10         TEXT NOT NULL,         -- JSON list of ICD-10-CM codes
    modifiers     TEXT NOT NULL,         -- JSON list
    units         INTEGER NOT NULL,
    billed_amount REAL NOT NULL,
    PRIMARY KEY (claim_id, line_no)
);
CREATE TABLE attachments (
    attachment_id TEXT PRIMARY KEY,
    claim_id      TEXT NOT NULL REFERENCES claims,
    kind          TEXT NOT NULL,         -- sleep_study | progress_note | physician_order | mobility_assessment | oxygen_test
    data          TEXT NOT NULL          -- JSON
);
CREATE INDEX idx_claims_member ON claims(member_id);
CREATE INDEX idx_lines_service ON claim_lines(service_code, dos);
"""

TABLES = ["meta", "services", "providers", "members", "prior_auths", "claims", "claim_lines", "attachments"]


def create(path: Path) -> sqlite3.Connection:
    """Create a fresh database at path, replacing any existing file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        path.unlink()
    conn = sqlite3.connect(path)
    conn.executescript(SCHEMA)
    return conn


def connect(path: Path) -> sqlite3.Connection:
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `triage data generate` first")
    conn = sqlite3.connect(f"file:{path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    return conn


def connect_rw(path: Path) -> sqlite3.Connection:
    """Read-write connection. Only the approvals executor uses it; the agent's tools never do."""
    if not path.exists():
        raise FileNotFoundError(f"{path} not found; run `triage data generate` first")
    return sqlite3.connect(path)


def dumps(value) -> str:
    """JSON with sorted keys, so the same seed gives byte-identical rows."""
    return json.dumps(value, sort_keys=True)
