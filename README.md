# Claims Exception Triage Agent

An agent that triages a pended claim from the exceptions queue. It reads the claim, the member's
claim history and the provider record, checks Medicare national coverage through
[coverage-policy-assistant](https://github.com/aksh-ay06/coverage-policy-assistant) (Project 1,
cited NCD answers), and proposes one action from a fixed list. Pay, deny, records requests and
SIU referrals only take effect after a person approves them; the agent has no tool that changes a claim.

All claims, members and providers are **synthetic**, generated from a fixed seed. No PHI.

> Status: **synthetic data generator and the claims and provider tools built; policy tool, agent and approvals not yet.** The plan is
> approved ([PROJECT_PLAN.md](PROJECT_PLAN.md)); the design decisions are in [DECISIONS.md](DECISIONS.md).

## Quickstart

```bash
uv sync                      # core + dev tools; no API, no Project 1
uv run pytest
uv run triage data generate --seed 7   # data/claims-seed7.sqlite + draft labels in evals/drafts/

# call the read tools by hand (free; same functions the agent will call)
uv run triage show claim CLM-000350
uv run triage show history MBR-00127 --service ACUP-VISIT --since 2026-01-01
uv run triage show provider <npi> [--member MBR-00127]
# later: uv sync --extra llm --extra policy   (Project 1 must be checked out at ../coverage-policy-assistant)
```
