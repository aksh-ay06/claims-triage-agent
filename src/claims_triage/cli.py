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


def show(args) -> int:
    from .tools.base import ToolError, open_store
    from .tools.claims import get_claim, get_claim_history
    from .tools.provider import get_provider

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
    if args.cmd == "show":
        sys.exit(show(args))
    print(f"`triage {args.cmd}` is not built yet (scaffold only; see PROJECT_PLAN.md).", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
