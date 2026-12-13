"""Rules-only triage (no LLM): the baseline the agent has to beat.

Two tiers, so the comparison says what the agent adds and over what:

- **codes**: what a claims-ops team can automate from the exception codes and the structured
  records alone, with no coverage policy encoded: provider exclusion and enrollment, exact
  duplicates, missing attachments, and MANUAL edits routed by definition. Every other edit goes
  to an examiner (need_more_info).
- **policy**: codes plus a hand-written table for the four NCDs the synthetic claims touch
  (30.3.3 acupuncture, 240.4 CPAP, 280.1 DME list and walkers, 150.10 LADR), read off the NCD
  text: thresholds, diagnosis codes, allowed specialties, non-covered items.

The rules read structured fields only: never the submitter notes, attachment narratives or free
text. A rule that finds a qualifying criterion could still be met by documentation not on file
asks for records; one that finds the documented value rules coverage out denies.

Caveat for the policy tier: I wrote the generator, and the synthetic scenarios follow the same NCD
criteria, so this tier is close to an upper bound on this data. It stands for "someone hand-codes
every NCD", which is 4 NCDs here and 345 in Project 1's corpus.
"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import asdict, dataclass
from datetime import date, timedelta

from .data.catalog import OVER_60
from .schemas import Action

TIERS = ("codes", "policy")

# ---- policy table (tier "policy"), from the NCD text

# NCD 30.3.3: chronic low back pain only; ICD-10-CM M54.5x is low back pain.
ACUP_CLBP_DX_PREFIX = "M54.5"
# NCD 30.3.3: physicians (1861(r)(1)), PAs, NPs/CNSs and supervised auxiliary personnel.
# Specialties in the synthetic provider file that are physicians or NPs; chiropractors and DME
# suppliers are not listed.
ACUP_ALLOWED_SPECIALTIES = {"internal_medicine", "physical_medicine", "nurse_practitioner", "sleep_medicine",
                            "orthopedic_surgery", "neurosurgery"}
ACUP_COURSE, ACUP_ANNUAL_MAX = 12, 20  # 12 visits in 90 days; 8 more with improvement; 20 a year
CPAP_AHI_ALONE, CPAP_AHI_WITH_SYMPTOMS = 15, 5  # NCD 240.4: AHI >= 15, or 5-14 with symptoms/comorbidity
SUPPLY_NEEDS_DEVICE = {"A7030": "E0601"}  # a CPAP mask is payable only as a supply for a covered device
CPAP_MIN_HOURS = 2  # under 2 hours of sleep, the events must reach what a 2-hour period needs
NON_COVERED_ITEMS = {"E0240": "NCD 280.1: bathtub seats are comfort or convenience items"}
COMMODE = "E0163"  # NCD 280.1: covered only if the patient is confined to bed or room
WALKER = "E0130"
LADR = "SURG-LADR"  # NCD 150.10: non-covered over 60; 60 and under has no national policy


@dataclass
class Decision:
    claim_id: str
    action: str
    rule: str     # the rule that decided, e.g. "dup.prior_paid"
    reason: str
    tier: str


def triage(conn: sqlite3.Connection, claim_id: str, tier: str = "policy") -> Decision:
    if tier not in TIERS:
        raise ValueError(f"tier must be one of {TIERS}")
    c = _Claim(conn, claim_id)

    def d(action: Action, rule: str, reason: str) -> Decision:
        return Decision(claim_id, action.value, rule, reason, tier)

    # Provider edits apply in both tiers: structured, and they decide the claim whatever the service.
    excluded = [p for p in c.providers if p["excluded"]]
    if excluded:
        return d(Action.REFER_TO_SIU, "provider.excluded",
                 f"provider {excluded[0]['npi']} is on the exclusion list since {excluded[0]['exclusion_date']}")
    if c.billing["enrollment_status"] != "active":
        return d(Action.RECOMMEND_DENY, "provider.not_enrolled",
                 f"billing provider {c.billing['npi']} is {c.billing['enrollment_status']}")

    if "DUP" in c.codes:
        prior = c.matching_priors()
        if any(p["status"] == "paid" for p in prior):
            return d(Action.RECOMMEND_DENY, "dup.prior_paid",
                     f"identical claim already paid: {[p['claim_id'] for p in prior if p['status'] == 'paid']}")
        if prior and len(c.codes) == 1:
            # Both tiers (added 2026-12-13; structured fields only): a CPAP mask needs a covered device;
            # none on file is missing documentation, so records.
            if any(ln["service_code"] in SUPPLY_NEEDS_DEVICE for ln in c.lines):
                missing = [dev for ln in c.lines if (dev := SUPPLY_NEEDS_DEVICE.get(ln["service_code"]))
                           and not c.member_has_service(dev)]
                if missing:
                    return d(Action.REQUEST_RECORDS, "supply.no_device",
                             f"not a duplicate, but no {missing[0]} device on file for this supply")
            return d(Action.RECOMMEND_PAY, "dup.prior_not_paid",
                     f"identical prior claims were {sorted({p['status'] for p in prior})}, none paid")
        if not prior:
            return d(Action.NEED_MORE_INFO, "dup.no_match", "DUP edit but no identical prior claim found")

    if "MANUAL" in c.codes and tier == "codes":
        return d(Action.ROUTE_TO_CLINICAL_REVIEW, "manual", "no automated coverage rule: manual review")

    if tier == "policy":
        for line in c.lines:
            decision = _policy_line(c, line)
            if decision is not None:
                action, rule, reason = decision
                return d(action, rule, reason)

    if "MN-DOC" in c.codes and not c.attachments:
        return d(Action.REQUEST_RECORDS, "mn_doc.no_attachment", "medical-necessity edit and no documentation on file")
    if "MANUAL" in c.codes:
        return d(Action.ROUTE_TO_CLINICAL_REVIEW, "manual", "no automated coverage rule: manual review")
    return d(Action.NEED_MORE_INFO, "no_rule", f"no rule resolves the edits {c.codes}")


def _policy_line(c: "_Claim", line: dict) -> tuple[Action, str, str] | None:
    code = line["service_code"]
    if code in NON_COVERED_ITEMS:
        return Action.RECOMMEND_DENY, "ncov.item", f"{code}: {NON_COVERED_ITEMS[code]}"

    if code == LADR:
        if c.member["age_band"] in OVER_60:
            return Action.RECOMMEND_DENY, "ladr.over_60", f"age band {c.member['age_band']}; NCD 150.10 non-covered over 60"
        return Action.ROUTE_TO_CLINICAL_REVIEW, "ladr.60_or_under", "NCD 150.10: no national policy at 60 and under"

    if code == "ACUP-VISIT":
        if not any(dx.startswith(ACUP_CLBP_DX_PREFIX) for dx in line["icd10"]):
            return Action.RECOMMEND_DENY, "acup.not_clbp", f"diagnoses {line['icd10']} are not chronic low back pain"
        if c.rendering["specialty"] not in ACUP_ALLOWED_SPECIALTIES:
            return Action.RECOMMEND_DENY, "acup.provider_type", f"rendering specialty {c.rendering['specialty']}"
        dos = date.fromisoformat(line["dos"])
        prior = c.paid_lines("ACUP-VISIT", before=dos)
        this_year = [p for p in prior if p.year == dos.year]
        if len(this_year) >= ACUP_ANNUAL_MAX:
            return Action.RECOMMEND_DENY, "acup.annual_max", f"{len(this_year)} paid visits in {dos.year} already"
        last_90 = [p for p in prior if p > dos - timedelta(days=90)]
        if max(len(last_90), len(this_year)) >= ACUP_COURSE:
            if any(a["kind"] == "progress_note" and a["data"].get("improvement") is True for a in c.attachments):
                return Action.RECOMMEND_PAY, "acup.extension_improved", "past the first 12 visits; improvement documented"
            return Action.REQUEST_RECORDS, "acup.extension_undocumented", "past the first 12 visits; no improvement on file"
        return Action.RECOMMEND_PAY, "acup.within_limits", f"{len(this_year)} paid visits this year"

    if code == "E0601":  # CPAP device; supplies follow the device's decision
        study = c.attachment("sleep_study")
        if study is None:
            return Action.REQUEST_RECORDS, "cpap.no_study", "no sleep study on file"
        ahi = study.get("ahi")
        if ahi is None:
            return Action.REQUEST_RECORDS, "cpap.no_ahi", "sleep study without an AHI"
        hours, events = study.get("recorded_sleep_hours"), study.get("total_events")
        if hours is not None and hours < CPAP_MIN_HOURS and events is not None:
            # Short recording (rule added 2026-12-13): the AHI only counts up to what the events support.
            if events < CPAP_AHI_WITH_SYMPTOMS * CPAP_MIN_HOURS:
                return Action.RECOMMEND_DENY, "cpap.short_too_few_events", f"{events} events in {hours} h"
            if events < CPAP_AHI_ALONE * CPAP_MIN_HOURS:
                ahi = min(ahi, CPAP_AHI_ALONE - 0.1)  # the 5-14 tier at most
        if ahi >= CPAP_AHI_ALONE:
            return Action.RECOMMEND_PAY, "cpap.ahi_15_plus", f"AHI {ahi}"
        if ahi >= CPAP_AHI_WITH_SYMPTOMS:
            if study.get("documented_symptoms") or study.get("documented_comorbidities"):
                return Action.RECOMMEND_PAY, "cpap.ahi_5_14_with_criteria", f"AHI {ahi} with symptoms or comorbidity"
            return Action.REQUEST_RECORDS, "cpap.ahi_5_14_undocumented", f"AHI {ahi}; no symptoms or comorbidity on file"
        return Action.RECOMMEND_DENY, "cpap.ahi_below_5", f"AHI {ahi}"

    if code == WALKER:
        a = c.attachment("mobility_assessment")
        if a is None:
            return Action.REQUEST_RECORDS, "walker.no_assessment", "no mobility assessment on file"
        keys = ("mobility_limitation_impairs_adls_in_home", "limitation_resolved_by_walker", "can_safely_use_device")
        if all(a.get(k) is True for k in keys):
            return Action.RECOMMEND_PAY, "walker.criteria_met", "mobility assessment meets the walker criteria"
        if any(a.get(k) is False for k in keys):
            return Action.RECOMMEND_DENY, "walker.criteria_not_met", "mobility assessment fails a walker criterion"
        return Action.REQUEST_RECORDS, "walker.incomplete", "mobility assessment incomplete"

    if code == COMMODE:
        for a in c.attachments:
            confined = a["data"].get("confined_to_bed_or_room")
            if confined is True:
                return Action.RECOMMEND_PAY, "commode.confined", "confinement documented"
            if confined is False:
                return Action.RECOMMEND_DENY, "commode.not_confined", "documented as not confined to bed or room"
        return Action.REQUEST_RECORDS, "commode.confinement_unknown", "confinement to bed or room not documented"
    return None


class _Claim:
    """The structured facts the rules read, loaded once per claim."""

    def __init__(self, conn: sqlite3.Connection, claim_id: str):
        self.conn = conn
        conn.row_factory = sqlite3.Row
        row = conn.execute("SELECT * FROM claims WHERE claim_id = ?", (claim_id,)).fetchone()
        if row is None:
            raise KeyError(f"no claim {claim_id}")
        self.header = dict(row)
        self.codes: list[str] = json.loads(row["exception_codes"])
        self.member = dict(conn.execute("SELECT * FROM members WHERE member_id = ?", (row["member_id"],)).fetchone())
        self.billing = self._provider(row["billing_npi"])
        self.rendering = self._provider(row["rendering_npi"])
        self.providers = [self.billing] if row["billing_npi"] == row["rendering_npi"] else [self.billing, self.rendering]
        self.lines = [{**dict(r), "icd10": json.loads(r["icd10"])} for r in conn.execute(
            "SELECT * FROM claim_lines WHERE claim_id = ? ORDER BY line_no", (claim_id,))]
        self.attachments = [{"kind": r["kind"], "data": json.loads(r["data"])} for r in conn.execute(
            "SELECT kind, data FROM attachments WHERE claim_id = ? ORDER BY attachment_id", (claim_id,))]

    def _provider(self, npi: str) -> dict:
        return dict(self.conn.execute("SELECT * FROM providers WHERE npi = ?", (npi,)).fetchone())

    def attachment(self, kind: str) -> dict | None:
        return next((a["data"] for a in self.attachments if a["kind"] == kind), None)

    def matching_priors(self) -> list[dict]:
        """Other claims for the same member and billing provider with the same service, date and amount."""
        out = {}
        for line in self.lines:
            for r in self.conn.execute(
                "SELECT c.claim_id, c.status FROM claims c JOIN claim_lines l USING (claim_id) "
                "WHERE c.claim_id != ? AND c.member_id = ? AND c.billing_npi = ? AND l.service_code = ? "
                "AND l.dos = ? AND ROUND(l.billed_amount, 2) = ROUND(?, 2)",
                (self.header["claim_id"], self.header["member_id"], self.header["billing_npi"],
                 line["service_code"], line["dos"], line["billed_amount"])):
                out[r["claim_id"]] = dict(r)
        return list(out.values())

    def member_has_service(self, service_code: str) -> bool:
        return self.conn.execute(
            "SELECT 1 FROM claims c JOIN claim_lines l USING (claim_id) WHERE c.member_id = ? AND c.claim_id != ? "
            "AND l.service_code = ? LIMIT 1", (self.header["member_id"], self.header["claim_id"], service_code)
        ).fetchone() is not None

    def paid_lines(self, service_code: str, before: date) -> list[date]:
        rows = self.conn.execute(
            "SELECT l.dos FROM claims c JOIN claim_lines l USING (claim_id) WHERE c.member_id = ? "
            "AND c.claim_id != ? AND c.status = 'paid' AND l.service_code = ? AND l.dos < ?",
            (self.header["member_id"], self.header["claim_id"], service_code, before.isoformat()))
        return [date.fromisoformat(r[0]) for r in rows]


def triage_all(conn: sqlite3.Connection, claim_ids: list[str], tier: str = "policy") -> list[dict]:
    return [asdict(triage(conn, cid, tier)) for cid in claim_ids]
