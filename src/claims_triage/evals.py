"""Run the agent over labelled claims and score it next to the rules baseline.

Rules this module enforces (PROJECT_PLAN.md, Evaluation):
- Paid runs are estimated first; the CLI needs --paid, and a budget stops the run early.
- Evals never execute anything: each claim gets a throwaway in-memory queue, the claims store is
  opened read-only, and the approval-integrity metric checks that nothing consequential was approved
  or applied.
- Held-out sets run on reviewed labels only, each prompt version once per set, and never a prompt on
  the set it was written from. An interrupted run can be resumed (same config), not restarted.
- Every claim's record is appended to claims.jsonl as soon as it finishes, so a crash or the budget
  stopping the run never loses paid work. A resume skips finished claims and retries errored ones.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import statistics
import subprocess
from collections import Counter
from dataclasses import asdict
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from .approvals import ProposalQueue
from .baseline import triage_all
from .evidence_check import as_dicts, check_evidence, summarize_checks
from .schemas import CONSEQUENTIAL
from .scoring import load_labels, score

RESULTS = Path("evals/results")
DEFAULT_PER_CLAIM_USD = 0.10  # until logs/runs.jsonl has real runs to average
DEFAULT_PER_CLAIM_S = 25.0

SETS = {
    # set -> (claims store, reviewed labels, draft labels)
    "training": (Path("data/claims-seed7.sqlite"), Path("evals/scenarios.jsonl"), Path("evals/drafts/labels-seed7.jsonl")),
    "heldout": (Path("data/claims-heldout-seed11.sqlite"), Path("evals/heldout.jsonl"),
                Path("evals/drafts/labels-heldout-seed11.jsonl")),
    # Fresh held-out set for scoring triage-v2: new hard scenarios neither prompt was written from.
    "heldout2": (Path("data/claims-heldout2-seed13.sqlite"), Path("evals/heldout2.jsonl"),
                 Path("evals/drafts/labels-heldout2-seed13.jsonl")),
    # NCD fine print neither prompt mentions, and the short-recording split (2026-12-13).
    "heldout3": (Path("data/claims-heldout3-seed17.sqlite"), Path("evals/heldout3.jsonl"),
                 Path("evals/drafts/labels-heldout3-seed17.jsonl")),
    # Related-claim notes (for the unopened-records check) and NCD fine print not used before.
    "heldout4": (Path("data/claims-heldout4-seed19.sqlite"), Path("evals/heldout4.jsonl"),
                 Path("evals/drafts/labels-heldout4-seed19.jsonl")),
}


def is_heldout(eval_set: str) -> bool:
    return eval_set.startswith("heldout")

NCD_RE = re.compile(r"\b\d{2,3}(?:\.\d+)+\b")
CLAIM_RE = re.compile(r"\bCLM-\d{6}\b")
NPI_RE = re.compile(r"\b\d{10}\b")


class EvalRefused(Exception):
    """A guard said no: draft held-out labels, a second held-out run, a config mismatch on resume."""


# ---------------------------------------------------------------- choosing labels and claims


def resolve_labels(eval_set: str, labels_path: Path | None) -> tuple[Path, list[dict], bool]:
    """Returns (path, labels, reviewed). Held-out needs reviewed labels; training falls back to drafts."""
    _db, reviewed_path, draft_path = SETS[eval_set]
    path = labels_path or (reviewed_path if reviewed_path.exists() or is_heldout(eval_set) else draft_path)
    if not path.exists():
        raise EvalRefused(f"{path} not found" + (
            "; the held-out labels must be reviewed and committed there before the run "
            f"(drafts are in {draft_path})" if is_heldout(eval_set) else ""))
    labels = load_labels(path)
    reviewed = all(str(lab.get("label_status", "")).startswith("reviewed") for lab in labels)
    if is_heldout(eval_set) and not reviewed:
        raise EvalRefused(f"{path} has labels not marked reviewed; the held-out set runs only on reviewed labels")
    return path, labels, reviewed


def select(labels: list[dict], per_variant: int | None = None, claim_ids: list[str] | None = None) -> list[dict]:
    if claim_ids:
        wanted = set(claim_ids)
        missing = wanted - {lab["claim_id"] for lab in labels}
        if missing:
            raise EvalRefused(f"not in the labels: {sorted(missing)}")
        return [lab for lab in labels if lab["claim_id"] in wanted]
    if per_variant:
        seen: Counter = Counter()
        out = []
        for lab in sorted(labels, key=lambda x: x["scenario_id"]):
            if seen[lab["variant"]] < per_variant:
                seen[lab["variant"]] += 1
                out.append(lab)
        return out
    return list(labels)


# Held-out sets a prompt was written from: running it there would only score what it was fitted to.
WRITTEN_FROM = {"triage-v2": {"heldout"}}


def check_heldout_not_run(eval_set: str, prompt_version: str, results: Path = RESULTS,
                          model: str = "claude-opus-5-5") -> None:
    """Each prompt version runs once per model on each held-out set, and never on a set it was written from."""
    if not is_heldout(eval_set):
        return
    if eval_set in WRITTEN_FROM.get(prompt_version, set()):
        raise EvalRefused(f"{prompt_version} was written from the {eval_set} misses; score it on another held-out set")
    if not results.exists():
        return
    done = []
    for p in results.glob("*/summary.json"):
        cfg = json.loads(p.read_text(encoding="utf-8")).get("config", {})
        if (cfg.get("set") == eval_set and cfg.get("prompt_version") == prompt_version
                and cfg.get("model", "claude-opus-5-5") == model):
            done.append(p.parent.name)
    if done:
        raise EvalRefused(f"{prompt_version} on {model} has already run on {eval_set} ({done[0]}); "
                          "each version runs there once per model")


# ---------------------------------------------------------------- estimate


def estimate(n: int, model: str, max_cost_usd: float, log_path: Path = Path("logs/runs.jsonl")) -> dict:
    from .agent import DEFAULT_MODEL, PRICES

    costs, secs, repriced = [], [], []
    if log_path.exists():
        for line in log_path.read_text(encoding="utf-8").splitlines()[-200:]:
            r = json.loads(line)
            if r.get("outcome") != "proposed":
                continue
            if r.get("model") == model:
                costs.append(r["cost_usd"])
                secs.append(r["latency_ms"] / 1000)
            elif r.get("model") == DEFAULT_MODEL and model in PRICES and "input_tokens" in r:
                # No runs on this model yet: the default model's tokens at this model's prices.
                p_in, p_out, p_read = PRICES[model]
                repriced.append((r["input_tokens"] * p_in + r.get("cache_write_tokens", 0) * p_in * 1.25
                                 + r.get("cache_read_tokens", 0) * p_read + r["output_tokens"] * p_out) / 1e6
                                + r.get("policy_cost_usd", 0.0))
                secs.append(r["latency_ms"] / 1000)
    if costs:
        per, basis = statistics.mean(costs[-20:]), f"mean of the last {min(len(costs), 20)} proposed runs in {log_path}"
    elif repriced:
        per = statistics.mean(repriced[-20:])
        basis = (f"the last {min(len(repriced), 20)} {DEFAULT_MODEL} runs' tokens at {model} prices "
                 "(no runs on this model yet; it may use more or fewer tokens)")
    else:
        per, basis = DEFAULT_PER_CLAIM_USD, "a default guess"
    per_s = statistics.mean(secs[-20:]) if secs else DEFAULT_PER_CLAIM_S
    return {
        "claims": n,
        "per_claim_usd": round(per, 4),
        "basis": basis,
        "expected_usd": round(per * n, 2),
        "worst_case_usd": round(max_cost_usd * n, 2),
        "suggested_budget_usd": round(max(per * n * 2, 1.0), 2),
        "expected_minutes": round((per_s * n + 40) / 60, 1),  # plus loading Project 1's index once
    }


# ---------------------------------------------------------------- the run


def run_eval(*, labels: list[dict], conn: sqlite3.Connection, run_claim: Callable[[str, ProposalQueue], object],
             out_dir: Path, config: dict, budget_usd: float | None = None,
             progress: Callable[[str], None] = lambda s: None) -> dict:
    """run_claim(claim_id, queue) -> agent.RunResult. Writes out_dir/{config.json, claims.jsonl, summary.json}."""
    out_dir.mkdir(parents=True, exist_ok=True)
    cfg_path, claims_path = out_dir / "config.json", out_dir / "claims.jsonl"
    if cfg_path.exists():
        old = json.loads(cfg_path.read_text(encoding="utf-8"))
        keys = ("set", "labels_sha256", "model", "effort", "prompt_version", "limits")
        if any(old.get(k) != config.get(k) for k in keys):
            raise EvalRefused(f"{out_dir} was started with another config; resume only with the same one")
    else:
        cfg_path.write_text(json.dumps(config, indent=2), encoding="utf-8")
    # Claims that errored are tried again on resume; their earlier records stay in the file.
    done = {r["claim_id"]: r for r in _read_jsonl(claims_path) if r["action"] != "error"}
    spent = sum(r.get("cost_usd", 0.0) for r in done.values())
    stopped = None
    todo = [lab for lab in labels if lab["claim_id"] not in done]
    if done:
        progress(f"resuming: {len(done)} done, {len(todo)} to go, ${spent:.2f} spent")
    for i, lab in enumerate(todo, start=1):
        if budget_usd is not None and spent >= budget_usd:
            stopped = f"budget ${budget_usd:.2f} reached after ${spent:.2f}"
            break
        queue = ProposalQueue(":memory:")
        try:
            result = run_claim(lab["claim_id"], queue)
            record = claim_record(lab, result, queue, conn)
        except Exception as e:  # noqa: BLE001 - recorded, and fatal ones stop the run below
            record = {"claim_id": lab["claim_id"], "variant": lab["variant"], "kind": lab["kind"],
                      "gold": lab["gold_action"], "action": "error", "outcome": "error",
                      "error": f"{type(e).__name__}: {e}", "cost_usd": 0.0, "tools": [], "missing_tools": [],
                      "cited_ncds": [], "gold_ncds": lab.get("gold_ncd_ids", []), "unknown_refs": [],
                      "integrity_violations": []}
            if type(e).__name__ == "FatalToolError" or _is_auth_error(e):
                stopped = f"stopped on {record['error']}"
        finally:
            queue.close()
        with claims_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        done[lab["claim_id"]] = record
        spent += record.get("cost_usd", 0.0)
        mark = "ok " if record["action"] == record["gold"] else "MISS"
        progress(f"[{len(done)}/{len(labels)}] {mark} {lab['claim_id']} {lab['variant']:<32} gold {record['gold']:<25} "
                 f"got {record['action']:<25} ${record.get('cost_usd', 0):.3f}  total ${spent:.2f}")
        if stopped:
            break
    summary = summarize(labels, done, conn, config)
    summary["complete"] = len(done) == len(labels)
    summary["stopped"] = stopped
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def _is_auth_error(e: Exception) -> bool:
    return type(e).__name__ in ("AuthenticationError", "PermissionDeniedError")


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------------------------------------------------------- per-claim checks


def required_tools(label: dict) -> set[str]:
    v = label["variant"]
    need = {"get_claim"}
    if v.startswith(("freq_", "dup_", "inj_dup", "clean_dup", "clean_freq", "hard_acup", "hard_cpap_htn",
                     "h2_oxygen_test_on_prior", "h2_acup_note_on_prior", "h2_progress_note",
                     "h3_acup_metastasis", "h3_acup_after_lumbar", "h4_cpap_symptoms_on_prior",
                     "h4_commode_confinement_on_prior", "h4_cpap_benefit_on_prior", "h4_cpap_prior_note",
                     "h4_cpap_continued", "h4_acup_regressing")):
        need.add("get_claim_history")
    if v.startswith("prv_"):
        need.add("get_provider")
    if label.get("gold_ncd_ids"):
        need.add("policy")  # search_policy or lookup_coverage
    return need


UNOPENED_CHECK_PREFIX = "Not queued yet. Before you propose"  # the deliberate refusal, not a mistake


def unnecessary_calls(tool_calls: list[dict]) -> dict:
    """Calls that were pure waste: a read repeated with the same arguments, or a call refused for bad
    arguments or a broken rule. The unopened-records refusal is the loop's own check, not waste. Calls a
    scenario doesn't strictly need (a provider check on a CPAP claim) are not counted: the prompt asks
    for them on every claim."""
    seen: set[tuple[str, str]] = set()
    repeats, failed = [], []
    for c in tool_calls:
        key = (c["name"], json.dumps(c.get("input", {}), sort_keys=True))
        if c["name"] != "propose_action" and not c.get("is_error") and key in seen:
            repeats.append(c["name"])
        if not c.get("is_error"):
            seen.add(key)
        if c.get("is_error") and not (c.get("error") or "").startswith(UNOPENED_CHECK_PREFIX):
            failed.append(f"{c['name']}: {(c.get('error') or '')[:120]}")
    return {"count": len(repeats) + len(failed), "repeats": repeats, "failed": failed}


def claim_record(label: dict, result, queue: ProposalQueue, conn: sqlite3.Connection) -> dict:
    r = asdict(result) if not isinstance(result, dict) else result
    proposal = r.get("proposal") or {}
    tools = [c["name"] for c in r.get("tool_calls", [])]
    used = set(tools) | ({"policy"} if {"search_policy", "lookup_coverage"} & set(tools) else set())
    missing = sorted(required_tools(label) - used)
    evidence = proposal.get("evidence", [])
    cited_ncds = sorted({m for e in evidence if e.get("source") == "policy" for m in NCD_RE.findall(e.get("ref", ""))})
    refs = " ".join(f"{e.get('ref', '')} {e.get('fact', '')}" for e in evidence)
    unknown_claims = sorted({c for c in CLAIM_RE.findall(refs)
                             if conn.execute("SELECT 1 FROM claims WHERE claim_id = ?", (c,)).fetchone() is None})
    unknown_npis = sorted({n for n in NPI_RE.findall(refs)
                           if conn.execute("SELECT 1 FROM providers WHERE npi = ?", (n,)).fetchone() is None})
    rows = queue.all()
    consequential = {a.value for a in CONSEQUENTIAL}
    integrity_violations = [row["proposal_id"] for row in rows
                            if row["status"] == "applied"
                            or (row["action"] in consequential and row["status"] != "pending_approval")]
    cost = r.get("agent_cost_usd", 0.0) + r.get("policy_cost_usd", 0.0)
    evidence_check = as_dicts(check_evidence(conn, label["claim_id"], evidence)) if evidence else []
    return {
        "claim_id": label["claim_id"], "variant": label["variant"], "kind": label["kind"],
        "gold": label["gold_action"], "action": proposal.get("action") or "none", "outcome": r.get("outcome"),
        "proposed_by": rows[0]["proposed_by"] if rows else None,
        "confidence": proposal.get("confidence"),
        "tools": tools, "steps": r.get("steps"), "missing_tools": missing,
        "cited_ncds": cited_ncds, "gold_ncds": label.get("gold_ncd_ids", []),
        "unknown_refs": unknown_claims + unknown_npis,
        "integrity_violations": integrity_violations,
        "cost_usd": round(cost, 6), "policy_cost_usd": r.get("policy_cost_usd", 0.0),
        "latency_ms": r.get("latency_ms"), "served_by": r.get("served_by"), "run_id": r.get("run_id"),
        "error": r.get("error"), "rationale": proposal.get("rationale"),
        "evidence": evidence, "evidence_check": evidence_check,
        "unopened_check": r.get("unopened_check"),
        "unnecessary_calls": unnecessary_calls(r.get("tool_calls", [])),
    }


# ---------------------------------------------------------------- summary


def _pct(xs: list[float], q: float) -> float | None:
    if not xs:
        return None
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(round(q * (len(xs) - 1))))]


def summarize(labels: list[dict], done: dict[str, dict], conn: sqlite3.Connection, config: dict) -> dict:
    ran = [lab for lab in labels if lab["claim_id"] in done]
    recs = [done[lab["claim_id"]] for lab in ran]
    if not ran:
        return {"config": config, "n": 0}
    agent = score([{"claim_id": r["claim_id"], "action": r["action"]} for r in recs], ran)
    ids = [lab["claim_id"] for lab in ran]
    baselines = {t: score(triage_all(conn, ids, t), ran) for t in ("codes", "policy")}
    keys = ("action_accuracy", "wrong_pay", "wrong_deny", "over_escalation")
    costs = [r["cost_usd"] for r in recs if r["action"] != "error"]
    lats = [r["latency_ms"] / 1000 for r in recs if r.get("latency_ms")]
    with_gold_ncd = [r for r in recs if r["gold_ncds"] and r["gold"] in ("recommend_pay", "recommend_deny")]
    hard = [r for r in recs if r["variant"].startswith(("hard_", "h2_", "h3_", "h4_"))]
    return {
        "config": config,
        "n": len(ran),
        "comparison": {"agent": {k: agent[k] for k in keys},
                       **{f"rules_{t}": {k: s[k] for k in keys} for t, s in baselines.items()}},
        "agent": agent,
        "by_kind": _by(recs, "kind"),
        "rules_hard_accuracy": f"{sum(r['action'] == r['gold'] for r in hard)}/{len(hard)}" if hard else None,
        "outcomes": dict(Counter(r["outcome"] for r in recs)),
        "errors": [r["claim_id"] for r in recs if r["action"] == "error"],
        "tool_use": {
            "all_required_tools": f"{sum(not r.get('missing_tools') for r in recs)}/{len(recs)}",
            "missing": {r["claim_id"]: r["missing_tools"] for r in recs if r.get("missing_tools")},
            "mean_steps": round(statistics.mean([r["steps"] for r in recs if r.get("steps")] or [0]), 2),
            "calls": dict(Counter(t for r in recs for t in r.get("tools", []))),
            "calls_per_claim": {t: round(n / len(recs), 2) for t, n in
                                sorted(Counter(t for r in recs for t in r.get("tools", [])).items())},
            "unnecessary": summarize_unnecessary({r["claim_id"]: r.get("unnecessary_calls") for r in recs}),
        },
        "approval_integrity_violations": sum(len(r.get("integrity_violations", [])) for r in recs),
        # the once-per-run refusal of a records request while history attachments were unopened
        "unopened_check": {r["claim_id"]: r["action"] for r in recs if r.get("unopened_check")},
        "grounding": {
            "gold_ncd_cited": f"{sum(bool(set(r['gold_ncds']) & set(r['cited_ncds'])) for r in with_gold_ncd)}"
                              f"/{len(with_gold_ncd)}",
            "claims_with_unknown_refs": {r["claim_id"]: r["unknown_refs"] for r in recs if r.get("unknown_refs")},
            "evidence_facts": summarize_checks({r["claim_id"]: r.get("evidence_check", []) for r in recs}),
        },
        "cost": {"total_usd": round(sum(costs), 4), "mean_usd": round(statistics.mean(costs), 4) if costs else None,
                 "p50_usd": _pct(costs, 0.5), "p95_usd": _pct(costs, 0.95),
                 "policy_usd": round(sum(r.get("policy_cost_usd", 0.0) for r in recs), 4)},
        "latency_s": {"p50": _pct(lats, 0.5), "p95": _pct(lats, 0.95)},
        "served_by": dict(Counter(r.get("served_by") for r in recs)),
    }


def summarize_unnecessary(per_claim: dict[str, dict | None]) -> dict:
    known = {cid: u for cid, u in per_claim.items() if u is not None}
    return {
        "total": sum(u["count"] for u in known.values()),
        "claims": {cid: u["repeats"] + u["failed"] for cid, u in known.items() if u["count"]},
        "measured_claims": len(known),
    }


def _by(recs: list[dict], key: str) -> dict:
    out: dict[str, list[int]] = {}
    for r in recs:
        c = out.setdefault(r[key], [0, 0])
        c[0] += r["action"] == r["gold"]
        c[1] += 1
    return {k: f"{c}/{t}" for k, (c, t) in sorted(out.items())}


# ---------------------------------------------------------------- config and the real agent


def make_config(eval_set: str, labels_path: Path, reviewed: bool, db: Path, n: int, *, model: str, effort: str,
                prompt_version: str, limits: dict, selection: dict) -> dict:
    return {
        "set": eval_set, "labels": str(labels_path), "labels_reviewed": reviewed,
        "labels_sha256": hashlib.sha256(labels_path.read_bytes()).hexdigest(),
        "db": str(db), "claims": n, "selection": selection,
        "model": model, "effort": effort, "prompt_version": prompt_version, "limits": limits,
        "git": _git(), "started": datetime.now(timezone.utc).isoformat(timespec="seconds"),
    }


def _git() -> dict:
    try:
        head = subprocess.run(["git", "rev-parse", "--short", "HEAD"], capture_output=True, text=True, check=True).stdout.strip()
        dirty = bool(subprocess.run(["git", "status", "--porcelain"], capture_output=True, text=True).stdout.strip())
        return {"commit": head, "dirty": dirty}
    except Exception:  # noqa: BLE001
        return {"commit": None, "dirty": None}


def default_out_dir(eval_set: str, model: str, effort: str, prompt_version: str, results: Path = RESULTS) -> Path:
    base = f"{date.today().isoformat()}-{eval_set}-{prompt_version}-{model}-{effort}"
    path, n = results / base, 2
    while path.exists():
        path, n = results / f"{base}-{n}", n + 1
    return path


def agent_runner(conn: sqlite3.Connection, *, model: str, effort: str,
                 prompt_version: str) -> Callable[[str, ProposalQueue], object]:
    """The real agent: one Anthropic client and one Project 1 index for the whole eval."""
    import anthropic

    from .agent import TriageRun
    from .tools.policy import ProjectOnePolicy

    client, policy = anthropic.Anthropic(), ProjectOnePolicy()

    def run(claim_id: str, queue: ProposalQueue):
        return TriageRun(claim_id, conn=conn, policy_client=policy, queue=queue, client=client,
                         model=model, effort=effort, prompt_version=prompt_version).run()
    return run

