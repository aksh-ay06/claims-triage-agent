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
