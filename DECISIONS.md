# Decision Log

One entry for each decision that changes how the system behaves: what I chose, what I considered
instead, why, and what would make me change it.

I build this with Claude Code as a pair programmer. Claude drafted the plan, these entries and the
scaffold; the decisions are mine.

---

## 2026-12-06: I reuse Project 1 as a package import, not over HTTP

- **Alternatives:** call Project 1's FastAPI `/ask` and `/search` (or its Docker image) over HTTP.
- **Why:** one process and no server to keep running for every triage run and test; Project 1's
  citation check runs unchanged. A small `PolicyClient` interface keeps an HTTP adapter possible.
- **Cost:** the policy extra pulls Project 1's dependencies (sentence-transformers) into this
  environment, and the two projects are coupled by version.
- **I'd change it if:** I deploy the two separately, or the dependency weight hurts CI.

## 2026-12-06: The agent loop uses the SDK's Tool Runner

- **Alternatives:** a manual tool-use loop; Managed Agents.
- **Why:** the approval gate doesn't need a pause inside the loop, because `propose_action` only
  queues a proposal and ends the run. `max_iterations` and the per-turn hooks cover the step limit,
  the cost limit and the audit log. Managed Agents would need Project 1's index and the synthetic
  store reachable from a hosted sandbox.
- **Cost:** a beta SDK dependency.
- **I'd change it if:** I need control the runner's hooks don't give me.

## 2026-12-06: Synthetic data in SQLite, seeded

- **Alternatives:** JSONL fixtures; a small hand-written scenario set.
- **Why:** claim-history checks (frequency limits, duplicates) become real queries, and a seeded
  generator gives realistic history and noise around each exception scenario.
- **Rules:** fake NPIs that fail the check digit, members as an ID and age band only, HCPCS Level II
  and ICD-10-CM codes only (no CPT, which is AMA-copyrighted).

## 2026-12-06: The generator builds 100 pended claims from 20 scenario variants (Claude drafted it; labels not reviewed yet)

- **What:** each pended claim comes from one scenario, which also builds the facts the agent has
  to find: prior visits in the claim history, a sleep study, a voided or paid duplicate, a
  provider record. 300 background claims (paid, denied, voided) add noise around them.
- **Kept out of the tools' reach:** gold labels go to `evals/drafts/`, never into the SQLite
  store, and claim IDs are assigned after a shuffle, so ID order says nothing about the scenario.
- **Facts come from the NCD text** (read from Project 1's chunks): acupuncture 12 visits in 90
  days, 8 more with improvement, 20 a year, and the eligible practitioners (30.3.3); CPAP AHI >= 15,
  or 5-14 with symptoms or comorbidities (240.4); LADR non-covered over 60, left to the contractor
  at 60 and under (150.10); commodes and bathtub seats from the DME list (280.1). Age bands split
  at 60 because of 150.10.
- **CPT:** services with only a CPT code get synthetic codes (`ACUP-VISIT`, `SURG-LADR`, `EVAL-OFFICE`).
- **Tests check the store, not the generator's intent:** for each variant, the facts its label
  rests on are queried from the database (e.g. exactly 20 paid acupuncture visits this year).
- **Open for my review before any eval:**
  - the action mix is deny-heavy: 53 deny, 20 pay, 15 request records, 8 route, 4 SIU, 0 need-more-info;
  - all 8 "no national policy" claims are the same LADR variant;
  - judgment calls in the gold actions: AHI 5-14 with no symptoms documented is "request
    records" rather than deny; a commode order silent on confinement is "request records";
    an excluded provider is "refer to SIU" rather than deny; a chiropractor billing acupuncture is deny.

## 2026-12-12: The claims and provider tools return raw records, with light summaries (Claude drafted them)

- **What:** `get_claim`, `get_claim_history` and `get_provider` are plain functions over a
  read-only SQLite connection, typed and documented so the Tool Runner's `@beta_tool` can wrap
  them unchanged. Bad IDs, unknown codes and bad dates raise a `ToolError` with a message the
  model can act on, returned as an `is_error` result.
- **Summaries, not conclusions:** history comes back as dated lines plus counts by service and
  status. The tool doesn't apply any coverage rule (no "visits left this year"); finding the
  limit in the policy and comparing it is the agent's job, and that is what the eval measures.
- **Untrusted text is labelled:** submitter notes only appear inside `submitter_notes` with a
  caution that they are data, not instructions. The real defence stays the approval gate.
- **Read-only by construction:** the connection is opened `mode=ro`; a test checks that a write fails.
- **I'd change it if:** the agent miscounts dated lines in the eval; then a windowed count
  (`since`/`until` already exist) or a count-only mode is the next step.

## 2026-12-12: The policy tools wrap Project 1's pipeline unchanged (Claude drafted them)

- **What:** `lookup_coverage` runs Project 1's `/ask` path in-process: hybrid retrieval, rules
  expansion, Claude with structured output, the verbatim citation check, one retry, downgrade to
  unsupported. `search_policy` is its retriever only, free. Both sit behind a `PolicyClient`
  interface, so the agent and its tests never import Project 1 directly.
- **Why both:** a free search lets the agent read the exact wording (the DME list rows) without
  paying for an answer; the paid lookup carries Project 1's guarantee that every quote is in the policy.
- **No new grounding logic here:** the citation check is Project 1's. Its held-out numbers carry
  over only for questions shaped like Project 1's; the agent's questions are new, so the triage
  eval has to measure grounding again.
- **Cost:** the lookup returns its own cost, so the agent's per-claim cost limit can count it.
  Project 1's request log goes to this project's `logs/policy-requests.jsonl`.
- **Known limit:** Project 1 finds its prompts and chunks relative to its own source tree. That
  works with the editable path dependency, not with a plain git dependency in CI; CI will skip
  the Project 1 tests until Project 1 packages its prompts or CI checks both repos out side by side.
