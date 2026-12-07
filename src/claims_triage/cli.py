"""`triage` command line. Subcommands are stubs until each piece is built."""

from __future__ import annotations

import argparse
import sys


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="triage", description=__doc__)
    sub = p.add_subparsers(dest="cmd", required=True)

    data = sub.add_parser("data", help="synthetic data")
    data_sub = data.add_subparsers(dest="data_cmd", required=True)
    gen = data_sub.add_parser("generate", help="generate the synthetic SQLite store")
    gen.add_argument("--seed", type=int, default=7)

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
    print(f"`triage {args.cmd}` is not built yet (scaffold only; see PROJECT_PLAN.md).", file=sys.stderr)
    sys.exit(2)


if __name__ == "__main__":
    main()
