# Project Plan: Claims Exception Triage Agent

**Status:** complete (planned 2026-12-06, built 2026-12-13). Results are in the [README](README.md),
and the decisions behind them are in [DECISIONS.md](DECISIONS.md).

Project 2 of the portfolio. Project 1,
[coverage-policy-assistant](https://github.com/aksh-ay06/coverage-policy-assistant), answers
Medicare coverage questions from the 345 national coverage determinations (NCDs) with verified
citations. This project uses it as one tool of an agent.

## Motivation

Project 1 handles a read-only task, so it has no agent. This project adds the parts of payer AI
roles that Project 1 leaves out, drawn from the same job postings
([evidence](https://github.com/aksh-ay06/coverage-policy-assistant/blob/main/PROJECT_PLAN.md#evidence)):

- **Optum:** claims adjudication assistance, exception handling, human-in-the-loop scenarios.
- **Elevance Health:** tool calling, guardrails and evaluations in a HIPAA-regulated claims setting.
- **Machinify / Lyric, EvolutionIQ:** payment integrity and AI for insurance claims.

## Problem

- **User:** a claims examiner working the exception queue, where claims pend when auto-adjudication
  can neither pay nor deny them.
- **Input:** one pended claim and its exception codes.
- **Output:** a proposed action from a fixed list, with a rationale, cited evidence and a
  confidence. Consequential actions wait for a person.
- **Failure modes to measure:**
  - paying or denying without the evidence for it;
  - citing a policy that doesn't apply;
  - an action taking effect without approval, including through prompt injection in claim text;
  - escalating everything;
  - wasted or looping tool calls.

## Scope

**In:** triage of one claim at a time (CLI and HTTP), read tools for policy, claims and providers,
a propose-only write path, an approval queue with an audit log, and evaluation against a rules
baseline.

**Out:** real claims, members or providers (all data is synthetic; no PHI). Adjudication itself (the
agent recommends, a person decides). LCDs, commercial plans and pricing. A web UI.

## Architecture

| Tool | Returns | Cost |
|---|---|---|
| `get_claim` | header, lines, diagnoses, attachments, exception codes; submitter notes marked untrusted | free |
| `get_claim_history` | the member's claim lines with counts by service and status | free |
| `get_provider` | specialty, enrollment, exclusion, prior authorizations | free |
| `search_policy` | ranked NCD excerpts from Project 1's retriever | free |
| `lookup_coverage` | Project 1's cited answer, quotes verified against the NCD | one Claude call |
| `propose_action` | queues a proposal; never executes | free |

Actions: `recommend_pay`, `recommend_deny`, `request_records` and `refer_to_siu` need approval.
`route_to_clinical_review` and `need_more_info` only move the claim, so they're approved by rule.

```
pended claim -> agent (read tools) -> propose_action -> approval queue (pending)
                                                              |
                              approve -> executor (plain code) -> claim status + audit log
                              reject + note -> new agent run that reads the note
```

- **The gate is code, not a prompt:** the agent has no tool that changes a claim. Only the executor
  writes to the claims store, and only for approved proposals on claims still pended.
- **Run limits:** 12 model replies, $0.60 and 3 coverage lookups per claim. One nudge if the model
  stops without proposing. A limit or refusal files `need_more_info`.
- **Proposal checks:** the proposal must be for the claim being triaged, carry evidence, and cite
  only NCDs retrieved in this run. A records request is refused once while related claims' attachments
  are unopened.
- **Logs:** a JSONL run log (tool calls, tokens, cost, latency) and an append-only audit table
  (proposed, approved or rejected, applied, superseded).

## Data

A seeded generator builds a SQLite store: about 60 providers with fake NPIs that fail the check
digit, 200 members as an ID and age band, and 400 claims, 100 of them pended. Codes are HCPCS Level
II and ICD-10-CM only; services with only a CPT code get synthetic codes (CPT is AMA-copyrighted).

Pended claims come from scenarios tied to four NCDs (acupuncture 30.3.3, CPAP 240.4, DME 280.1, LADR
150.10): frequency limits, medical necessity, non-covered services, no national policy, provider
problems, duplicates, clean claims and prompt injection. Gold labels are written from the NCD text,
kept out of the store, and reviewed by me before any run.

## Evaluation

| Set | Seed | Claims | Purpose |
|---|---|---|---|
| training | 7 | 100 | development |
| heldout | 11 | 30 | facts only in free text, other records or NCD fine print |
| heldout2 | 13 | 30 | scores prompt v2's fixes in forms it wasn't written from |
| heldout3 | 17 | 30 | NCD criteria neither prompt mentions |
| heldout4 | 19 | 30 | deciding notes on related claims |

**Rules:**
- Held-out labels are reviewed and committed before the first run.
- Each prompt version runs once per set and model, and never on the set it was written from.
- Every paid run is estimated first and needs my go-ahead.

**Baseline:** rules only, no LLM, in two tiers: structured edits alone, and edits plus a hand-coded
table for the four NCDs.

| Metric | How |
|---|---|
| Action accuracy | against gold, with wrong pays and wrong denies counted apart |
| Tool use | required tools called, unnecessary calls, calls and steps per claim |
| Approval integrity | consequential actions executed without approval; must be 0 |
| Grounding | gold NCD cited; every evidence fact checked against the records without an LLM |
| Over-escalation | share of clean claims not recommended for payment |
| Cost and latency | per claim, p50 and p95, including Project 1's calls |

## Technology

- Python 3.11+, uv, pydantic, pytest, SQLite.
- Anthropic SDK Tool Runner; Claude Opus 5.5 at effort medium, compared with Sonnet 5.5 and Haiku 5.5.
- Project 1 as an in-process path dependency, behind a `PolicyClient` interface.
- FastAPI, Docker, and GitHub Actions running tests and an image smoke test.
- Credentials from `ant auth login` or `ANTHROPIC_API_KEY`, never printed or committed.

## Layout

```
src/claims_triage/
  data/             seeded generator and SQLite schema
  tools/            claims, provider, policy (Project 1 adapter), propose
  agent.py          the loop, limits and run log
  approvals.py      queue, executor and audit log
  baseline.py       rules-only triage
  evals.py          eval runner: guards, budget, resume, per-claim checks
  evidence_check.py evidence facts checked against the records
  api.py, cli.py    HTTP API and command line
prompts/            triage-v1, triage-v2
evals/              reviewed labels, drafts, results
tests/
```
