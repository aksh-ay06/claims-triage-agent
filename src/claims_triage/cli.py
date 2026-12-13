"""`triage` command line. Subcommands are stubs until each piece is built."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="triage", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    data = sub.add_parser("data", help="synthetic data")
    data_sub = data.add_subparsers(dest="data_cmd", required=True)
    gen = data_sub.add_parser("generate", help="generate the synthetic SQLite store")
    gen.add_argument("--seed", type=int, default=7)
    gen.add_argument("--claims", type=int, default=400, help="total claims, pended scenarios included")
    gen.add_argument("--db", type=Path, help="default: data/claims-seed<seed>.sqlite")
    gen.add_argument("--labels", type=Path, help="default: evals/drafts/labels-seed<seed>.jsonl")

    run = sub.add_parser("run", help="triage one pended claim (paid: calls Claude)")
    run.add_argument("claim_id")

    appr = sub.add_parser("approvals", help="review proposals")
    appr_sub = appr.add_subparsers(dest="approvals_cmd", required=True)
    appr_sub.add_parser("list")
    for name in ("show", "approve", "reject"):
        a = appr_sub.add_parser(name)
        a.add_argument("proposal_id")
        if name == "reject":
            a.add_argument("--note", required=True)
    return p


def main(argv: list[str] | None = None) -> None:
    args = build_parser().parse_args(argv)
    if args.cmd == "data" and args.data_cmd == "generate":
        from .data.generate import generate

        db = args.db or Path(f"data/claims-seed{args.seed}.sqlite")
        labels = args.labels or Path(f"evals/drafts/labels-seed{args.seed}.jsonl")
        summary = generate(args.seed, db, labels, n_claims=args.claims)
        print(f"wrote {db} and {labels} (draft labels: review before any eval run)")
        print(json.dumps(summary, indent=2))
        return
    print(f"`triage {args.cmd}` is not built yet (scaffold only; see PROJECT_PLAN.md).", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
