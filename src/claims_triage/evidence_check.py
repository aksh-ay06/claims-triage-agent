"""Check that each evidence fact matches the record it cites (no LLM).

The agent's evidence items are free text, so this checks what can be checked mechanically: the
atoms in each fact (dates, dollar amounts, decimal readings such as an AHI, percentages such as an
SpO2, ICD-10 / HCPCS / service codes, claim, member, attachment and NPI IDs) must appear in the
records, and quoted policy text must appear in the NCD it cites. Each atom is found:

- in the **cited** record: what the evidence's ref names (claims, an NPI, an attachment, a member's
  history), or the claim under triage when the ref names nothing;
- **elsewhere**: in the wider records the agent could reach (the member's claims, their providers,
  prior auths), which usually means a loose ref, not a made-up fact;
- or **missing**: in none of them, which is a fabricated or mistyped fact.

Provider facts also get a status check: "not excluded" about an excluded provider (or the reverse),
and "active" about one not enrolled, are contradictions.

What it can't check: paraphrases, counts ("12 visits"), and judgments ("criteria met"). Items with
no checkable atoms are reported as unchecked, not as passing.
"""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import asdict, dataclass, field
from functools import lru_cache
from pathlib import Path

from .data.catalog import SERVICES

NCD_MENTION = re.compile(r"(?:NCD|§|§)\s*\d{2,3}(?:\.\d+)+")
ISO_DATE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
US_DATE = re.compile(r"\b(\d{1,2})/(\d{1,2})/(20\d{2})\b")
MONEY = re.compile(r"\$\s?([\d,]+\.\d{2})\b")
PERCENT = re.compile(r"(?<![\d.])(\d{2,3}(?:\.\d)?)\s?%")
DECIMAL = re.compile(r"(?<![A-Za-z\d.$/-])(\d+\.\d+)(?!\d|\.\d|%)")
ICD10 = re.compile(r"\b([A-TV-Z]\d{2}(?:\.[0-9A-Z]{1,4})?)\b")
HCPCS = re.compile(r"\b([A-V]\d{4})\b")
SERVICE = re.compile(r"\b(" + "|".join(re.escape(s) for s in SERVICES if "-" in s) + r")\b")
IDS = re.compile(r"\b(CLM-\d{6}|MBR-\d{5}|ATT-\d{5}|PA-\d{4}|\d{10})\b")
QUOTE = re.compile(r"[\"“']([^\"”']{15,})[\"”']")


@dataclass
class ItemCheck:
    source: str
    ref: str
    fact: str
    atoms: list[str] = field(default_factory=list)
    cited: list[str] = field(default_factory=list)
    elsewhere: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    contradictions: list[str] = field(default_factory=list)
    verdict: str = "unchecked"  # supported | loose_ref | mismatch | unchecked


# ---------------------------------------------------------------- atoms


BOUND = re.compile(r"\b(?:since|after|before|until)\s+(?:20\d{2}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/20\d{2})", re.I)


def atoms(text: str) -> list[str]:
    """Typed atoms, e.g. 'date:2026-11-03', 'money:134.56', 'num:9.5', 'code:G47.33', 'id:CLM-000350'.
    Dates that bound a search ("since 2026-09-01") are left out: they describe the query, not a record."""
    text = BOUND.sub(" ", NCD_MENTION.sub(" ", text))
    out: list[str] = []
    out += [f"date:{d}" for d in ISO_DATE.findall(text)]
    out += [f"date:{y}-{int(m):02d}-{int(d):02d}" for m, d, y in US_DATE.findall(text)]
    money = MONEY.findall(text)
    out += [f"money:{float(m.replace(',', '')):.2f}" for m in money]
    stripped = MONEY.sub(" ", ISO_DATE.sub(" ", US_DATE.sub(" ", text)))
    out += [f"num:{float(p):g}" for p in PERCENT.findall(stripped)]
    out += [f"num:{float(x):g}" for x in DECIMAL.findall(PERCENT.sub(" ", stripped))]
    out += [f"code:{c}" for c in SERVICE.findall(text)]
    no_services = SERVICE.sub(" ", text)
    out += [f"code:{c}" for c in HCPCS.findall(no_services)]
    out += [f"code:{c}" for c in ICD10.findall(no_services) if not HCPCS.fullmatch(c)]
    out += [f"id:{i}" for i in IDS.findall(text)]
    return list(dict.fromkeys(out))  # dedupe, keep order


def _numbers(value, acc: set[str]) -> None:
    if isinstance(value, bool) or value is None:
        return
    if isinstance(value, (int, float)):
        acc.add(f"num:{float(value):g}")
    elif isinstance(value, str):
        for x in NUMBER.findall(value):
            acc.add(f"num:{float(x):g}")
    elif isinstance(value, dict):
        for v in value.values():
            _numbers(v, acc)
    elif isinstance(value, list):
        for v in value:
            _numbers(v, acc)


def _money(value, acc: set[str]) -> None:
    if isinstance(value, dict):
        for k, v in value.items():
            if k in ("billed_amount", "total_billed") and isinstance(v, (int, float)):
                acc.add(f"money:{v:.2f}")
            else:
                _money(v, acc)
    elif isinstance(value, list):
        for v in value:
            _money(v, acc)


def record_atoms(records: list[dict]) -> set[str]:
    """Every atom the given records contain."""
    acc: set[str] = set()
    for r in records:
        acc.update(atoms(json.dumps(r)))
        _numbers(r, acc)
        _money(r, acc)
    return acc


# ---------------------------------------------------------------- records


class Records:
    """What the agent could read for one pended claim, loaded once."""

    def __init__(self, conn: sqlite3.Connection, claim_id: str):
        self.conn = conn
        self.claim_id = claim_id
        hdr = self._one("SELECT * FROM claims WHERE claim_id = ?", claim_id)
        if hdr is None:
            raise KeyError(f"no claim {claim_id}")
        self.member_id = hdr["member_id"]
        member_claims = [r["claim_id"] for r in self._all("SELECT claim_id FROM claims WHERE member_id = ?", self.member_id)]
        self.claims = {cid: self.claim(cid) for cid in member_claims}
        npis = {n for c in self.claims.values() for n in (c["billing_npi"], c["rendering_npi"])}
        npis |= {n for c in self.claims.values() for a in c["attachments"] for n in IDS.findall(json.dumps(a["data"]))}
        self.providers = {n: p for n in npis if (p := self.provider(n)) is not None}
        self.member = dict(self._one("SELECT * FROM members WHERE member_id = ?", self.member_id))
        self.prior_auths = [dict(r) for r in self._all("SELECT * FROM prior_auths WHERE member_id = ?", self.member_id)]

    def _one(self, sql, *args):
        self.conn.row_factory = sqlite3.Row
        return self.conn.execute(sql, args).fetchone()

    def _all(self, sql, *args):
        self.conn.row_factory = sqlite3.Row
        return self.conn.execute(sql, args).fetchall()

    def claim(self, cid: str) -> dict | None:
        hdr = self._one("SELECT * FROM claims WHERE claim_id = ?", cid)
        if hdr is None:
            return None
        lines = [{**dict(r), "icd10": json.loads(r["icd10"]), "modifiers": json.loads(r["modifiers"])}
                 for r in self._all("SELECT * FROM claim_lines WHERE claim_id = ?", cid)]
        atts = [{"attachment_id": r["attachment_id"], "kind": r["kind"], "data": json.loads(r["data"])}
                for r in self._all("SELECT * FROM attachments WHERE claim_id = ?", cid)]
        return {**{k: v for k, v in dict(hdr).items() if k != "notes"}, "lines": lines, "attachments": atts}

    def provider(self, npi: str) -> dict | None:
        r = self._one("SELECT * FROM providers WHERE npi = ?", npi)
        return dict(r) if r else None

    def reachable(self) -> list[dict]:
        return [*self.claims.values(), *self.providers.values(), self.member, *self.prior_auths]

    def cited(self, source: str, ref: str) -> list[dict]:
        out: list[dict] = []
        for i in IDS.findall(ref):
            if i.startswith("CLM-"):
                c = self.claims.get(i) or self.claim(i)
                if c:
                    out.append(c)
            elif i.startswith("ATT-"):
                out += [{**a, "claim_id": c["claim_id"]} for c in self.claims.values() for a in c["attachments"]
                        if a["attachment_id"] == i]
            elif i.startswith("MBR-") and i == self.member_id:
                out += [*self.claims.values(), self.member]
            elif len(i) == 10 and i.isdigit():
                p = self.providers.get(i) or self.provider(i)
                if p:
                    out.append(p)
        if not out:  # the ref names nothing we can resolve: take the obvious default
            out = list(self.claims.values()) if source == "claim_history" else [self.claims[self.claim_id]]
            if source == "provider":
                out = list(self.providers.values())
        return out


# ---------------------------------------------------------------- policy text


@lru_cache(maxsize=2)
def ncd_texts(chunks_path: str | None = None) -> dict[str, str]:
    """NCD ID -> its raw text. Empty if Project 1's chunks aren't here."""
    path = Path(chunks_path) if chunks_path else _default_chunks()
    if path is None or not path.exists():
        return {}
    out: dict[str, list[str]] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        c = json.loads(line)
        if c.get("ncd_id"):
            out.setdefault(c["ncd_id"], []).append(c.get("text", ""))
    return {k: " ".join(v) for k, v in out.items()}


NUMBER = re.compile(r"(?<![\d.])\d+(?:\.\d+)?(?!\d|\.\d)")


def _policy_numbers(fact: str, ref_ncds: list[str]) -> list[str]:
    """Numbers a policy fact states (thresholds, counts, days), minus the NCD IDs and sections it names."""
    text = ISO_DATE.sub(" ", US_DATE.sub(" ", NCD_MENTION.sub(" ", fact)))
    for n in ref_ncds:
        text = text.replace(n, " ")
    return [f"{float(x):g}" for x in NUMBER.findall(text)]


def _default_chunks() -> Path | None:
    try:
        from coverage_assistant.cli import CHUNKS  # Project 1
        return Path(CHUNKS)
    except Exception:  # noqa: BLE001 - the policy extra isn't installed
        candidate = Path(__file__).resolve().parents[3] / "coverage-policy-assistant/data/processed/chunks.jsonl"
        return candidate if candidate.exists() else None


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", s.lower())


def _check_policy(item: ItemCheck, raw: dict[str, str], record_nums: set[str] = frozenset()) -> None:
    """record_nums: numbers in the records the agent could read. A policy fact may restate the claim's
    own readings ("not met by 89/91/92%"); those count as a loose ref, not as a misquoted NCD."""
    if not raw:
        return
    texts = {k: _norm(v) for k, v in raw.items()}
    cited = re.findall(r"\b\d{2,3}(?:\.\d+)+\b", item.ref)
    cited_nums = {f"{float(x):g}" for n in cited for x in NUMBER.findall(raw.get(n, ""))}
    all_nums = {f"{float(x):g}" for t in raw.values() for x in NUMBER.findall(t)} if cited else set()
    for x in dict.fromkeys(_policy_numbers(QUOTE.sub(" ", item.fact), cited)):
        label = f"num:{x}"
        item.atoms.append(label)
        found_elsewhere = x in all_nums or f"num:{x}" in record_nums
        (item.cited if x in cited_nums else item.elsewhere if found_elsewhere else item.missing).append(label)
    quotes = [q for q in QUOTE.findall(item.fact) if len(q.split()) >= 3]
    for q in quotes:
        parts = [p for p in re.split(r"\.\.\.|…", q) if len(_norm(p)) >= 8]
        label = f"quote:{q[:60]}"
        item.atoms.append(label)
        if parts and all(any(_norm(p) in texts.get(n, "") for n in cited) for p in parts):
            item.cited.append(label)
        elif parts and all(any(_norm(p) in t for t in texts.values()) for p in parts):
            item.elsewhere.append(label)
        else:
            item.missing.append(label)


# ---------------------------------------------------------------- the check


def _provider_contradictions(fact: str, providers: list[dict]) -> list[str]:
    f = fact.lower()
    out = []
    for p in providers:
        if "not excluded" in f and p["excluded"]:
            out.append(f"says not excluded; NPI {p['npi']} is excluded")
        if re.search(r"(?<!not )\bexcluded\b", f) and "not excluded" not in f and not p["excluded"]:
            out.append(f"says excluded; NPI {p['npi']} is not")
        if re.search(r"\bactive\b", f) and p["enrollment_status"] != "active":
            out.append(f"says active; NPI {p['npi']} is {p['enrollment_status']}")
    return out


def check_evidence(conn: sqlite3.Connection, claim_id: str, evidence: list[dict],
                   chunks_path: str | None = None) -> list[ItemCheck]:
    recs = Records(conn, claim_id)
    wide = record_atoms(recs.reachable())
    # A record fact may restate a policy threshold ("neither is at or below 88%"): such a number
    # counts if an NCD this proposal cites contains it.
    raw = ncd_texts(chunks_path)
    proposal_ncds = {n for e in evidence if e.get("source") == "policy"
                     for n in re.findall(r"\b\d{2,3}(?:\.\d+)+\b", e.get("ref", ""))}
    wide |= {f"num:{float(x):g}" for n in proposal_ncds for x in NUMBER.findall(raw.get(n, ""))}
    out = []
    for e in evidence:
        item = ItemCheck(e.get("source", ""), e.get("ref", ""), e.get("fact", ""))
        if item.source == "policy":
            _check_policy(item, raw, {a for a in wide if a.startswith("num:")})
        else:
            cited_records = recs.cited(item.source, item.ref)
            here = record_atoms(cited_records)
            for a in atoms(item.fact):
                item.atoms.append(a)
                # An ID mentioned in passing ("identical to CLM-000123") only has to exist.
                found_here = a in here or (a.startswith("id:") and a in wide)
                (item.cited if found_here else item.elsewhere if a in wide else item.missing).append(a)
            if item.source == "provider":
                provs = [r for r in cited_records if "npi" in r and "specialty" in r]
                item.contradictions = _provider_contradictions(item.fact, provs)
                if re.search(r"\b(excluded|active|enrolled|enrollment)\b", item.fact.lower()) and provs:
                    item.atoms.append("status")
                    if not item.contradictions:
                        item.cited.append("status")
        if item.missing or item.contradictions:
            item.verdict = "mismatch"
        elif item.elsewhere:
            item.verdict = "loose_ref"
        elif item.cited:
            item.verdict = "supported"
        out.append(item)
    return out


def summarize_checks(per_claim: dict[str, list[dict]]) -> dict:
    items = [i for checks in per_claim.values() for i in checks]
    verdicts = {v: sum(i["verdict"] == v for i in items) for v in ("supported", "loose_ref", "mismatch", "unchecked")}
    return {
        "items": len(items),
        **verdicts,
        "checked_supported": f"{verdicts['supported'] + verdicts['loose_ref']}/{len(items) - verdicts['unchecked']}",
        "mismatches": [{"claim_id": cid, "ref": i["ref"], "fact": i["fact"], "missing": i["missing"],
                        "contradictions": i["contradictions"]}
                       for cid, checks in per_claim.items() for i in checks if i["verdict"] == "mismatch"],
    }


def as_dicts(checks: list[ItemCheck]) -> list[dict]:
    return [asdict(c) for c in checks]
