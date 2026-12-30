# Claims Exception Triage Agent

[![tests](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/tests.yml/badge.svg)](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/tests.yml)
[![docker](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/docker.yml/badge.svg)](https://github.com/aksh-ay06/claims-triage-agent/actions/workflows/docker.yml)

An LLM agent that triages pended claims from a payer's exceptions queue. It reads the claim, the
member's history and the provider record, checks Medicare national coverage through
[coverage-policy-assistant](https://github.com/aksh-ay06/coverage-policy-assistant), and proposes
one action with cited evidence. **The agent cannot change a claim:** pay, deny, records requests and
SIU referrals take effect only after a person approves them.

All claims, members and providers are synthetic. No PHI.

## Results

Held-out sets of 30 claims each, run once per prompt version against reviewed labels. Two
labels that affect v2's score were corrected after its runs, so both scores are shown. The
rules baseline applies structured edits plus coverage thresholds, without an LLM.

| Set | v2, labels as frozen | v2, corrected labels | v1, corrected labels | Rules baseline, corrected labels | v2 wrong pays / denies, frozen → corrected |
|---|---|---|---|---|---|
| heldout | not scored (v2 was written from its misses) | not scored | 80% | 47% | n/a |
| heldout2 | **29/30** | 29/30 | 67% | 40% | 0 / 0 → 0 / 0 |
| heldout3 | **28/30** | 29/30 | 73% | 57% | 1 / 0 → 0 / 0 |
| heldout4 | **29/30** | 30/30 | 67% | 53% | 0 / 0 → 0 / 0 |
| **Total, heldout2–4** | **86/90 (96%)** | 88/90 (98%) | | | 1 / 0 → 0 / 0 |

**What changed after the runs.** Each label contradicted a rule I had set earlier, and I found both by
reviewing v2's misses. That kind of review can only raise v2's score, so treat the frozen-label column
as the held-out result.

- **heldout3, CLM-000334: records → pay.** v2 paid it, citing a hypertension visit elsewhere in the
  member's history that meets the coverage rule. On the frozen label this was a wrong payment.
- **heldout4, CLM-000001: pay → records.** v2 asked for records because a CPAP mask was billed with no
  CPAP device on file.

Model comparison on heldout2–4 (90 claims, prompt v2, effort medium, corrected labels):

| Model | Accuracy | Wrong pays | Wrong denies | Cost per claim |
|---|---|---|---|---|
| Claude Opus 5.5 (default) | **98%** | 0 | 0 | $0.066 |
| Claude Sonnet 5.5 | 96% | 1 | 2 | $0.030 |
| Claude Haiku 5.5 | 94% | 0 | 0 | $0.018 |

On the labels as frozen, Opus and Sonnet tie at 86/90 (96%) and Haiku gets 83/90 (92%), with one wrong
pay each. Sonnet also made two wrong denials; Opus and Haiku made none.

Method, label corrections and per-claim analysis are in [DECISIONS.md](DECISIONS.md).

## How it works

- **Agent:** Claude Opus 5.5 on the Anthropic SDK Tool Runner, with five read tools (claim, claim
  history, provider, policy search, cited coverage lookup) and `propose_action`. Runs are capped at
  12 steps and $0.60 a claim. Submitter notes are treated as data, never as instructions.
- **Approval gate:** proposals go to a queue with an append-only audit log. A person approves or
  rejects, and only an executor changes claim status. A rejection's note feeds the agent's rerun.
- **Evaluation:** frozen held-out sets with reviewed labels; accuracy, wrong pays and denies,
  required-tool use, unnecessary calls, NCD citation, and an LLM-free check of every evidence fact
  against the records.
- **Data:** a seeded generator builds a SQLite claims store with clean claims, coding edits,
  duplicates, provider issues, NCD fine print, prompt-injection attempts and records spread across
  related claims.

## Quickstart

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). Credentials: `ant auth login` or
`ANTHROPIC_API_KEY`.

To run through the [LLM gateway](https://github.com/aksh-ay06/llm-gateway) (failover between
upstreams, caching, a daily budget, a trace and cost record per call), set two variables. No code
change; unset them to call the API directly again.

```bash
ANTHROPIC_BASE_URL=http://localhost:8080     # the gateway
ANTHROPIC_API_KEY=<gateway key for claims-triage>       # for eval runs: the claims-triage-evals key (no cache)
```

```bash
uv sync --extra llm --extra api
uv run pytest                                  # no API calls
uv run triage data generate --seed 7           # synthetic claims store

uv run triage show claim CLM-000350            # read tools, free
uv run triage run CLM-000350 --paid            # triage one claim (paid)

export TRIAGE_REVIEWER=your-name
uv run triage approvals list
uv run triage approvals approve P-... --note "checked the history"

uv run triage baseline                         # rules baseline, free
uv run triage eval --per-variant 1             # 20 training claims: estimate; add --paid to run
```

The policy tools need Project 1 cloned at `../coverage-policy-assistant` with its index built,
installed with `uv sync --extra policy`. Commands that call Claude require `--paid` and print an
estimate first. Each held-out set runs once per prompt and model. Run `uv run triage --help` for
the full CLI.

## HTTP API and Docker

```bash
uv sync --extra llm --extra api --extra policy
uv run uvicorn claims_triage.api:app --port 8000   # docs at http://localhost:8000/docs

docker build -t claims-triage .
docker run --rm -p 127.0.0.1:8000:8000 -e ANTHROPIC_API_KEY claims-triage
```

| Endpoint | Purpose |
|---|---|
| `GET /claims`, `GET /claims/{id}` | Exceptions queue and claim detail |
| `POST /triage` | Run the agent on a claim; requires `"confirm_paid": true` |
| `GET /approvals`, `GET /approvals/{id}` | Pending proposals, with audit trail |
| `POST /approvals/{id}/approve` · `/reject` | Human decision; approval executes by default |
| `GET /audit`, `GET /health` | Audit log and service status |

The API is a localhost demo with no authentication; reviewer names are self-asserted. The image
bundles Project 1 at a pinned commit, its NCD index (built from CMS at build time) and the seed-7
claims.

## Repository

```
src/claims_triage/   agent, tools, approvals, rules baseline, evals, evidence check, API, CLI
prompts/             system prompts triage-v1 and triage-v2
evals/               reviewed label sets and eval results
tests/               pytest suite, no API calls
```

[PROJECT_PLAN.md](PROJECT_PLAN.md) has the scope and design, and [DECISIONS.md](DECISIONS.md) the
decision log. MIT licensed.
