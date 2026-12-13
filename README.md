# Claims Exception Triage Agent

[![tests](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/tests.yml)

An agent that triages a pended claim from the exceptions queue. It reads the claim, the member's
claim history and the provider record, checks Medicare national coverage through
[coverage-policy-assistant](https://github.com/aksh-ay06/coverage-policy-assistant) (Project 1,
cited NCD answers), and proposes one action from a fixed list. Pay, deny, records requests and
SIU referrals only take effect after a person approves them; the agent has no tool that changes a claim.

All claims, members and providers are **synthetic**, generated from a fixed seed. No PHI.

> Status: **data generator, read tools, agent loop, approvals, rules baseline, held-out set and eval runner built; labels reviewed; held-out: v1 80% vs rules 47%; second held-out set: v2 97%, v1 67%, rules 40%; third: v2 97%, v1 73%, rules 57%; fourth: v2 100%, v1 67%, rules 53% (labels corrected after the runs); v2 across those three sets: Opus 5.5 98%, Sonnet 5.5 96%, Haiku 5.5 94% (see DECISIONS.md).** The plan is
> approved ([PROJECT_PLAN.md](PROJECT_PLAN.md)); the design decisions are in [DECISIONS.md](DECISIONS.md).

## Quickstart

```bash
uv sync --extra llm --extra api   # core, the SDK, the HTTP API and dev tools; no API calls, no Project 1
uv run pytest                # what CI runs (.github/workflows/tests.yml); Project 1 tests skip without it
uv run triage data generate --seed 7   # data/claims-seed7.sqlite + draft labels in evals/drafts/
uv run triage data generate --set heldout   # 30 held-out claims, seed 11: data/claims-heldout-seed11.sqlite
uv run triage data generate --set heldout2  # 30 more for scoring triage-v2, seed 13
uv run triage data generate --set heldout3  # 30 more: NCD fine print neither prompt mentions, seed 17
uv run triage data generate --set heldout4  # 30 more: notes on related claims, more fine print, seed 19

# call the read tools by hand (free; same functions the agent will call)
uv run triage show claim CLM-000350
uv run triage show history MBR-00127 --service ACUP-VISIT --since 2026-01-01
uv run triage show provider <npi> [--member MBR-00127]

# policy tools need Project 1 checked out at ../coverage-policy-assistant with its chunks built
uv sync --extra policy                         # pulls Project 1 and CPU torch
uv run triage show policy "bathtub seats"      # free: retrieval only (~35 s to load the index)
uv run triage show coverage "Is CPAP covered for an AHI of 8?" --paid   # paid: one Claude call

# triage one pended claim: Opus 5.5 with the six tools; the proposal goes to data/approvals.sqlite,
# the run to logs/runs.jsonl. Paid: several Claude calls, capped at $0.60 a claim.
uv run triage run CLM-000350 --paid

# rules-only baseline on the labelled claims (free, no LLM): two tiers, scored
uv run triage baseline                       # --tier codes|policy, --out evals/results/....json

# the agent over labelled claims, scored next to the rules (paid; prints the estimate without --paid)
uv run triage eval --per-variant 1           # 20 training claims: estimate only
uv run triage eval --per-variant 1 --paid    # run it; results in evals/results/<date>-training-.../
uv run triage eval --resume evals/results/<folder> --paid   # continue an interrupted run
uv run triage eval --prompt triage-v1 ...    # default is triage-v2; or TRIAGE_PROMPT; triage run takes --prompt too
uv run triage eval --set heldout4 --model claude-sonnet-5-5   # or claude-haiku-5-5; default Opus 5.5 or TRIAGE_MODEL
uv run triage check-evidence evals/results/*/   # check each evidence fact against the records (free)
uv run triage tool-use evals/results/*/         # calls per claim by tool, and unnecessary calls (free)

# review: a person approves or rejects; approve executes (the agent can't reach any of this)
export TRIAGE_REVIEWER=your-name             # or pass --reviewer
uv run triage approvals list                 # pending_approval by default; --all for everything
uv run triage approvals show P-...           # the proposal, its evidence, its audit events
uv run triage approvals approve P-... --note "checked the history"   # approves, then executes
uv run triage approvals reject P-... --note "AHI below 15" --rerun --paid   # rerun reads the note
uv run triage approvals apply                # executes routing proposals (approved by rule)
uv run triage approvals log --claim CLM-000350
```

## HTTP API and Docker

The same tools, queue and approval gate over HTTP (`src/claims_triage/api.py`). Open `/docs` for
the request shapes. It's a localhost demo: there's no login, so the reviewer name is whatever the
caller sends.

| Endpoint | What it does | Paid |
|---|---|---|
| `GET /health` | claims by status, proposals by status, prompt version | no |
| `GET /claims?status=pended` | the exceptions queue; `GET /claims/{id}` is one claim in full | no |
| `POST /triage` | runs the agent on one claim; the proposal joins the queue | yes: needs `"confirm_paid": true` (else 402) |
| `GET /approvals`, `GET /approvals/{id}` | pending proposals; one with its audit trail | no |
| `POST /approvals/{id}/approve` | a person approves; the executor applies it unless `"execute": false` | no |
| `POST /approvals/{id}/reject` | a person rejects with a note; `"rerun": true` reruns the agent with it | only with a rerun |
| `GET /audit?claim_id=` | the append-only audit log | no |

```bash
uv sync --extra llm --extra api --extra policy   # the policy tool needs Project 1 beside this repo
uv run uvicorn claims_triage.api:app --port 8000 # TRIAGE_DB / TRIAGE_QUEUE pick the stores

docker build -t claims-triage .                  # Project 1 (pinned commit), its NCD index and seed-7 claims built in
docker run --rm -p 127.0.0.1:8000:8000 -e ANTHROPIC_API_KEY claims-triage
```

The image installs CPU-only PyTorch and downloads the NCDs from CMS at build time, so its corpus can
differ from the one the evals ran on. In a container, credentials come from `ANTHROPIC_API_KEY`:
an `ant auth login` profile on the host isn't visible inside it. The `docker` workflow builds the
image and checks the free endpoints on every change to its inputs.

Executing changes the claim's status in the local claims store (`denied`, `paid`,
`records_requested`, `siu_review`, `clinical_review`, `examiner_review`). `triage data generate`
rebuilds the store from scratch.

The agent tests (`tests/test_agent.py`) drive the real SDK Tool Runner against scripted API
responses through a mock HTTP transport, so they check the requests, the tools run and every way a
run can end without calling the API.

Tests for Project 1 in-process (`tests/test_policy_p1.py`) use a fake Anthropic client, so they
make no API calls; they take ~35 s to load the index and are skipped without the `policy` extra.
