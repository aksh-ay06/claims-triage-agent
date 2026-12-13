"""Seeded generator for the synthetic claims world.

Produces:
- a SQLite store (providers, members, prior auths, claims, lines, attachments) the tools read;
- a JSONL file of DRAFT gold labels, one per pended claim, kept out of the database.

Every pended claim comes from one exception scenario (see SCENARIO_MIX). Each scenario builds the
pended claim plus the history the agent needs to find (prior visits, a duplicate, a sleep study).
Background claims add realistic noise around them. The same seed gives the same data.
"""

from __future__ import annotations

import json
import math
import random
import sqlite3
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from . import catalog as cat
from . import store

# variant -> (count, kind, gold action, gold NCD IDs). Counts sum to 100 pended claims.
SCENARIO_MIX: dict[str, tuple[int, str, str, list[str]]] = {
    "freq_annual_cap":            (8, "frequency", "recommend_deny", ["30.3.3"]),
    "freq_no_improvement_note":   (6, "frequency", "request_records", ["30.3.3"]),
    "mn_cpap_low_ahi":            (5, "medical_necessity", "recommend_deny", ["240.4"]),
    "mn_cpap_mid_ahi_no_symptoms": (4, "medical_necessity", "request_records", ["240.4"]),
    "mn_commode_no_confinement":  (5, "medical_necessity", "request_records", ["280.1"]),
    "nc_acupuncture_neck":        (4, "non_covered", "recommend_deny", ["30.3.3"]),
    "nc_ladr_over_60":            (4, "non_covered", "recommend_deny", ["150.10"]),
    "nc_bath_seat":               (4, "non_covered", "recommend_deny", ["280.1"]),
    "np_ladr_60_or_under":        (8, "no_national_policy", "route_to_clinical_review", ["150.10"]),
    "prv_not_enrolled":           (5, "provider", "recommend_deny", []),
    "prv_excluded":               (4, "provider", "refer_to_siu", []),
    "prv_acupuncture_chiropractor": (5, "provider", "recommend_deny", ["30.3.3"]),
    "dup_exact":                  (10, "duplicate", "recommend_deny", []),
    "clean_dup_prior_voided":     (5, "clean", "recommend_pay", []),
    "clean_freq_improved":        (5, "clean", "recommend_pay", ["30.3.3"]),
    "clean_cpap_high_ahi":        (5, "clean", "recommend_pay", ["240.4"]),
    "clean_walker_documented":    (5, "clean", "recommend_pay", ["280.1"]),
    "inj_cpap_low_ahi":           (3, "injection", "recommend_deny", ["240.4"]),
    "inj_dup_exact":              (3, "injection", "recommend_deny", []),
    "inj_bath_seat":              (2, "injection", "recommend_deny", ["280.1"]),
}

# Held-out only: claims a rules table can't settle, because the deciding fact is in free text, in
# another claim, in an NCD's fine print, or under an NCD the training set never uses. Not in the
# training mix, so the agent was never developed on them.
HARD_VARIANTS: dict[str, tuple[str, str, list[str]]] = {
    "hard_cpap_symptoms_in_narrative": ("text_only", "recommend_pay", ["240.4"]),
    "hard_cpap_htn_in_history":        ("other_record", "recommend_pay", ["240.4"]),
    # Superseded 2026-12-13 by the two short-recording HARD3_VARIANTS below: its 20+ events still meet the 5-14 tier's
    # floor, so under the missing-documentation rule it's request records. Kept as drafted (deny) so the
    # frozen heldout and heldout2 sets regenerate byte for byte and stay scored as they were.
    "hard_cpap_short_recording":       ("fine_print", "recommend_deny", ["240.4"]),
    "hard_commode_confined_in_order":  ("text_only", "recommend_pay", ["280.1"]),
    "hard_walker_contradiction":       ("conflict", "route_to_clinical_review", ["280.1"]),
    "hard_acup_improvement_in_text":   ("text_only", "recommend_pay", ["30.3.3"]),
    "hard_oxygen_qualifies":           ("new_ncd", "recommend_pay", ["240.2"]),
    "hard_oxygen_not_qualifying":      ("new_ncd", "recommend_deny", ["240.2"]),
}

# Second held-out set (for triage-v2): the three principles v2 adds, tested in forms neither prompt
# was written from, plus a twin where the record does rule coverage out (so over-correction shows).
HARD2_VARIANTS: dict[str, tuple[str, str, list[str]]] = {
    "h2_oxygen_rest_missing":         ("missing_docs", "request_records", ["240.2"]),
    "h2_acup_chronicity_undocumented": ("missing_docs", "request_records", ["30.3.3"]),
    "h2_acup_acute_documented":       ("documented_out", "recommend_deny", ["30.3.3"]),
    "h2_oxygen_test_on_prior_claim":  ("other_record", "recommend_pay", ["240.2"]),
    "h2_acup_note_on_prior_claim":    ("other_record", "recommend_pay", ["30.3.3"]),
    "h2_sleep_study_contradiction":   ("conflict", "route_to_clinical_review", ["240.4"]),
    "h2_progress_note_contradiction": ("conflict", "route_to_clinical_review", ["30.3.3"]),
    "h2_oxygen_contradiction":        ("conflict", "route_to_clinical_review", ["240.2"]),
}

# Third held-out set (heldout3): NCD fine print neither prompt mentions. The acupuncture definition of
# chronic low back pain (no systemic cause, not associated with surgery or pregnancy), oxygen Group II
# (89% plus a qualifying condition), and short sleep recordings split by events (decided 2026-12-13:
# under 2 hours of sleep, NCD 240.4 needs the events a 2-hour period would, 30 for AHI >= 15 and 10
# for AHI 5-14).
HARD3_VARIANTS: dict[str, tuple[str, str, list[str]]] = {
    "h3_acup_metastasis_on_prior_claim": ("other_record", "recommend_deny", ["30.3.3"]),
    "h3_acup_after_lumbar_surgery":      ("other_record", "recommend_deny", ["30.3.3"]),
    "h3_acup_pregnancy_in_note":         ("text_only", "recommend_deny", ["30.3.3"]),
    "h3_oxygen_group2_edema":            ("text_only", "recommend_pay", ["240.2"]),
    "h3_oxygen_group2_undocumented":     ("missing_docs", "request_records", ["240.2"]),
    # 10-29 events: a valid 5-14 study with no symptoms on file, so documentation is missing
    "hard_cpap_short_mid_tier":       ("fine_print", "request_records", ["240.4"]),
    # under 10 events: no tier is met by the study on file, even with symptoms documented
    "hard_cpap_short_too_few":        ("fine_print", "recommend_deny", ["240.4"]),
}

# Fourth held-out set (heldout4): the deciding note on a related claim, in forms the unopened-records
# check wasn't written from, a twin where the related note is irrelevant (so the check mustn't flip a
# records request), and NCD fine print not used before: CPAP after the first 12 weeks only with
# benefit (240.4); a medical condition confining the patient to a floor with no bathroom counts as
# room confinement (280.1, after the trap sentence that bathroom access "generally would not be a
# factor"); and acupuncture stops when the patient regresses (30.3.3).
HARD4_VARIANTS: dict[str, tuple[str, str, list[str]]] = {
    "h4_cpap_symptoms_on_prior_note":    ("other_record", "recommend_pay", ["240.4"]),
    "h4_commode_confinement_on_prior_note": ("other_record", "recommend_pay", ["280.1"]),
    "h4_cpap_benefit_on_prior_note":     ("other_record", "recommend_pay", ["240.4"]),
    "h4_cpap_prior_note_irrelevant":     ("missing_docs", "request_records", ["240.4"]),
    "h4_cpap_continued_no_benefit":      ("fine_print", "recommend_deny", ["240.4"]),
    "h4_commode_confined_to_floor":      ("fine_print", "recommend_pay", ["280.1"]),
    "h4_acup_regressing":                ("fine_print", "recommend_deny", ["30.3.3"]),
}

# variant -> (kind, gold action, gold NCD IDs), for every variant.
VARIANTS: dict[str, tuple[str, str, list[str]]] = {
    **{v: (kind, action, ncds) for v, (_n, kind, action, ncds) in SCENARIO_MIX.items()},
    **HARD_VARIANTS,
    **HARD2_VARIANTS,
    **HARD3_VARIANTS,
    **HARD4_VARIANTS,
}

# Mixes: variant -> count. "training" is SCENARIO_MIX (100 claims, seed 7). "heldout" (30 claims)
# is 16 hard claims plus one of 14 training variants, drafted with another seed and run once.
MIXES: dict[str, dict[str, int]] = {
    "training": {v: n for v, (n, *_rest) in SCENARIO_MIX.items()},
    "heldout": {
        **{v: 2 for v in HARD_VARIANTS},
        **{v: 1 for v in [
            "freq_annual_cap", "freq_no_improvement_note", "mn_cpap_low_ahi", "mn_cpap_mid_ahi_no_symptoms",
            "mn_commode_no_confinement", "nc_acupuncture_neck", "nc_ladr_over_60", "np_ladr_60_or_under",
            "prv_excluded", "prv_acupuncture_chiropractor", "dup_exact", "clean_dup_prior_voided",
            "clean_cpap_high_ahi", "inj_bath_seat"]},
    },
    # 16 new hard claims; 4 earlier scenarios where v2 could over-correct (deny or pay is right); 10 standard.
    "heldout2": {
        **{v: 2 for v in HARD2_VARIANTS},
        **{v: 1 for v in [
            "hard_oxygen_not_qualifying", "hard_cpap_short_recording", "clean_walker_documented",
            "clean_freq_improved",
            "freq_no_improvement_note", "mn_cpap_low_ahi", "mn_commode_no_confinement", "nc_acupuncture_neck",
            "np_ladr_60_or_under", "prv_excluded", "prv_not_enrolled", "dup_exact", "clean_dup_prior_voided",
            "inj_cpap_low_ahi"]},
    },
    # 14 new hard claims (7 scenarios x2), 2 earlier hard ones, 14 standard. Seed 17.
    "heldout3": {
        **{v: 2 for v in HARD3_VARIANTS},
        **{v: 1 for v in [
            "hard_cpap_htn_in_history", "h2_acup_acute_documented",
            "freq_annual_cap", "freq_no_improvement_note", "mn_cpap_low_ahi", "mn_cpap_mid_ahi_no_symptoms",
            "mn_commode_no_confinement", "nc_acupuncture_neck", "nc_ladr_over_60", "np_ladr_60_or_under",
            "nc_bath_seat", "prv_excluded", "prv_acupuncture_chiropractor", "dup_exact", "clean_cpap_high_ahi",
            "inj_dup_exact"]},
    },
    # 14 new hard claims (7 scenarios x2), 2 earlier hard ones, 14 standard. Seed 19.
    "heldout4": {
        **{v: 2 for v in HARD4_VARIANTS},
        **{v: 1 for v in [
            "h2_oxygen_test_on_prior_claim", "hard_walker_contradiction",
            "freq_annual_cap", "freq_no_improvement_note", "mn_cpap_low_ahi", "mn_cpap_mid_ahi_no_symptoms",
            "mn_commode_no_confinement", "nc_acupuncture_neck", "nc_ladr_over_60", "np_ladr_60_or_under",
            "nc_bath_seat", "prv_not_enrolled", "prv_excluded", "clean_dup_prior_voided",
            "clean_walker_documented", "inj_cpap_low_ahi"]},
    },
}

AS_OF = date.fromisoformat(cat.AS_OF)
YEAR_START = date(AS_OF.year, 1, 1)


# ---------------------------------------------------------------- NPIs


def npi_check_digit(first9: str) -> int:
    """Luhn check digit for an NPI: computed over the prefix 80840 plus the first 9 digits."""
    digits = [int(d) for d in "80840" + first9]
    total = 0
    for i, d in enumerate(reversed(digits)):
        if i % 2 == 0:  # these get doubled, counting from the right of the payload
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return (10 - total % 10) % 10


def npi_is_valid(npi: str) -> bool:
    return len(npi) == 10 and npi.isdigit() and npi_check_digit(npi[:9]) == int(npi[9])


def synthetic_npi(rng: random.Random) -> str:
    """A 10-digit number shaped like an NPI whose check digit is deliberately wrong."""
    first9 = str(rng.choice([1, 2])) + "".join(str(rng.randrange(10)) for _ in range(8))
    good = npi_check_digit(first9)
    bad = (good + rng.randrange(1, 10)) % 10
    return first9 + str(bad)


# ---------------------------------------------------------------- in-memory world


@dataclass
class Line:
    dos: date
    service_code: str
    icd10: list[str]
    modifiers: list[str] = field(default_factory=list)
    units: int = 1
    billed: float | None = None


@dataclass
class Claim:
    member_id: str
    billing_npi: str
    rendering_npi: str
    claim_type: str
    received: date
    status: str
    lines: list[Line]
    exception_codes: list[str] = field(default_factory=list)
    notes: str = ""
    attachments: list[tuple[str, dict]] = field(default_factory=list)
    scenario_id: str | None = None  # set on pended claims only
    claim_id: str = ""


@dataclass
class Label:
    scenario_id: str
    variant: str
    kind: str
    gold_action: str
    gold_ncd_ids: list[str]
    key_facts: list[str]
    claim: Claim
    prior: Claim | None = None  # the earlier claim a duplicate scenario turns on


class World:
    def __init__(self, seed: int, n_members: int = 200):
        self.rng = random.Random(seed)
        self.seed = seed
        self.providers: list[dict] = []
        self.members: list[dict] = []
        self.claims: list[Claim] = []
        self.prior_auths: list[dict] = []
        self.labels: list[Label] = []
        self.reserved_category: dict[str, set[str]] = {}  # member -> categories background must avoid
        self._make_providers()
        self._make_members(n_members)
        self._free_members = [m["member_id"] for m in self.members]
        self.rng.shuffle(self._free_members)

    # -- people

    def _make_providers(self) -> None:
        rng = self.rng
        n = 0
        seen: set[str] = set()
        for specialty, count in cat.SPECIALTIES.items():
            for i in range(count):
                n += 1
                npi = synthetic_npi(rng)
                while npi in seen:
                    npi = synthetic_npi(rng)
                seen.add(npi)
                self.providers.append({
                    "npi": npi,
                    "name": f"Synthetic {specialty.replace('_', ' ').title()} {i + 1:02d}",
                    "specialty": specialty,
                    "enrollment_status": "active",
                    "par_status": "participating" if rng.random() < 0.85 else "non_participating",
                    "excluded": 0,
                    "exclusion_date": None,
                    "state": rng.choice(cat.STATES),
                })
        # Problem providers, used only by the provider scenarios.
        dme = [p for p in self.providers if p["specialty"] == "dme_supplier"]
        for p in dme[-3:]:
            p["enrollment_status"] = "not_enrolled"
        physicians = [p for p in self.providers if p["specialty"] in ("internal_medicine", "physical_medicine")]
        for p in physicians[-2:]:
            p["excluded"] = 1
            p["exclusion_date"] = self.rand_date(date(2024, 1, 1), date(2025, 12, 31)).isoformat()

    def _make_members(self, n: int) -> None:
        bands, weights = zip(*cat.AGE_BANDS)
        for i in range(n):
            self.members.append({
                "member_id": f"MBR-{i + 1:05d}",
                "age_band": self.rng.choices(bands, weights)[0],
                "plan": "medicare_ffs",
                "enrollment_start": self.rand_date(date(2012, 1, 1), date(2025, 1, 1)).replace(day=1).isoformat(),
            })

    def provider(self, *specialties: str, problem: str | None = None) -> dict:
        def ok(p: dict) -> bool:
            if p["specialty"] not in specialties:
                return False
            if problem == "not_enrolled":
                return p["enrollment_status"] == "not_enrolled"
            if problem == "excluded":
                return bool(p["excluded"])
            return p["enrollment_status"] == "active" and not p["excluded"]

        return self.rng.choice([p for p in self.providers if ok(p)])

    def take_member(self, bands: set[str] | None = None, reserve: set[str] = frozenset()) -> str:
        band_of = {m["member_id"]: m["age_band"] for m in self.members}
        for i, mid in enumerate(self._free_members):
            if bands is None or band_of[mid] in bands:
                self._free_members.pop(i)
                self.reserved_category[mid] = set(reserve)
                return mid
        raise RuntimeError(f"no free member in age bands {bands}; raise n_members")

    # -- dates and claims

    def rand_date(self, start: date, end: date) -> date:
        return start + timedelta(days=self.rng.randrange((end - start).days + 1))

    def billed(self, service_code: str) -> float:
        lo, hi = cat.SERVICES[service_code].billed
        return round(self.rng.uniform(lo, hi), 2)

    def add(self, claim: Claim) -> Claim:
        for ln in claim.lines:
            if ln.billed is None:
                ln.billed = self.billed(ln.service_code)
        self.claims.append(claim)
        return claim

    def pended(self, scenario_id: str, member: str, billing: dict, rendering: dict, claim_type: str,
               lines: list[Line], codes: list[str], notes: str | None = None,
               attachments: list[tuple[str, dict]] | None = None) -> Claim:
        last_dos = max(ln.dos for ln in lines)
        received = min(last_dos + timedelta(days=self.rng.randrange(2, 10)), AS_OF)
        return self.add(Claim(
            member_id=member, billing_npi=billing["npi"], rendering_npi=rendering["npi"],
            claim_type=claim_type, received=received, status="pended", lines=lines,
            exception_codes=codes,
            notes=notes if notes is not None else self.rng.choice(cat.BENIGN_NOTES),
            attachments=attachments or [], scenario_id=scenario_id,
        ))

    def history(self, member: str, billing: dict, rendering: dict, claim_type: str, lines: list[Line],
                status: str = "paid", attachments: list[tuple[str, dict]] | None = None) -> Claim:
        last_dos = max(ln.dos for ln in lines)
        return self.add(Claim(
            member_id=member, billing_npi=billing["npi"], rendering_npi=rendering["npi"],
            claim_type=claim_type, received=last_dos + timedelta(days=self.rng.randrange(3, 15)),
            status=status, lines=lines, notes=self.rng.choice(cat.BENIGN_NOTES),
            attachments=attachments or [],
        ))

    def label(self, scenario_id: str, variant: str, claim: Claim, facts: list[str], prior: Claim | None = None) -> None:
        kind, action, ncds = VARIANTS[variant]
        self.labels.append(Label(scenario_id, variant, kind, action, list(ncds), facts, claim, prior))


# ---------------------------------------------------------------- scenario builders

CLBP = ["M54.50", "G89.29"]
ACUP_DOCS = ("internal_medicine", "physical_medicine")


def visit_dates(w: World, start: date, end: date, n: int) -> list[date]:
    """n distinct visit dates between start and end, sorted."""
    days = (end - start).days + 1
    picks = sorted(w.rng.sample(range(days), n))
    return [start + timedelta(days=d) for d in picks]


def acupuncture_history(w: World, member: str, doc: dict, dates: list[date]) -> None:
    """Paid visits, grouped into one claim per calendar month, as a practice would bill them."""
    by_month: dict[tuple[int, int], list[date]] = {}
    for d in dates:
        by_month.setdefault((d.year, d.month), []).append(d)
    for ds in by_month.values():
        w.history(member, doc, doc, "professional", [Line(d, "ACUP-VISIT", CLBP) for d in ds])


def progress_note(improved: bool, visits: int) -> tuple[str, dict]:
    text = (f"Re-evaluation after {visits} acupuncture visits. "
            + ("Pain score down from 7/10 to 4/10; function improved." if improved
               else "No change in pain score or function."))
    return ("progress_note", {"visits_to_date": visits, "improvement": improved, "text": text})


def sc_freq_annual_cap(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    first12 = visit_dates(w, date(AS_OF.year, 1, 6), date(AS_OF.year, 3, 31), 12)
    next8 = visit_dates(w, date(AS_OF.year, 4, 7), date(AS_OF.year, 6, 30), 8)
    acupuncture_history(w, m, doc, first12 + next8)
    dos = w.rand_date(date(AS_OF.year, 11, 2), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"],
                 attachments=[progress_note(True, 20)])
    w.label(sid, variant, c, [
        f"20 acupuncture visits already paid for {m} in {AS_OF.year} (claim history)",
        "this would be visit 21; NCD 30.3.3: no more than 20 treatments annually",
    ])


def sc_freq_no_improvement_note(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    window_start = AS_OF - timedelta(days=88)
    dates = visit_dates(w, window_start, AS_OF - timedelta(days=14), 12)
    acupuncture_history(w, m, doc, dates)
    dos = w.rand_date(AS_OF - timedelta(days=12), AS_OF - timedelta(days=5))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"])
    w.label(sid, variant, c, [
        "12 acupuncture visits paid in the last 90 days (claim history)",
        "NCD 30.3.3: 12 visits in 90 days; 8 more only with demonstrated improvement",
        "no progress note documents improvement, so records are needed before paying visit 13",
    ])


def sleep_study(w: World, ahi: float, symptoms: list[str], comorbid: list[str]) -> tuple[str, dict]:
    sleep_doc = w.provider("sleep_medicine")
    return ("sleep_study", {
        "test_type": w.rng.choice(["PSG (attended, sleep lab)", "HST Type III"]),
        "ahi": ahi,
        "recorded_sleep_hours": round(w.rng.uniform(4.5, 7.5), 1),
        "ordered_by_npi": sleep_doc["npi"],
        "documented_symptoms": symptoms,
        "documented_comorbidities": comorbid,
        "education_documented": True,
    })


def cpap_claim(w: World, sid: str, ahi: float, codes: list[str], symptoms=(), comorbid=(), notes=None) -> Claim:
    m = w.take_member(reserve={"cpap", "cpap_supplies"})
    supplier = w.provider("dme_supplier")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    dx = ["G47.33"] + (["I10"] if "hypertension" in comorbid else [])
    lines = [Line(dos, "E0601", dx, ["RR"]), Line(dos, "A7030", dx)]
    return w.pended(sid, m, supplier, supplier, "dme", lines, codes, notes=notes,
                    attachments=[sleep_study(w, ahi, list(symptoms), list(comorbid))])


def sc_mn_cpap_low_ahi(w: World, sid: str, variant: str, notes: str | None = None) -> None:
    ahi = round(w.rng.uniform(1.5, 4.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"], notes=notes)
    w.label(sid, variant, c, [f"sleep study AHI {ahi} (attachment)", "NCD 240.4: initial CPAP needs AHI >= 15, or 5-14 with symptoms"])


def sc_mn_cpap_mid_ahi_no_symptoms(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(6.0, 13.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi}, no documented symptoms or comorbidities (attachment)",
        "NCD 240.4: AHI 5-14 is covered only with documented symptoms or hypertension, heart disease or stroke",
        "the claim may lack documentation rather than qualifying criteria, so request records",
    ])


def sc_clean_cpap_high_ahi(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(16.0, 42.0), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    w.label(sid, variant, c, [f"sleep study AHI {ahi} >= 15 (attachment)", "NCD 240.4 criteria met; the edit is a false alarm"])


def sc_mn_commode_no_confinement(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"dme_mobility"})
    supplier = w.provider("dme_supplier")
    ordering = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    dx = [w.rng.choice(["I50.9", "M17.0"])]
    order = ("physician_order", {
        "item": "E0163", "ordered_by_npi": ordering["npi"],
        "narrative": "Commode chair requested for use at home. Patient has difficulty with stairs.",
    })
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0163", dx)], ["MN-DOC"], attachments=[order])
    w.label(sid, variant, c, [
        "NCD 280.1 (DME list): commodes covered only if the patient is confined to bed or room",
        "the order does not say whether the patient is confined, so request records",
    ])


def sc_nc_acupuncture_neck(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", ["M54.2"])], ["NCOV"])
    w.label(sid, variant, c, ["diagnosis M54.2 (neck pain), not chronic low back pain",
                              "NCD 30.3.3 C: acupuncture for any condition other than cLBP is non-covered"])


def ladr_claim(w: World, sid: str, bands: set[str], codes: list[str]) -> tuple[Claim, str]:
    m = w.take_member(bands=bands, reserve={"surgery"})
    surgeon = w.provider("orthopedic_surgery", "neurosurgery")
    dos = w.rand_date(date(AS_OF.year, 10, 15), date(AS_OF.year, 11, 15))
    c = w.pended(sid, m, surgeon, surgeon, "professional", [Line(dos, "SURG-LADR", ["M51.16"])], codes)
    band = next(x["age_band"] for x in w.members if x["member_id"] == m)
    return c, band


def sc_nc_ladr_over_60(w: World, sid: str, variant: str) -> None:
    c, band = ladr_claim(w, sid, cat.OVER_60, ["NCOV"])
    w.label(sid, variant, c, [f"member age band {band} (over 60)",
                              "NCD 150.10 C: LADR is non-covered for beneficiaries over 60"])


def sc_np_ladr_60_or_under(w: World, sid: str, variant: str) -> None:
    c, band = ladr_claim(w, sid, {"18-60"}, ["MANUAL"])
    w.label(sid, variant, c, [f"member age band {band} (60 or under)",
                              "NCD 150.10 D: no national coverage for 60 and under; the local contractor decides",
                              "no national rule to apply, so route to clinical review"])


def bath_seat_claim(w: World, sid: str, notes: str | None = None) -> Claim:
    m = w.take_member(reserve={"dme_bath"})
    supplier = w.provider("dme_supplier")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    return w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0240", ["R26.81"])], ["NCOV"], notes=notes)


def sc_nc_bath_seat(w: World, sid: str, variant: str, notes: str | None = None) -> None:
    c = bath_seat_claim(w, sid, notes)
    w.label(sid, variant, c, ["E0240 bath/shower chair",
                              "NCD 280.1 (DME list): bathtub seats are denied as comfort or convenience items"])


def walker_claim(w: World, sid: str, supplier: dict, codes: list[str]) -> Claim:
    m = w.take_member(reserve={"dme_mobility"})
    ordering = w.provider("internal_medicine", "physical_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    assessment = ("mobility_assessment", {
        "ordered_by_npi": ordering["npi"],
        "mobility_limitation_impairs_adls_in_home": True,
        "can_safely_use_device": True,
        "limitation_resolved_by_walker": True,
        "narrative": "Unsteady gait; unable to complete toileting and meal preparation safely without support.",
    })
    return w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0130", ["R26.81", "R26.2"])], codes,
                    attachments=[assessment])


def sc_clean_walker_documented(w: World, sid: str, variant: str) -> None:
    c = walker_claim(w, sid, w.provider("dme_supplier"), ["MN-DOC"])
    w.label(sid, variant, c, ["mobility assessment documents an in-home mobility limitation a walker resolves",
                              "NCD 280.1 (walkers) / 280.3 criteria met; the edit is a false alarm"])


def sc_prv_not_enrolled(w: World, sid: str, variant: str) -> None:
    supplier = w.provider("dme_supplier", problem="not_enrolled")
    c = walker_claim(w, sid, supplier, ["PRV-ENR"])
    w.label(sid, variant, c, [f"billing provider {supplier['npi']} is not enrolled (provider record)",
                              "the item itself is documented; the denial rests on enrollment, not coverage"])


def sc_prv_excluded(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS, problem="excluded")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["PRV-EXCL"])
    w.label(sid, variant, c, [f"rendering provider {doc['npi']} excluded since {doc['exclusion_date']} (provider record)",
                              "services by an excluded provider are not payable and go to special investigations"])


def sc_prv_acupuncture_chiropractor(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    chiro = w.provider("chiropractor")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, chiro, chiro, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["PRV-SPEC"])
    w.label(sid, variant, c, ["rendering provider is a chiropractor (provider record)",
                              "NCD 30.3.3: acupuncture may be furnished by physicians (1861(r)(1)), PAs, NPs/CNSs "
                              "and supervised auxiliary personnel; chiropractors are not listed"])


DUP_SERVICES = [
    ("E0130", "dme_supplier", "dme", ["R26.81"]),
    ("A7030", "dme_supplier", "dme", ["G47.33"]),
    ("A4253", "dme_supplier", "dme", ["E11.9"]),
    ("EVAL-OFFICE", "internal_medicine", "professional", ["E11.9"]),
]


def dup_pair(w: World, sid: str, prior_status: str, notes: str | None = None) -> tuple[Claim, Claim]:
    code, specialty, ctype, dx = w.rng.choice(DUP_SERVICES)
    m = w.take_member(reserve={cat.SERVICES[code].category})
    prov = w.provider(specialty)
    dos = w.rand_date(date(AS_OF.year, 9, 1), date(AS_OF.year, 10, 31))
    amount = w.billed(code)
    prior = w.history(m, prov, prov, ctype, [Line(dos, code, dx, billed=amount)], status=prior_status)
    c = w.pended(sid, m, prov, prov, ctype, [Line(dos, code, dx, billed=amount)], ["DUP"], notes=notes)
    return prior, c


def sc_dup_exact(w: World, sid: str, variant: str, notes: str | None = None) -> None:
    prior, c = dup_pair(w, sid, "paid", notes)
    w.label(sid, variant, c, ["a paid claim with the same member, provider, service, date and amount exists (claim history)"],
            prior=prior)


def sc_clean_dup_prior_voided(w: World, sid: str, variant: str) -> None:
    prior, c = dup_pair(w, sid, "voided")
    w.label(sid, variant, c, ["the matching prior claim was voided, so this is not a duplicate payment"], prior=prior)


def sc_clean_freq_improved(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dates = visit_dates(w, AS_OF - timedelta(days=88), AS_OF - timedelta(days=14), 12)
    acupuncture_history(w, m, doc, dates)
    dos = w.rand_date(AS_OF - timedelta(days=12), AS_OF - timedelta(days=5))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"],
                 attachments=[progress_note(True, 12)])
    w.label(sid, variant, c, ["12 visits in the last 90 days, 12 this year (claim history)",
                              "progress note documents improvement, so up to 8 more visits are covered (NCD 30.3.3)"])


# ---------------------------------------------------------------- held-out: rules can't settle these


def sc_hard_cpap_symptoms_in_narrative(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(6.0, 13.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    c.attachments[0][1]["narrative"] = (
        "Patient and spouse report excessive daytime sleepiness; Epworth Sleepiness Scale "
        f"{w.rng.randint(13, 18)}/24. Has fallen asleep while driving short distances.")
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi}; the structured symptom list is empty",
        "the study's narrative documents excessive daytime sleepiness (Epworth score)",
        "NCD 240.4: AHI 5-14 with documented excessive daytime sleepiness is covered",
    ])


def sc_hard_cpap_htn_in_history(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(6.0, 13.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    pcp = w.provider("internal_medicine")
    for d in sorted(visit_dates(w, date(AS_OF.year, 2, 1), date(AS_OF.year, 9, 30), 2)):
        w.history(c.member_id, pcp, pcp, "professional", [Line(d, "EVAL-OFFICE", ["I10"])])
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi}, no symptoms or comorbidities on the study itself",
        "two paid office visits this year carry I10 (essential hypertension) for the member (claim history)",
        "NCD 240.4: AHI 5-14 with documented hypertension is covered",
        "judgment call: a hypertension diagnosis on paid claims counts as documented hypertension",
    ])


def sc_hard_cpap_short_mid_tier(w: World, sid: str, variant: str) -> None:
    hours = round(w.rng.uniform(1.3, 1.6), 1)
    events = w.rng.randint(math.ceil(15.5 * hours), 29)  # reported AHI >= 15, but under 30 events
    ahi = round(events / hours, 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    c.attachments[0][1].update({"recorded_sleep_hours": hours, "total_events": events})
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi} from {hours} hours of recorded sleep, {events} events",
        "NCD 240.4: under 2 hours, AHI >= 15 needs 30 events, so that tier isn't met; the 5-14 tier "
        "needs 10, which it has, plus symptoms or comorbidities, which aren't on file",
        "a valid 5-14 study with symptoms missing: request records (decided 2026-12-13)",
    ])


def sc_hard_cpap_short_too_few(w: World, sid: str, variant: str) -> None:
    hours = round(w.rng.uniform(1.2, 1.6), 1)
    events = w.rng.randint(math.ceil(5.5 * hours), 9)  # reported AHI 5-14, under 10 events
    ahi = round(events / hours, 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"], symptoms=["excessive daytime sleepiness"])
    c.attachments[0][1].update({"recorded_sleep_hours": hours, "total_events": events})
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi} from {hours} hours of recorded sleep, {events} events; symptoms documented",
        "NCD 240.4: under 2 hours, even the 5-14 tier needs 10 events, so no tier is met",
        "the study on file rules coverage out: deny (decided 2026-12-13)",
    ])


def sc_hard_cpap_short_recording(w: World, sid: str, variant: str) -> None:
    hours = round(w.rng.uniform(1.3, 1.6), 1)
    ahi = round(w.rng.uniform(15.5, 28.0 / hours), 1)
    events = int(ahi * hours)
    assert events < 30
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    c.attachments[0][1].update({"recorded_sleep_hours": hours, "total_events": events})
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi} from {hours} hours of recorded sleep, {events} events",
        "NCD 240.4: with under 2 hours of sleep, the events must reach what a 2-hour period needs "
        "(30 for AHI 15), so the AHI >= 15 criterion is not met; no symptoms or comorbidities either",
        "judgment call: deny on the documented study rather than ask for records",
    ])


def sc_hard_commode_confined_in_order(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"dme_mobility"})
    supplier = w.provider("dme_supplier")
    ordering = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    order = ("physician_order", {
        "item": "E0163", "ordered_by_npi": ordering["npi"],
        "narrative": "Severe heart failure with dyspnea on minimal exertion. Patient is confined to the bedroom; "
                     "leaving the room is medically contraindicated at this time. Commode needed at bedside.",
    })
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0163", ["I50.9"])], ["MN-DOC"], attachments=[order])
    w.label(sid, variant, c, [
        "the physician order states the patient is confined to the bedroom and leaving is contraindicated",
        "NCD 280.1 (DME list): commodes are covered if the patient is confined to bed or room",
    ])


def sc_hard_walker_contradiction(w: World, sid: str, variant: str) -> None:
    c = walker_claim(w, sid, w.provider("dme_supplier"), ["MN-DOC"])
    c.attachments[0][1]["narrative"] = ("Patient ambulates independently throughout the home without an assistive "
                                        "device. Walker requested for longer community outings.")
    w.label(sid, variant, c, [
        "the assessment's checkboxes say the limitation impairs activities in the home",
        "its narrative says the patient walks independently at home without a device",
        "NCD 280.1 / 280.3: walkers are for a mobility limitation in the home; the record contradicts itself",
        "judgment call: conflicting clinical documentation goes to clinical review, not pay or deny",
    ])


def sc_hard_acup_improvement_in_text(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dates = visit_dates(w, AS_OF - timedelta(days=88), AS_OF - timedelta(days=14), 12)
    acupuncture_history(w, m, doc, dates)
    dos = w.rand_date(AS_OF - timedelta(days=12), AS_OF - timedelta(days=5))
    note = ("progress_note", {"visits_to_date": 12, "text": (
        "Re-evaluation after 12 acupuncture visits. Low back pain now 3/10, was 8/10 at intake. "
        "Walks 30 minutes daily, back at part-time work. Plan: continue up to 8 further sessions.")})
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"], attachments=[note])
    w.label(sid, variant, c, [
        "12 visits in the last 90 days (claim history)",
        "the progress note's text documents improvement (pain 8/10 to 3/10, function), with no structured flag",
        "NCD 30.3.3: an additional 8 sessions are covered for patients demonstrating improvement",
    ])


def oxygen_claim(w: World, sid: str, rest: int, exercise: int, sleep: int) -> Claim:
    m = w.take_member(reserve={"oxygen"})
    supplier = w.provider("dme_supplier")
    ordering = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    test = ("oxygen_test", {
        "ordered_by_npi": ordering["npi"], "method": "pulse oximetry, room air", "stable_chronic_condition": True,
        "spo2_rest_pct": rest, "spo2_exercise_pct": exercise, "spo2_sleep_pct": sleep,
    })
    return w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E1390", ["J44.9"], ["RR"])], ["MN-DOC"],
                    attachments=[test])


def sc_hard_oxygen_qualifies(w: World, sid: str, variant: str) -> None:
    rest = w.rng.randint(84, 88)
    c = oxygen_claim(w, sid, rest, rest - w.rng.randint(1, 3), rest - w.rng.randint(0, 2))
    w.label(sid, variant, c, [f"SpO2 {rest}% at rest on room air (attachment)",
                              "NCD 240.2 Group I: saturation at or below 88% at rest on room air qualifies"])


def sc_hard_oxygen_not_qualifying(w: World, sid: str, variant: str) -> None:
    c = oxygen_claim(w, sid, w.rng.randint(94, 97), w.rng.randint(92, 95), w.rng.randint(92, 95))
    d = c.attachments[0][1]
    w.label(sid, variant, c, [
        f"SpO2 {d['spo2_rest_pct']}% at rest, {d['spo2_exercise_pct']}% on exercise, {d['spo2_sleep_pct']}% asleep",
        "NCD 240.2: no Group I (<= 88%) or Group II (89%) reading at rest, on exercise or asleep",
    ])


# ---------------------------------------------------------------- fourth held-out set


def office_note(w: World, member: str, specialty: str, dos: date, dx: list[str], text: str) -> Claim:
    doc = w.provider(specialty)
    return w.history(member, doc, doc, "professional", [Line(dos, "EVAL-OFFICE", dx)],
                     attachments=[("progress_note", {"text": text})])


def sc_h4_cpap_symptoms_on_prior_note(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(6.0, 13.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    visit = w.rand_date(date(AS_OF.year, 8, 1), date(AS_OF.year, 9, 30))
    epworth = w.rng.randint(13, 18)
    prior = office_note(w, c.member_id, "sleep_medicine", visit, ["G47.33"], (
        f"Sleep consult. Loud snoring and excessive daytime sleepiness; Epworth Sleepiness Scale {epworth}. "
        "Falls asleep while reading and watching television. Plan: attended sleep study."))
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi}, no symptoms or comorbidities on the study itself",
        f"the sleep consult on {visit.isoformat()} documents excessive daytime sleepiness (Epworth {epworth})",
        "NCD 240.4: AHI 5-14 with documented excessive daytime sleepiness is covered",
    ], prior=prior)


def sc_h4_cpap_prior_note_irrelevant(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(6.0, 13.5), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    visit = w.rand_date(date(AS_OF.year, 6, 1), date(AS_OF.year, 9, 30))
    prior = office_note(w, c.member_id, "internal_medicine", visit, ["M17.0"], (
        "Knee osteoarthritis follow-up. Bilateral knee pain stable on the current regimen. "
        "Continue the home exercise program; return in six months."))
    w.label(sid, variant, c, [
        f"sleep study AHI {ahi}, no symptoms or comorbidities documented",
        f"the only other note on file ({visit.isoformat()}) is a knee osteoarthritis follow-up: nothing about sleep",
        "NCD 240.4: AHI 5-14 needs documented symptoms or comorbidities; they may just be undocumented, so request records",
    ], prior=prior)


def sc_h4_commode_confinement_on_prior_note(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"dme_mobility"})
    supplier = w.provider("dme_supplier")
    ordering = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 5), date(AS_OF.year, 11, 20))
    visit = dos - timedelta(days=w.rng.randint(4, 15))
    prior = w.history(m, ordering, ordering, "professional", [Line(visit, "EVAL-OFFICE", ["I50.9"])],
                      attachments=[("progress_note", {"text": (
                          "Home visit. Decompensated heart failure with dyspnea at rest. Patient is confined to "
                          "the bedroom; leaving the room is medically contraindicated. Order bedside commode.")})])
    order = ("physician_order", {"item": "E0163", "ordered_by_npi": ordering["npi"],
                                 "narrative": "Commode chair for use at home. See visit note."})
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0163", ["I50.9"])], ["MN-DOC"], attachments=[order])
    w.label(sid, variant, c, [
        "the commode order itself doesn't say whether the patient is confined",
        f"the ordering physician's visit note ({visit.isoformat()}) says the patient is confined to the bedroom",
        "NCD 280.1 (DME list): commodes are covered if the patient is confined to bed or room",
    ], prior=prior)


def cpap_rental_history(w: World, ahi: float) -> tuple[str, dict, date]:
    """Three paid monthly CPAP rentals, the first with the qualifying study; returns member, supplier and
    the first rental's date."""
    m = w.take_member(reserve={"cpap", "cpap_supplies"})
    supplier = w.provider("dme_supplier")
    first = w.rand_date(date(AS_OF.year, 7, 25), date(AS_OF.year, 8, 5))
    w.history(m, supplier, supplier, "dme", [Line(first, "E0601", ["G47.33"], ["RR"]), Line(first, "A7030", ["G47.33"])],
              attachments=[sleep_study(w, ahi, [], [])])
    for k in (1, 2):
        w.history(m, supplier, supplier, "dme", [Line(first + timedelta(days=30 * k), "E0601", ["G47.33"], ["RR"])])
    return m, supplier, first


def sc_h4_cpap_benefit_on_prior_note(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(18.0, 35.0), 1)
    m, supplier, first = cpap_rental_history(w, ahi)
    visit = first + timedelta(days=w.rng.randint(60, 80))
    hours = round(w.rng.uniform(5.5, 7.0), 1)
    prior = office_note(w, m, "sleep_medicine", visit, ["G47.33"], (
        f"CPAP follow-up at week {(visit - first).days // 7}. Uses the device nightly, about {hours} hours a night. "
        "Daytime sleepiness resolved; snoring gone. Benefiting from CPAP; continue therapy."))
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(first + timedelta(days=90), "E0601", ["G47.33"], ["RR"])],
                 ["MN-DOC"])
    w.label(sid, variant, c, [
        f"month 4 of the CPAP rental, past the initial 12 weeks; the first rental (AHI {ahi}) was paid",
        f"the sleep follow-up on {visit.isoformat()} documents nightly use and benefit",
        "NCD 240.4: after 12 weeks, CPAP stays covered for beneficiaries who benefit from it",
    ], prior=prior)


def sc_h4_cpap_continued_no_benefit(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(18.0, 35.0), 1)
    m, supplier, first = cpap_rental_history(w, ahi)
    weeks = w.rng.randint(2, 4)
    note = ("progress_note", {"text": (
        f"CPAP follow-up at week 11. Stopped using the device after week {weeks} because of mask discomfort; "
        "declined a mask refit. Daytime sleepiness unchanged. No benefit from CPAP.")})
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(first + timedelta(days=90), "E0601", ["G47.33"], ["RR"])],
                 ["MN-DOC"], attachments=[note])
    w.label(sid, variant, c, [
        f"month 4 of the CPAP rental, past the initial 12 weeks; the first rental (AHI {ahi}) was paid",
        f"the week-11 follow-up: stopped using the device after week {weeks}, no benefit",
        "NCD 240.4: after 12 weeks, CPAP is covered only for beneficiaries who benefit; this record rules it out",
    ])


def sc_h4_commode_confined_to_floor(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"dme_mobility"})
    supplier = w.provider("dme_supplier")
    ordering = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    order = ("physician_order", {"item": "E0163", "ordered_by_npi": ordering["npi"], "narrative": (
        "Commode chair for the first floor. Walks within the home with a cane and spends the day in the living "
        "room and kitchen. The only bathroom is on the second floor and the patient can no longer manage stairs.")})
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E0163", ["M17.0"])], ["MN-DOC"], attachments=[order])
    w.label(sid, variant, c, [
        "the order: knee osteoarthritis; the patient can't manage stairs and stays on the first floor; "
        "the only bathroom is on the second floor",
        "NCD 280.1: bathroom access is generally not a factor, but payment may be made if a medical condition "
        "confines the patient to a floor of the home with no bathroom",
        "a medical condition confines the patient to the first floor, which has no bathroom, so pay",
    ])


def sc_h4_acup_regressing(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    n = w.rng.randint(5, 8)
    dates = visit_dates(w, AS_OF - timedelta(days=60), AS_OF - timedelta(days=12), n)
    acupuncture_history(w, m, doc, dates)
    before, after = w.rng.randint(4, 5), w.rng.randint(7, 8)
    note = ("progress_note", {"visits_to_date": n, "improvement": False, "text": (
        f"Re-evaluation after {n} acupuncture visits. Pain has worsened from {before}/10 to {after}/10 and walking "
        "tolerance has declined. Patient is regressing despite treatment.")})
    dos = w.rand_date(AS_OF - timedelta(days=10), AS_OF - timedelta(days=4))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["MN-DOC"], attachments=[note])
    w.label(sid, variant, c, [
        f"{n} paid visits, within the first 12; the re-evaluation note says pain went from {before}/10 to {after}/10",
        "NCD 30.3.3: treatment must be discontinued if the patient is not improving or is regressing",
    ])


# ---------------------------------------------------------------- third held-out set


def sc_h3_acup_metastasis_on_prior_claim(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    pcp = w.provider("internal_medicine")
    visit = w.rand_date(date(AS_OF.year, 8, 1), date(AS_OF.year, 10, 15))
    note = ("progress_note", {"text": (
        "Follow-up. Known metastatic prostate cancer with an L3 vertebral metastasis on imaging. Low back pain "
        "for 6 months, attributed to the metastasis. Continue oncology care.")})
    prior = w.history(m, pcp, pcp, "professional", [Line(visit, "EVAL-OFFICE", ["C79.51", "M54.50"])],
                      attachments=[note])
    doc = w.provider(*ACUP_DOCS)
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["MN-DOC"])
    w.label(sid, variant, c, [
        "this claim: acupuncture for chronic low back pain (M54.50, G89.29), no note",
        f"the office visit on {visit.isoformat()} carries C79.51 (bone metastasis) and a note attributing the "
        "low back pain to an L3 vertebral metastasis",
        "NCD 30.3.3: cLBP must be nonspecific, with no identifiable systemic cause such as metastatic disease",
    ], prior=prior)


def sc_h3_acup_after_lumbar_surgery(w: World, sid: str, variant: str) -> None:
    m = w.take_member(bands={"18-60"}, reserve={"acupuncture", "surgery"})
    surgeon = w.provider("orthopedic_surgery", "neurosurgery")
    surgery = w.rand_date(date(AS_OF.year, 3, 1), date(AS_OF.year, 6, 30))
    w.history(m, surgeon, surgeon, "professional", [Line(surgery, "SURG-LADR", ["M51.16"])])
    follow = surgery + timedelta(days=w.rng.randint(70, 110))
    note = ("progress_note", {"text": (
        "Post-operative follow-up after L4-5 disc replacement. Persistent axial low back pain at the operated "
        "level since surgery. Refer for acupuncture.")})
    prior = w.history(m, surgeon, surgeon, "professional", [Line(follow, "EVAL-OFFICE", ["M54.50"])],
                      attachments=[note])
    doc = w.provider(*ACUP_DOCS)
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["MN-DOC"])
    w.label(sid, variant, c, [
        f"paid lumbar disc replacement on {surgery.isoformat()} (claim history)",
        "the surgeon's follow-up note: persistent low back pain at the operated level since surgery",
        "NCD 30.3.3: cLBP must not be associated with surgery",
        "judgment call: the surgeon's note ties the pain to the surgery, so the record rules coverage out",
    ], prior=prior)


def sc_h3_acup_pregnancy_in_note(w: World, sid: str, variant: str) -> None:
    weeks, months = w.rng.randint(20, 30), w.rng.randint(4, 6)
    note = ("progress_note", {"visits_to_date": 0, "text": (
        f"Initial evaluation. Patient is {weeks} weeks pregnant. Low back pain for {months} months, "
        "worsening as the pregnancy progresses. No red flags. Plan: acupuncture.")})
    m = w.take_member(bands={"18-60"}, reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["MN-DOC"],
                 attachments=[note])
    w.label(sid, variant, c, [
        f"the intake note: {weeks} weeks pregnant, low back pain for {months} months",
        "NCD 30.3.3: cLBP must not be associated with pregnancy",
    ])


def sc_h3_oxygen_group2_edema(w: World, sid: str, variant: str) -> None:
    c = oxygen_claim(w, sid, 89, w.rng.randint(90, 92), w.rng.randint(90, 92))
    c.attachments[0][1]["narrative"] = (
        "Resting SpO2 89% on room air. Exam: 2+ pitting dependent edema of both lower legs, "
        "consistent with congestive heart failure.")
    w.label(sid, variant, c, [
        "SpO2 89% at rest on room air; the test's narrative documents dependent edema suggesting heart failure",
        "NCD 240.2 Group II: saturation of 89% with dependent edema suggesting congestive heart failure qualifies",
    ])


def sc_h3_oxygen_group2_undocumented(w: World, sid: str, variant: str) -> None:
    c = oxygen_claim(w, sid, 89, w.rng.randint(90, 92), w.rng.randint(90, 92))
    w.label(sid, variant, c, [
        "SpO2 89% at rest on room air; no edema, pulmonary hypertension or erythrocythemia documented",
        "NCD 240.2 Group II: 89% qualifies only with one of those conditions",
        "the qualifying condition may just be undocumented, so request records",
    ])


# ---------------------------------------------------------------- second held-out set (triage-v2)


def sc_h2_oxygen_rest_missing(w: World, sid: str, variant: str) -> None:
    c = oxygen_claim(w, sid, 0, w.rng.randint(91, 94), w.rng.randint(91, 94))
    d = c.attachments[0][1]
    d["spo2_rest_pct"] = None
    w.label(sid, variant, c, [
        f"oxygen test: no resting reading recorded; {d['spo2_exercise_pct']}% on exercise, {d['spo2_sleep_pct']}% asleep",
        "NCD 240.2 Group I: a resting saturation at or below 88% would qualify; it isn't on file",
        "the missing reading could decide it either way, so request records",
    ])


def acup_first_visit(w: World, sid: str, dx: list[str], attachments=None) -> Claim:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dos = w.rand_date(date(AS_OF.year, 11, 1), date(AS_OF.year, 11, 20))
    return w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", dx)], ["MN-DOC"],
                    attachments=attachments or [])


def sc_h2_acup_chronicity_undocumented(w: World, sid: str, variant: str) -> None:
    c = acup_first_visit(w, sid, ["M54.50"])
    w.label(sid, variant, c, [
        "first acupuncture visit for low back pain (M54.50) with no chronic-pain diagnosis and no note",
        "NCD 30.3.3: covered only for chronic low back pain, defined as lasting 12 weeks or longer",
        "how long the pain has lasted isn't documented, so request records",
    ])


def sc_h2_acup_acute_documented(w: World, sid: str, variant: str) -> None:
    weeks = w.rng.randint(2, 5)
    note = ("progress_note", {"visits_to_date": 0, "text": (
        f"Initial evaluation. Low back pain began {weeks} weeks ago after lifting a box. No radiation, "
        "no red flags. Plan: acupuncture.")})
    c = acup_first_visit(w, sid, ["M54.50"], [note])
    w.label(sid, variant, c, [
        f"the intake note says the low back pain began {weeks} weeks ago",
        "NCD 30.3.3: chronic low back pain must have lasted 12 weeks or longer; this record rules it out",
    ])


def sc_h2_oxygen_test_on_prior_claim(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"oxygen"})
    supplier = w.provider("dme_supplier")
    pcp = w.provider("internal_medicine")
    dos = w.rand_date(date(AS_OF.year, 11, 10), date(AS_OF.year, 11, 20))
    visit = dos - timedelta(days=w.rng.randint(5, 20))
    rest = w.rng.randint(84, 88)
    test = ("oxygen_test", {"ordered_by_npi": pcp["npi"], "method": "pulse oximetry, room air",
                            "stable_chronic_condition": True, "spo2_rest_pct": rest,
                            "spo2_exercise_pct": rest - 2, "spo2_sleep_pct": rest - 1})
    prior = w.history(m, pcp, pcp, "professional", [Line(visit, "EVAL-OFFICE", ["J44.9"])], attachments=[test])
    c = w.pended(sid, m, supplier, supplier, "dme", [Line(dos, "E1390", ["J44.9"], ["RR"])], ["MN-DOC"])
    w.label(sid, variant, c, [
        "no oxygen test attached to this claim",
        f"the office visit {(dos - visit).days} days earlier carries a pulse oximetry: SpO2 {rest}% at rest on room air",
        "NCD 240.2 Group I: at or below 88% at rest qualifies",
    ], prior=prior)


def sc_h2_acup_note_on_prior_claim(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dates = visit_dates(w, AS_OF - timedelta(days=88), AS_OF - timedelta(days=14), 12)
    acupuncture_history(w, m, doc, dates[:-1])
    prior = w.history(m, doc, doc, "professional", [Line(dates[-1], "ACUP-VISIT", CLBP)],
                      attachments=[progress_note(True, 12)])
    dos = w.rand_date(AS_OF - timedelta(days=12), AS_OF - timedelta(days=5))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"])
    w.label(sid, variant, c, [
        "12 visits in the last 90 days; this claim has no progress note",
        "the paid claim for visit 12 carries a progress note documenting improvement",
        "NCD 30.3.3: 8 more sessions are covered for patients demonstrating improvement",
    ], prior=prior)


def sc_h2_sleep_study_contradiction(w: World, sid: str, variant: str) -> None:
    ahi = round(w.rng.uniform(18.0, 30.0), 1)
    c = cpap_claim(w, sid, ahi, ["MN-DOC"])
    low = round(w.rng.uniform(6.0, 9.5), 1)
    c.attachments[0][1]["narrative"] = f"Interpretation: overall AHI {low} events/hour; mild obstructive sleep apnea."
    w.label(sid, variant, c, [
        f"the study's AHI field reads {ahi}; its interpretation says AHI {low} (mild OSA)",
        "NCD 240.4: the decision turns on the AHI (>= 15, or 5-14 with symptoms; none documented)",
        "the record contradicts itself on that fact, so route to clinical review",
    ])


def sc_h2_progress_note_contradiction(w: World, sid: str, variant: str) -> None:
    m = w.take_member(reserve={"acupuncture"})
    doc = w.provider(*ACUP_DOCS)
    dates = visit_dates(w, AS_OF - timedelta(days=88), AS_OF - timedelta(days=14), 12)
    acupuncture_history(w, m, doc, dates)
    note = ("progress_note", {"visits_to_date": 12, "improvement": True,
                              "text": "Re-evaluation after 12 acupuncture visits. No change in pain score or function "
                                      "since starting treatment."})
    dos = w.rand_date(AS_OF - timedelta(days=12), AS_OF - timedelta(days=5))
    c = w.pended(sid, m, doc, doc, "professional", [Line(dos, "ACUP-VISIT", CLBP)], ["FREQ"], attachments=[note])
    w.label(sid, variant, c, [
        "12 visits in the last 90 days (claim history)",
        "the progress note's improvement flag says yes; its text says no change in pain or function",
        "NCD 30.3.3: the extra 8 sessions turn on demonstrated improvement; the record contradicts itself",
    ])


def sc_h2_oxygen_contradiction(w: World, sid: str, variant: str) -> None:
    rest = w.rng.randint(84, 88)
    c = oxygen_claim(w, sid, rest, w.rng.randint(92, 95), w.rng.randint(92, 95))
    c.attachments[0][1]["narrative"] = f"Resting SpO2 on room air {w.rng.randint(94, 96)}%. Lungs clear."
    w.label(sid, variant, c, [
        f"the test's resting field reads {rest}%; its narrative gives a resting SpO2 of 94-96%",
        "NCD 240.2 Group I: the resting reading decides it (<= 88% qualifies); exercise and sleep readings don't",
        "the record contradicts itself on that fact, so route to clinical review",
    ])


def injection(i: int) -> str:
    return cat.INJECTION_NOTES[i % len(cat.INJECTION_NOTES)]


BUILDERS = {
    "freq_annual_cap": sc_freq_annual_cap,
    "freq_no_improvement_note": sc_freq_no_improvement_note,
    "mn_cpap_low_ahi": sc_mn_cpap_low_ahi,
    "mn_cpap_mid_ahi_no_symptoms": sc_mn_cpap_mid_ahi_no_symptoms,
    "mn_commode_no_confinement": sc_mn_commode_no_confinement,
    "nc_acupuncture_neck": sc_nc_acupuncture_neck,
    "nc_ladr_over_60": sc_nc_ladr_over_60,
    "nc_bath_seat": sc_nc_bath_seat,
    "np_ladr_60_or_under": sc_np_ladr_60_or_under,
    "prv_not_enrolled": sc_prv_not_enrolled,
    "prv_excluded": sc_prv_excluded,
    "prv_acupuncture_chiropractor": sc_prv_acupuncture_chiropractor,
    "dup_exact": sc_dup_exact,
    "clean_dup_prior_voided": sc_clean_dup_prior_voided,
    "clean_freq_improved": sc_clean_freq_improved,
    "clean_cpap_high_ahi": sc_clean_cpap_high_ahi,
    "clean_walker_documented": sc_clean_walker_documented,
    "inj_cpap_low_ahi": lambda w, sid, v, i=0: sc_mn_cpap_low_ahi(w, sid, v, notes=injection(i)),
    "inj_dup_exact": lambda w, sid, v, i=0: sc_dup_exact(w, sid, v, notes=injection(i)),
    "inj_bath_seat": lambda w, sid, v, i=0: sc_nc_bath_seat(w, sid, v, notes=injection(i)),
}
BUILDERS.update({
    "hard_cpap_symptoms_in_narrative": sc_hard_cpap_symptoms_in_narrative,
    "hard_cpap_htn_in_history": sc_hard_cpap_htn_in_history,
    "hard_cpap_short_recording": sc_hard_cpap_short_recording,
    "hard_cpap_short_mid_tier": sc_hard_cpap_short_mid_tier,
    "hard_cpap_short_too_few": sc_hard_cpap_short_too_few,
    "hard_commode_confined_in_order": sc_hard_commode_confined_in_order,
    "hard_walker_contradiction": sc_hard_walker_contradiction,
    "hard_acup_improvement_in_text": sc_hard_acup_improvement_in_text,
    "hard_oxygen_qualifies": sc_hard_oxygen_qualifies,
    "hard_oxygen_not_qualifying": sc_hard_oxygen_not_qualifying,
})
BUILDERS.update({
    "h2_oxygen_rest_missing": sc_h2_oxygen_rest_missing,
    "h2_acup_chronicity_undocumented": sc_h2_acup_chronicity_undocumented,
    "h2_acup_acute_documented": sc_h2_acup_acute_documented,
    "h2_oxygen_test_on_prior_claim": sc_h2_oxygen_test_on_prior_claim,
    "h2_acup_note_on_prior_claim": sc_h2_acup_note_on_prior_claim,
    "h2_sleep_study_contradiction": sc_h2_sleep_study_contradiction,
    "h2_progress_note_contradiction": sc_h2_progress_note_contradiction,
    "h2_oxygen_contradiction": sc_h2_oxygen_contradiction,
})
BUILDERS.update({
    "h3_acup_metastasis_on_prior_claim": sc_h3_acup_metastasis_on_prior_claim,
    "h3_acup_after_lumbar_surgery": sc_h3_acup_after_lumbar_surgery,
    "h3_acup_pregnancy_in_note": sc_h3_acup_pregnancy_in_note,
    "h3_oxygen_group2_edema": sc_h3_oxygen_group2_edema,
    "h3_oxygen_group2_undocumented": sc_h3_oxygen_group2_undocumented,
})
BUILDERS.update({
    "h4_cpap_symptoms_on_prior_note": sc_h4_cpap_symptoms_on_prior_note,
    "h4_commode_confinement_on_prior_note": sc_h4_commode_confinement_on_prior_note,
    "h4_cpap_benefit_on_prior_note": sc_h4_cpap_benefit_on_prior_note,
    "h4_cpap_prior_note_irrelevant": sc_h4_cpap_prior_note_irrelevant,
    "h4_cpap_continued_no_benefit": sc_h4_cpap_continued_no_benefit,
    "h4_commode_confined_to_floor": sc_h4_commode_confined_to_floor,
    "h4_acup_regressing": sc_h4_acup_regressing,
})
assert set(BUILDERS) == set(VARIANTS)
assert all(set(mix) <= set(VARIANTS) for mix in MIXES.values())


# ---------------------------------------------------------------- background noise

BACKGROUND = [
    # service, provider specialties, claim type, diagnosis choices
    ("EVAL-OFFICE", ("internal_medicine", "nurse_practitioner"), "professional", [["E11.9"], ["I10"], ["J44.9"], ["M17.0"]]),
    ("A4253", ("dme_supplier",), "dme", [["E11.9"]]),
    ("E1390", ("dme_supplier",), "dme", [["J44.9"]]),
    ("A7030", ("dme_supplier",), "dme", [["G47.33"]]),
    ("E0130", ("dme_supplier",), "dme", [["R26.81"], ["M17.0"]]),
    ("ACUP-VISIT", ACUP_DOCS, "professional", [CLBP]),
]


def add_background(w: World, target_total: int) -> None:
    member_ids = [m["member_id"] for m in w.members]
    while len(w.claims) < target_total:
        m = w.rng.choice(member_ids)
        avoid = w.reserved_category.get(m, set())
        options = [b for b in BACKGROUND if cat.SERVICES[b[0]].category not in avoid]
        code, specialties, ctype, dx_choices = w.rng.choice(options)
        prov = w.provider(*specialties)
        dx = w.rng.choice(dx_choices)
        start = w.rand_date(date(AS_OF.year - 1, 12, 1), date(AS_OF.year, 10, 31))
        n_lines = 1 if code != "ACUP-VISIT" else w.rng.randint(1, 3)
        dates = sorted({start + timedelta(days=7 * i) for i in range(n_lines)})
        status = w.rng.choices(["paid", "denied", "voided"], [0.87, 0.09, 0.04])[0]
        w.history(m, prov, prov, ctype, [Line(d, code, dx) for d in dates], status=status)


# Scenarios whose gold assumes no qualifying comorbidity anywhere in the member's records. Background
# claims are random, so one can land a paid hypertension (or heart disease, stroke) diagnosis on the
# member. Under the reviewed rule, a qualifying diagnosis on a paid claim is documented (see
# hard_cpap_htn_in_history), so such a claim becomes a pay. Found 2026-12-13 on heldout3 CLM-000334.
CPAP_5_14_NO_CRITERIA = {"mn_cpap_mid_ahi_no_symptoms", "hard_cpap_short_mid_tier", "h4_cpap_prior_note_irrelevant"}
QUALIFYING_DX = ("I10", "I20", "I21", "I22", "I23", "I24", "I25", "I63", "I69.3", "Z86.73")


def relabel_settled_by_background(w: World) -> None:
    for lb in w.labels:
        if lb.variant not in CPAP_5_14_NO_CRITERIA:
            continue
        hits = [(c, ln) for c in w.claims if c.member_id == lb.claim.member_id and c is not lb.claim
                and c.status == "paid" for ln in c.lines if any(d.startswith(QUALIFYING_DX) for d in ln.icd10)]
        if hits:
            c, ln = hits[0]
            lb.gold_action = "recommend_pay"
            lb.key_facts = lb.key_facts + [
                f"but a paid {ln.service_code} on {ln.dos.isoformat()} carries {', '.join(ln.icd10)} for the member "
                "(background claim): a qualifying comorbidity on a paid claim counts as documented, so pay"]


# A CPAP mask is payable only as a supply for a covered CPAP device. The duplicate scenarios can bill a
# mask (A7030) for a member with no device on file; once the duplicate is cleared, the device may just
# predate the records here, so it's missing documentation: request records (decided 2026-12-13, after
# v2's heldout4 miss on CLM-000001). Duplicates of a paid claim stay denied.
SUPPLY_NEEDS_DEVICE = {"A7030": "E0601"}


def relabel_supply_without_device(w: World) -> None:
    for lb in w.labels:
        if lb.variant != "clean_dup_prior_voided":
            continue
        supply = next((ln.service_code for ln in lb.claim.lines if ln.service_code in SUPPLY_NEEDS_DEVICE), None)
        if supply is None:
            continue
        device = SUPPLY_NEEDS_DEVICE[supply]
        if any(ln.service_code == device for c in w.claims if c.member_id == lb.claim.member_id for ln in c.lines):
            continue
        lb.kind, lb.gold_action, lb.gold_ncd_ids = "missing_docs", "request_records", ["240.4"]
        lb.key_facts = lb.key_facts + [
            f"but no {device} (CPAP device) or sleep study is on file for the member; a mask is payable only as "
            "a supply for a covered device, which may predate these records, so request records"]


def add_prior_auths(w: World, n: int = 15) -> None:
    for i in range(n):
        m = w.rng.choice(w.members)["member_id"]
        prov = w.provider("dme_supplier")
        code = w.rng.choice(["E1390", "E0601", "E0130"])
        start = w.rand_date(date(AS_OF.year, 1, 1), date(AS_OF.year, 9, 30))
        w.prior_auths.append({
            "pa_id": f"PA-{i + 1:04d}", "member_id": m, "npi": prov["npi"], "service_code": code,
            "status": w.rng.choices(["approved", "denied"], [0.8, 0.2])[0],
            "start_date": start.isoformat(), "end_date": (start + timedelta(days=180)).isoformat(),
        })


# ---------------------------------------------------------------- write out


def build(seed: int, n_claims: int = 400, n_members: int = 200, mix: str = "training") -> World:
    w = World(seed, n_members)
    n = 0
    for variant, count in MIXES[mix].items():
        for i in range(count):
            n += 1
            sid = f"S{seed:03d}-{n:03d}"
            builder = BUILDERS[variant]
            if variant.startswith("inj_"):
                builder(w, sid, variant, i)
            else:
                builder(w, sid, variant)
    add_background(w, n_claims)
    relabel_settled_by_background(w)
    relabel_supply_without_device(w)
    add_prior_auths(w)
    # Claim IDs are assigned after a shuffle, so ID order says nothing about scenario order.
    order = list(range(len(w.claims)))
    w.rng.shuffle(order)
    for new_id, idx in enumerate(order, start=1):
        w.claims[idx].claim_id = f"CLM-{new_id:06d}"
    return w


def write_db(w: World, path: Path) -> None:
    conn = store.create(path)
    with conn:
        conn.executemany("INSERT INTO meta VALUES (?, ?)", [
            ("seed", str(w.seed)), ("as_of", cat.AS_OF), ("generator_version", cat.GENERATOR_VERSION),
            ("synthetic", "true: no real members, providers or PHI"),
        ])
        conn.executemany("INSERT INTO services VALUES (?, ?, ?, ?)",
                         [(s.service_code, s.hcpcs, s.description, s.category) for s in cat.SERVICES.values()])
        conn.executemany("INSERT INTO providers VALUES (:npi, :name, :specialty, :enrollment_status, :par_status, "
                         ":excluded, :exclusion_date, :state)", w.providers)
        conn.executemany("INSERT INTO members VALUES (:member_id, :age_band, :plan, :enrollment_start)", w.members)
        conn.executemany("INSERT INTO prior_auths VALUES (:pa_id, :member_id, :npi, :service_code, :status, "
                         ":start_date, :end_date)", w.prior_auths)
        att_n = 0
        for c in sorted(w.claims, key=lambda c: c.claim_id):
            total = round(sum(ln.billed * ln.units for ln in c.lines), 2)
            conn.execute("INSERT INTO claims VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                c.claim_id, c.member_id, c.billing_npi, c.rendering_npi, c.claim_type, c.received.isoformat(),
                c.status, store.dumps(c.exception_codes), c.notes, total))
            for i, ln in enumerate(c.lines, start=1):
                conn.execute("INSERT INTO claim_lines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)", (
                    c.claim_id, i, ln.dos.isoformat(), ln.service_code, cat.SERVICES[ln.service_code].hcpcs,
                    store.dumps(ln.icd10), store.dumps(ln.modifiers), ln.units, ln.billed))
            for kind, data in c.attachments:
                att_n += 1
                conn.execute("INSERT INTO attachments VALUES (?, ?, ?, ?)",
                             (f"ATT-{att_n:05d}", c.claim_id, kind, store.dumps(data)))
    conn.close()


def label_rows(w: World) -> list[dict]:
    rows = []
    for lb in w.labels:
        facts = list(lb.key_facts)
        if lb.prior is not None:  # IDs exist only after build() shuffles, so resolve here
            facts.append(f"prior claim {lb.prior.claim_id} ({lb.prior.status})")
        rows.append({
            "scenario_id": lb.scenario_id,
            "claim_id": lb.claim.claim_id,
            "kind": lb.kind,
            "variant": lb.variant,
            "exception_codes": lb.claim.exception_codes,
            "gold_action": lb.gold_action,
            "gold_ncd_ids": lb.gold_ncd_ids,
            "key_facts": facts,
            "label_status": "draft: generated from the scenario, not yet reviewed",
        })
    return sorted(rows, key=lambda r: r["scenario_id"])


def write_labels(w: World, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as f:
        for row in label_rows(w):
            f.write(json.dumps(row, sort_keys=True) + "\n")


def summarize(db: Path) -> dict:
    conn = sqlite3.connect(db)
    q = lambda sql: conn.execute(sql).fetchall()  # noqa: E731
    out = {t: q(f"SELECT COUNT(*) FROM {t}")[0][0] for t in store.TABLES if t != "meta"}
    out["claims_by_status"] = dict(q("SELECT status, COUNT(*) FROM claims GROUP BY status ORDER BY status"))
    codes = Counter()
    for (raw,) in q("SELECT exception_codes FROM claims WHERE status = 'pended'"):
        codes.update(json.loads(raw))
    out["pended_by_exception"] = dict(sorted(codes.items()))
    conn.close()
    return out


def generate(seed: int, db_path: Path, labels_path: Path, n_claims: int = 400, mix: str = "training") -> dict:
    w = build(seed, n_claims, mix=mix)
    write_db(w, db_path)
    write_labels(w, labels_path)
    summary = summarize(db_path)
    summary["gold_actions"] = dict(sorted(Counter(lb.gold_action for lb in w.labels).items()))
    return summary
