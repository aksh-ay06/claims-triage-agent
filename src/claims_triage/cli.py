"""`triage` command line."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="triage", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    data = sub.add_parser("data", help="synthetic data")
    data_sub = data.add_subparsers(dest="data_cmd", required=True)
    gen = data_sub.add_parser("generate", help="generate the synthetic SQLite store")
    gen.add_argument("--set", dest="mix", choices=["training", "heldout"], default="training",
                     help="training: 100 pended claims (seed 7); heldout: 30, including claims rules can't settle (seed 11)")
    gen.add_argument("--seed", type=int, help="default: 7 for training, 11 for heldout")
    gen.add_argument("--claims", type=int, default=400, help="total claims, pended scenarios included")
    gen.add_argument("--db", type=Path, help="default: data/claims-seed<seed>.sqlite")
    gen.add_argument("--labels", type=Path, help="default: evals/drafts/labels-seed<seed>.jsonl")

    show = sub.add_parser("show", help="call a read tool by hand and print its JSON (free, no API)")
    show.add_argument("--db", type=Path, help="default: $TRIAGE_DB or data/claims-seed7.sqlite")
    show_sub = show.add_subparsers(dest="show_cmd", required=True)
    show_sub.add_parser("claim").add_argument("claim_id")
    hist = show_sub.add_parser("history")
    hist.add_argument("member_id")
    hist.add_argument("--service")
    hist.add_argument("--since")
    hist.add_argument("--until")
    prov = show_sub.add_parser("provider")
    prov.add_argument("npi")
    prov.add_argument("--member")
    pol = show_sub.add_parser("policy", help="search the NCD text through Project 1 (free, local)")
    pol.add_argument("query")
    pol.add_argument("-k", type=int, default=5)
    cov = show_sub.add_parser("coverage", help="cited coverage answer through Project 1 (paid: one Claude call)")
    cov.add_argument("question")
    cov.add_argument("--paid", action="store_true", help="confirm the paid Claude call (about $0.03-0.04)")

    run = sub.add_parser("run", help="triage one pended claim (paid: calls Claude)")
    run.add_argument("claim_id")
    run.add_argument("--paid", action="store_true",
                     help="confirm the paid run: Claude agent turns plus any lookup_coverage calls (capped at $0.60)")
    run.add_argument("--db", type=Path, help="default: $TRIAGE_DB or data/claims-seed7.sqlite")
    run.add_argument("--queue", type=Path, help="default: $TRIAGE_QUEUE or data/approvals.sqlite")

    bl = sub.add_parser("baseline", help="rules-only triage of the labelled claims, scored (free, no LLM)")
    bl.add_argument("--tier", choices=["codes", "policy", "both"], default="both")
    bl.add_argument("--labels", type=Path, default=Path("evals/drafts/labels-seed7.jsonl"))
    bl.add_argument("--db", type=Path, help="default: $TRIAGE_DB or data/claims-seed7.sqlite")
    bl.add_argument("--out", type=Path, help="write the decisions and scores as JSON")
    bl.add_argument("--errors", type=int, default=10, help="how many misses to print per tier")

    appr = sub.add_parser("approvals", help="review proposals; approve executes (a person's step, not the agent's)")
    appr.add_argument("--queue", type=Path, help="default: $TRIAGE_QUEUE or data/approvals.sqlite")
    appr.add_argument("--db", type=Path, help="claims store the executor writes; default: $TRIAGE_DB or data/claims-seed7.sqlite")
    appr_sub = appr.add_subparsers(dest="approvals_cmd", required=True)
    lst = appr_sub.add_parser("list", help="proposals waiting for a decision (or --status / --all)")
    lst.add_argument("--status", default="pending_approval")
    lst.add_argument("--all", action="store_true")
    appr_sub.add_parser("show", help="one proposal with its evidence and audit events").add_argument("proposal_id")
    reviewer_help = "who is deciding; default: $TRIAGE_REVIEWER"
    ap = appr_sub.add_parser("approve", help="approve a pending proposal and execute it")
    ap.add_argument("proposal_id")
    ap.add_argument("--reviewer", default=os.environ.get("TRIAGE_REVIEWER"), help=reviewer_help)
    ap.add_argument("--note")
    ap.add_argument("--no-execute", action="store_true", help="approve only; run `approvals apply` later")
    rj = appr_sub.add_parser("reject", help="reject with a note; --rerun --paid triages the claim again with it")
    rj.add_argument("proposal_id")
    rj.add_argument("--note", required=True)
    rj.add_argument("--reviewer", default=os.environ.get("TRIAGE_REVIEWER"), help=reviewer_help)
    rj.add_argument("--rerun", action="store_true", help="start a new agent run that reads the note (paid)")
    rj.add_argument("--paid", action="store_true", help="confirm the paid rerun")
    appr_sub.add_parser("apply", help="execute every approved proposal (routing and need-more-info are approved by rule)")
    lg = appr_sub.add_parser("log", help="audit events")
    lg.add_argument("--claim")
    lg.add_argument("--proposal")
    return p


def baseline(args) -> int:
    from .baseline import triage_all
    from .scoring import load_labels, score
    from .tools.base import open_store

    labels = load_labels(args.labels)
    conn = open_store(args.db)
    tiers = ["codes", "policy"] if args.tier == "both" else [args.tier]
    out = {"labels": str(args.labels), "label_status": sorted({lab.get("label_status", "?") for lab in labels}),
           "tiers": {}}
    try:
        for tier in tiers:
            decisions = triage_all(conn, [lab["claim_id"] for lab in labels], tier)
            s = score(decisions, labels)
            out["tiers"][tier] = {"score": s, "decisions": decisions}
            rules = {d["claim_id"]: d["rule"] for d in decisions}
            print(f"{tier:<7} accuracy {s['action_accuracy']:.0%} ({s['correct']}/{s['n']})  wrong pay {s['wrong_pay']}  "
                  f"wrong deny {s['wrong_deny']}  over-escalation {s['over_escalation']:.0%}")
            for e in s["errors"][:args.errors]:
                print(f"    miss {e['claim_id']} {e['variant']:<30} gold {e['gold']:<25} got {e['got']:<25} "
                      f"rule {rules[e['claim_id']]}")
            if len(s["errors"]) > args.errors:
                print(f"    ... {len(s['errors']) - args.errors} more")
    finally:
        conn.close()
    if any(st.startswith("draft") for st in out["label_status"]):
        print("note: scored against draft labels, not reviewed ones")
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(out, indent=2), encoding="utf-8")
        print(f"wrote {args.out}")
    return 0


def approvals(args) -> int:
    from .approvals import ProposalQueue, ReviewError
    from .tools.base import db_path

    queue = ProposalQueue(args.queue)
    claims_db = args.db or db_path()
    try:
        cmd = args.approvals_cmd
        if cmd == "list":
            rows = queue.all(None if args.all else args.status)
            if not rows:
                print("no proposals" + ("" if args.all else f" with status {args.status}"))
            for r in rows:
                print(f"{r['proposal_id']}  {r['claim_id']}  {r['action']:<25} {r['status']:<17} "
                      f"by {r['proposed_by']:<6} conf {r['confidence']:.2f}  {r['created_at']}")
            return 0
        if cmd == "show":
            p = queue.get(args.proposal_id)
            if p is None:
                raise ReviewError(f"no proposal {args.proposal_id}")
            print(json.dumps({**p, "audit": queue.events(proposal_id=args.proposal_id)}, indent=2))
            return 0
        if cmd == "log":
            for e in queue.events(args.claim, args.proposal):
                print(f"{e['ts']}  {e['proposal_id']}  {e['claim_id']}  {e['event']:<10} {e['actor']:<12} "
                      f"{json.dumps(e['detail'])}")
            return 0
        if cmd == "apply":
            print(json.dumps(queue.execute_approved(claims_db), indent=2))
            return 0
        if cmd == "approve":
            p = queue.approve(args.proposal_id, args.reviewer, args.note)
            out = {"approved": p["proposal_id"], "action": p["action"], "claim_id": p["claim_id"]}
            if not args.no_execute:
                out["executed"] = queue.execute(args.proposal_id, claims_db)
            print(json.dumps(out, indent=2))
            return 0
        if cmd == "reject":
            if args.rerun and not args.paid:
                raise ReviewError("--rerun starts a paid agent run; add --paid to confirm (nothing was rejected)")
            p = queue.reject(args.proposal_id, args.reviewer, args.note)
            print(json.dumps({"rejected": p["proposal_id"], "claim_id": p["claim_id"], "note": p["note"]}, indent=2))
            if args.rerun:
                queue.close()
                return do_run(p["claim_id"], args.db, args.queue, rejected={"action": p["action"], "note": p["note"]})
            return 0
    except ReviewError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    finally:
        queue.close()
    return 2


def show(args) -> int:
    from .tools.base import ToolError, open_store
    from .tools.claims import get_claim, get_claim_history
    from .tools.provider import get_provider

    if args.show_cmd in ("policy", "coverage"):
        return show_policy(args)
    conn = open_store(args.db)
    try:
        if args.show_cmd == "claim":
            out = get_claim(conn, args.claim_id)
        elif args.show_cmd == "history":
            out = get_claim_history(conn, args.member_id, args.service, args.since, args.until)
        else:
            out = get_provider(conn, args.npi, args.member)
    except ToolError as e:
        print(f"tool error: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(out, indent=2))
    return 0


def show_policy(args) -> int:
    from .tools.base import ToolError
    from .tools.policy import PolicyUnavailable, ProjectOnePolicy, lookup_coverage, search_policy

    if args.show_cmd == "coverage" and not args.paid:
        print("lookup_coverage makes one paid Claude call (about $0.03-0.04). Re-run with --paid to confirm.",
              file=sys.stderr)
        return 2
    policy = ProjectOnePolicy()
    try:
        if args.show_cmd == "policy":
            out = search_policy(policy, args.query, args.k)
        else:
            out = lookup_coverage(policy, args.question)
    except (ToolError, PolicyUnavailable) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0


def run_triage(args) -> int:
    from .agent import MAX_COST_USD

    if not args.paid:
        print(f"`triage run` calls Claude several times per claim (the first run cost $0.07; capped at ${MAX_COST_USD:.2f}). "
              "Re-run with --paid to confirm.", file=sys.stderr)
        return 2
    return do_run(args.claim_id, args.db, args.queue)


def do_run(claim_id: str, db: Path | None, queue_path: Path | None, rejected: dict | None = None) -> int:
    from .agent import FatalToolError, TriageRun
    from .approvals import ProposalQueue
    from .tools.base import open_store
    from .tools.policy import ProjectOnePolicy

    conn = open_store(db)
    queue = ProposalQueue(queue_path)
    try:
        r = TriageRun(claim_id, conn=conn, policy_client=ProjectOnePolicy(), queue=queue, rejected=rejected).run()
    except FatalToolError as e:
        print(f"run stopped: {e}", file=sys.stderr)
        return 1
    finally:
        conn.close()
        queue.close()
    print(json.dumps({
        "run_id": r.run_id, "claim_id": r.claim_id, "outcome": r.outcome, "proposal": r.proposal, "queued": r.queued,
        "tool_calls": [f"{c.name}({json.dumps(c.input)}){' ERROR: ' + c.error if c.is_error else ''}"
                       for c in r.tool_calls],
        "steps": r.steps, "model": r.served_by or r.model, "cost_usd": r.cost_usd,
        "agent_cost_usd": r.agent_cost_usd, "policy_cost_usd": r.policy_cost_usd, "latency_ms": r.latency_ms,
    }, indent=2))
    return 0


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.cmd == "data" and args.data_cmd == "generate":
        from .data.generate import generate

        seed = args.seed if args.seed is not None else (7 if args.mix == "training" else 11)
        tag = f"seed{seed}" if args.mix == "training" else f"heldout-seed{seed}"
        db = args.db or Path(f"data/claims-{tag}.sqlite")
        labels = args.labels or Path(f"evals/drafts/labels-{tag}.jsonl")
        summary = generate(seed, db, labels, n_claims=args.claims, mix=args.mix)
        print(f"wrote {db} and {labels} (draft labels: review before any eval run)")
        print(json.dumps(summary, indent=2))
        return
    if args.cmd == "run":
        sys.exit(run_triage(args))
    if args.cmd == "show":
        sys.exit(show(args))
    if args.cmd == "baseline":
        sys.exit(baseline(args))
    if args.cmd == "approvals":
        sys.exit(approvals(args))


if __name__ == "__main__":
    main()
