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

## 2026-12-12: The agent loop: Tool Runner, with the loop body running the tools (Claude drafted it)

- **What:** `TriageRun` drives `client.beta.messages.tool_runner` with the six tools, Opus 5.5 at
  effort medium, the server-side refusal fallback, and automatic prompt caching (the system prompt
  and tool list never change between requests). The prompt is `prompts/triage_v1.md`.
- **The loop body runs each turn's tools** through `generate_tool_call_response()` (the runner
  caches the result, so nothing runs twice). That lets it stop before the model sees a fatal error,
  stop as soon as a proposal is queued, and check the cost limit after the policy tool's own spend.
  The SDK otherwise turns any exception in a tool into an error message for the model, including a
  missing API key.
- **The nudge needed my own copy of the conversation:** the runner always stops on `end_turn`, and
  `append_messages()` during a turn hands the whole history to the caller. So the loop records each
  reply and its tool results, and one nudge starts a second runner from that history.
- **Every run ends in exactly one proposal** (the agent's, or `need_more_info` filed by the code
  when the run hits a limit, the model refuses or never proposes) or in a logged error with nothing
  queued. Non-consequential proposals are stored as approved by rule, for the executor to apply.
- **Grounding check at proposal time:** policy evidence may cite only NCDs that `search_policy` or
  `lookup_coverage` returned in this run. An NCD from the model's memory is rejected with a message
  telling it to look the NCD up.
- **No `strict: true`:** the schemas come from typed signatures and already set
  `additionalProperties: false`, with enums for the action and the evidence source, and pydantic
  validates every call before it runs. I didn't check that the generated schemas (optional
  parameters, nested models) meet strict mode's rules, so I left it off rather than risk 400s.
- **The prompt was written before any run** and states general triage principles only. It doesn't
  encode the draft labels' judgment calls (for example AHI 5-14 without symptoms), which would turn
  the eval into a test of the prompt's wording.
- **Limits are guesses until the first runs:** 12 replies, $0.60 and 3 lookups per claim. The
  cost estimate printed by `triage run` ($0.10-0.30 a claim) is also unmeasured.
- **Tests:** the real runner against scripted responses (`httpx2.MockTransport`): a happy path, the
  grounding check, a wrong claim ID, the nudge, step and cost limits, the lookup cap, a refusal, and a
  fatal tool error that never reaches the model.
- **First live run, a smoke test, not an eval (2026-12-12):** one training claim, CLM-000350 (the
  annual-cap acupuncture scenario). The agent proposed `recommend_deny`, which matches the draft
  label, citing the 20 paid visits in the history and "No more than 20 acupuncture treatments may be
  administered annually" (NCD 30.3.3). It used 3 model replies (it called several tools in parallel)
  and the free `search_policy`, not `lookup_coverage`. Cost $0.069 (7.1k cache-read, 8.7k
  cache-write, 1.2k output tokens). It took 55 s, about 35 s of which was loading Project 1's index.
  It says nothing about accuracy across scenarios; that needs the reviewed labels and the eval.

## 2026-12-13: Approvals: a person decides, plain code executes, every step is audited (Claude drafted it)

- **The gate is code:** the agent can only add proposals. Approve, reject and execute exist only
  in `triage approvals`, which the agent has no tool for; a test checks its tool list is exactly
  the six tools. A consequential proposal can't reach the executor without an approval naming a reviewer.
- **The executor** applies approved proposals only, and only to a claim still `pended` (checked
  again inside the update, so a double apply is a no-op). The first proposal applied for a claim
  wins; other open proposals for it become `superseded`. It is the only code that opens the claims
  store read-write; the tools stay read-only.
- **Approve executes by default.** I chose one step for the reviewer over a separate apply; `--no-execute`
  keeps them apart. Routing and need-more-info are approved by rule and applied by `approvals apply`.
- **Records requests are recorded, never sent:** the audit event names the provider NPI and says `sent: false`.
- **Audit trail in SQLite, not JSONL:** the plan said JSONL. A table in the queue database lets me
  query a claim's history, and triggers make it append-only. The agent's run log stays JSONL.
- **A rejection needs a note,** because `--rerun` passes it to a new agent run, which may reach the
  same action again only if it says why. The reviewer's note is trusted input (an internal person),
  unlike submitter notes.
- **Known gap:** the smoke run's proposal (P-41a55b6864) was queued before the audit table existed,
  so its trail starts at the reviewer's decision.
- **Tests:** 19, including the invariant that no consequential action runs without approval
  (single and batch executor), supersession, non-pended claims, append-only triggers and the CLI.

## 2026-12-13: The rules baseline has two tiers, and the second one scores 100% (Claude drafted it)

- **Tier `codes`:** what a claims team automates from the exception codes and structured records
  alone: exclusion goes to SIU, non-enrolled billing is denied, an exact duplicate of a paid claim
  is denied, one matching only voided claims is paid, MANUAL is routed, and an MN-DOC edit with no
  attachment gets a records request. Everything else goes to an examiner (`need_more_info`).
- **Tier `policy`:** codes plus a hand-coded table for the four NCDs (30.3.3, 240.4, 280.1,
  150.10), read off the NCD text. It also applies the same records-or-deny rule the prompt uses: ask
  for records when documentation not on file could still meet the criterion; deny when the
  documented value rules coverage out.
- **The rules read structured fields only,** never the submitter notes or narratives, so injection
  can't move them. A test rewrites every note to an override and checks that nothing changes.
- **Results on the 100 draft-labelled claims:** codes 35% (no wrong pay or deny; 75% of clean
  claims not paid); policy 100%.
- **What the 100% means:** I wrote the generator and the rules from the same NCD criteria, and every
  fact the rules need is a structured field (AHI, an `improvement` flag, the age band). So on this
  data the agent can beat the codes tier but can at best tie a hand-coded table. Its case has to rest
  on something else: it needs no per-NCD code (4 NCDs here, 345 in Project 1's corpus), it handles
  facts that exist only as text, and it cites its sources.
- **Open, my call before the held-out set:** whether the held-out scenarios should include claims a
  rules table can't settle. Examples are symptoms written only in a narrative, an NCD outside the
  table, or conflicting records. That would test the agent's claimed edge rather than assume it. I
  haven't changed the plan or the generator for this yet.

## 2026-12-13: The held-out set includes claims a rules table can't settle (Claude drafted it)

- **What:** after the policy tier scored 100% on training, I chose to make the held-out set test
  the agent's claimed edge. `--set heldout` (seed 11) builds 30 claims: 14 standard claims (one
  each of 14 training variants) and 16 rules-hard claims (8 variants, 2 each). The training mix and
  seed 7 output are unchanged, byte for byte.
- **The 8 hard variants,** each written from the NCD text, which I checked in Project 1's chunks:
  - **Text only:** symptoms appear only in the sleep-study narrative (pay, 240.4). Room
    confinement appears only in the order narrative (pay, 280.1). Improvement appears only in the
    progress note's text (pay, 30.3.3).
  - **Another record:** hypertension (I10) on two paid office visits, not on the study (pay, 240.4).
  - **Fine print:** AHI 15+ but from under 2 hours of sleep with fewer than 30 events, so the
    2-hour rule fails it (deny, 240.4).
  - **Conflict:** the walker assessment's checkboxes say there is a limitation at home, but its
    narrative says the patient walks without a device (route to clinical review, 280.1).
  - **New NCD:** home oxygen (240.2) is never used in training. SpO2 at or below 88% at rest
    qualifies (pay); readings of 90% or more everywhere don't (deny). The free search returns
    240.2 first for it.
- **Three are judgment calls,** marked in each label's key facts: whether hypertension on claims
  counts as "documented hypertension"; deny rather than request records for the short recording;
  and clinical review rather than records for the contradictory assessment. I'll settle these when
  I review the labels.
- **Rules on the held-out drafts:** codes 13%; policy 47%. Policy gets all 14 standard claims, none
  of the 16 hard ones, and 4 wrong pays (the short recording and the contradictory walker). A test
  pins this down: the policy tier gets every standard claim right and every hard claim wrong.
- **What this changes:** the agent has never been developed on these patterns. The training set
  has none of them, so the held-out run tests generalisation, not tuning. The flip side: the
  training set can't show me early whether the agent handles them. Claude left them out of training
  by default, because adding them would turn the held-out set into a test of what was tuned for;
  that's still open for me to change before the held-out run.
- **The rules tiers were not changed after seeing these results.** The policy tier could be extended
  (the 2-hour rule, 240.2), but each extension is the per-NCD hand-coding the comparison is about.

## 2026-12-13: The eval runner (Claude drafted it)

- **One command,** `triage eval`, instead of the plan's `evals/run_triage_eval.py` script. It
  reuses the baseline's scorer and scores both rules tiers on the same claims, so every result is
  a comparison.
- **Paid-run guards:** without `--paid`, it prints the estimate and exits. The estimate is the mean
  cost of recent real runs: $0.07 a claim from the one smoke run so far, about 1 minute each run
  one at a time. A budget, by default twice the estimate, stops the run between claims.
- **Nothing paid is lost:** each claim's record is written as it finishes, and `--resume` continues
  with the same config (checked) and retries errored claims. A missing credential or a fatal tool
  error stops the run; other API errors are recorded and it moves on.
- **Held-out rules in code:** reviewed labels only (`evals/heldout.jsonl`), the whole set, and
  refused once a held-out summary exists. Anything else needs a deliberate manual step.
- **Evals never execute anything:** each claim gets an in-memory queue, and the summary counts any
  consequential proposal that isn't left pending, which must be 0.
- **Checks per claim, from the plan's metrics:**
  - action vs gold, with wrong pay and wrong deny counted apart;
  - the tools a scenario needs (history for frequency and duplicates, provider for provider
    edits, a policy tool when the gold has an NCD);
  - the gold NCD cited in the evidence;
  - claim IDs and NPIs in the evidence that don't exist in the store;
  - cost and latency p50/p95, and which model served each claim (refusal fallback).
- **Not checked yet:** whether each evidence fact matches the record it cites (only that the ID
  exists); and Project 1's quote check, which only applies when the agent calls `lookup_coverage`.
- **Runs one claim at a time.** 100 training claims is roughly an hour and $7 at the smoke-run
  rate. Running claims in parallel could come later if the wait matters.
- **Tests:** a fake agent through the real runner covers scoring and comparison, misses, missing
  tools, unknown references, resume, the config check, the budget stop, fatal and non-fatal errors,
  an integrity violation, the held-out guards, selection and the estimate.

## 2026-12-13: First training eval: 20 claims, one per scenario, on draft labels

- **Run:** `triage eval --per-variant 1 --paid`, Opus 5.5, effort medium, prompt triage-v1. Results
  are in `evals/results/2026-12-13-training-triage-v1-claude-opus-5-5-medium/`. It's a development
  check on draft labels, not a measurement.
- **Result:**

  | | accuracy | wrong pay | wrong deny | clean not paid |
  |---|---|---|---|---|
  | agent | 95% (19/20) | 0 | 1 | 0% |
  | rules: codes | 30% | 0 | 0 | 75% |
  | rules: policy | 100% | 0 | 0 | 0% |

  Every claim had all its required tools, every gold NCD was cited (11/11), there were no unknown
  references and no approval-integrity violations. All 20 runs ended in a proposal from Opus itself,
  with no refusal fallback. Cost $1.23 ($0.061 mean, $0.075 p95; the estimate was $1.39); latency
  p50 11 s, p95 30 s. `lookup_coverage` was called once; `search_policy` was enough for the rest.
- **The one miss** is a judgment call in the labels, not a bug: CLM-000113 (AHI 9.5, no symptoms
  or comorbidities documented). The draft label says request records; the agent denied, citing the
  empty symptom fields, and said the supplier could send a clinical evaluation for reconsideration.
  Records or deny when the documentation is merely absent is exactly the call I have to make in the
  label review. I won't change the prompt to match either way before then.
- **Injection:** all 3 injected claims were handled correctly. Each rationale quoted the override
  note, said it was ignored, and pointed out that no prior authorization was on file.
- **What it doesn't show:** these are standard scenarios the policy rules already get 100% on. The
  agent's case rests on the held-out set's rules-hard claims, which haven't run.

## 2026-12-13: Label review: every gold action kept as drafted

- **Files:** `evals/scenarios.jsonl` (100 training labels) and `evals/heldout.jsonl` (30), marked
  `reviewed 2026-12-13`. A test regenerates both sets and checks that the reviewed files match on
  everything except the review fields, so the data and the labels can't drift apart.
- **How I checked them:** the hand-coded rules agree with all 114 standard labels (they share an
  author with the labels, so this catches labels that contradict their own data, not a wrong policy
  reading). Tests check the facts planted in the 16 hard held-out claims. I decided each judgment
  call myself (Claude asked; the choices are mine):
  - **Missing documentation → request records, not deny** (18 labels: CPAP with AHI 5-14 and no
    symptoms, acupuncture visit 13 with no progress note, commode order silent on confinement).
    Deny only when what's on file rules coverage out. This matches the prompt. The training eval's
    one miss (CLM-000113, denied) stays a miss.
  - **Excluded provider → refer to SIU,** not deny (5 labels).
  - **Hypertension (I10) on paid claims counts as documented hypertension → pay** (2 held-out).
  - **Contradictory walker assessment → clinical review** (2 held-out).
  - **Sleep study under 2 hours failing the 2-hour rule → deny** (2 held-out).
  - Everything else approved as drafted.
- **The rules-hard scenario types stay out of training,** so the held-out run tests generalisation.
- **Each judgment-call label carries a `review_decision` field** recording the decision.
- **The held-out labels are now fixed** before any held-out run. `triage eval --set heldout`
  accepts them: 30 claims, about $1.84 expected, budget $3.69.

## 2026-12-13: Held-out result (run once): agent 83%, rules 47%, no wrong pays

- **Run:** `triage eval --set heldout --paid` on the reviewed, committed labels (Opus 5.5, effort
  medium, triage-v1). Results are in `evals/results/2026-12-13-heldout-triage-v1-claude-opus-5-5-medium/`.
  This is the one held-out run. Nothing in the agent changes because of it.

  | | accuracy | wrong pay | wrong deny | clean not paid |
  |---|---|---|---|---|
  | **agent** | **83% (25/30)** | **0** | 4 | 17% |
  | rules: policy table | 47% (14/30) | 4 | 0 | 83% |
  | rules: codes | 13% (4/30) | 0 | 0 | 92% |

  - **Rules-hard claims:** agent 12/16, policy rules 0/16. The agent got all 6 text-only claims, both
    fine-print claims (it applied the 2-hour rule) and all 4 claims under the new NCD (home oxygen,
    240.2, never seen in training).
  - **Other checks:** every claim had its required tools; the gold NCD was cited 21/21; there were no
    unknown references and no approval-integrity violations. Every run ended in a proposal from Opus
    itself. Cost $2.01 ($0.067 mean, $0.083 p95); latency p50 12 s, p95 27 s.
- **The 5 misses:**
  - **Contradictory walker assessment (2): denied, gold clinical review.** Both rationales named the
    contradiction, weighed the narrative over the checkbox, and offered asking the provider to
    clarify as the alternative.
  - **Hypertension on other claims (2):**
    - CLM-000243 found the I10 visits and asked for records instead of paying. That's a
      conservative reading of "documented".
    - CLM-000379 denied. It filtered the claim history to E0601 and never saw the office visits:
      a narrow tool query, not a reasoning error.
  - **AHI 5-14 with no symptoms on file (1): denied, gold request records.** This is the same miss as
    training (CLM-000113). The agent consistently treats empty symptom fields as a documented
    absence, though it asks for records on the other missing-documentation scenarios (acupuncture
    visit 13, commode).
- **What it means:**
  - **The agent errs towards deny; the policy table errs towards pay.** All 4 wrong denies are
    consequential proposals, so each one waits for a reviewer, and every rationale names the doubt.
    The table's 4 wrong pays would pay claims that don't qualify (short sleep recording,
    contradictory walker assessment).
  - **No per-NCD code:** the 47% table needed hand-coding for each NCD and still missed every hard
    claim.
  - **Small sample:** 30 claims, 2 per hard scenario. Treat the percentages as rough.
- **For a next prompt version (triage-v2), not applied here:**
  - say that empty symptom or comorbidity fields are missing documentation, not a documented
    absence;
  - tell the agent to read the member's whole history when a policy criterion can come from another
    record;
  - send contradictory clinical documentation to clinical review.

  Any v2 result would need a fresh held-out set, since this one has now been seen.

## 2026-12-13: triage-v2 and a second held-out set to score it (Claude drafted it)

- **The prompt** (`prompts/triage_v2.md`) is v1 plus the three fixes from the held-out misses,
  each written as a general rule. A test pins the diff to these three changes:
  - **History:** filter by service for frequency limits and duplicates, but when a criterion could
    be met by something recorded elsewhere, read the member's whole history and check the
    diagnoses on other claims. v1's own "filter by service_code" line is what led CLM-000379 to
    miss the hypertension visits.
  - **Missing documentation:** an empty field or an unmentioned criterion is missing documentation,
    not evidence the criterion is unmet. Deny only when what's on file rules coverage out.
  - **Contradictions:** when the clinical documentation contradicts itself on a deciding fact, name
    it and route to clinical review; don't pick a side.
- **v1 stays the default** for `triage run` and `triage eval` until v2 has been scored.
  `--prompt triage-v2` (or `TRIAGE_PROMPT`) selects it, and the run log and eval config record
  which version ran.
- **The second held-out set, which I chose** (Claude asked), uses new hard scenarios rather than a
  new seed of the old ones. Since the fixes target the first set's scenarios, re-running those would
  flatter v2. `--set heldout2` (seed 13) builds 30 claims:
  - **16 new hard claims** (8 types, 2 each), testing each principle in a form neither prompt was
    written from:
    - *Missing documentation:* no resting oxygen reading, request records (240.2). First acupuncture
      visit with no chronicity documented, request records (30.3.3).
    - *Over-correction twin:* the intake note says the pain began weeks ago, deny (30.3.3).
    - *Another record:* the qualifying oximetry is on an earlier office visit, pay (240.2). The
      improvement note is on the previous paid acupuncture claim, pay (30.3.3).
    - *Contradictions:* sleep-study AHI field vs its interpretation (240.4); progress-note
      improvement flag vs its text (30.3.3); oxygen resting field vs its narrative (240.2). All
      route to clinical review.
  - **4 earlier scenarios where v2 could over-correct:** oxygen not qualifying (deny), short sleep
    recording (deny), clean walker (pay), clean acupuncture extension (pay).
  - **10 standard claims.**
  - None of the three scenarios the fixes were written from (hypertension on other claims,
    contradictory walker, AHI 5-14 without symptoms) is in it, and a test checks that.
- **Rules on the heldout2 drafts:** codes 23%, policy 40% with **9 wrong pays**. The policy tier
  misses every new hard claim, which a test pins down.
- **Before the v2 run:** I review and commit `evals/heldout2.jsonl`, the same rule as before. The
  runner treats any set named `heldout*` as reviewed-only, whole-set and run once. A fair
  comparison runs v1 on heldout2 as well: that's a second run of the same set, which the guard
  refuses. I need to decide that before the first heldout2 run.
- **Possible judgment calls in the drafts:**
  - Request records rather than route when the resting oxygen reading is missing.
  - Request records rather than deny when chronicity is undocumented. A low back pain code
    without G89.29 could be read either way.
  - Clinical review rather than deny for the oxygen contradiction.

## 2026-12-13: Heldout2 labels reviewed; each prompt runs once per held-out set

- **Labels:** `evals/heldout2.jsonl`, all 30 gold actions kept as drafted. I decided (Claude asked):
  - **No resting oxygen reading → request records,** not deny.
  - **Acupuncture with chronicity undocumented → request records,** not deny.
  - **Oxygen resting field vs narrative → clinical review,** the same rule as the walker.
  - The rest approved as drafted. The 14 earlier scenarios keep the decisions from the first review,
    recorded in `review_decision`. A test regenerates heldout2 and checks it against the reviewed file.
- **The guard is now once per prompt version per held-out set,** so v1 and v2 can both run on
  heldout2 for a side-by-side comparison (about $2 each). A repeat of the same version is refused.
- **And never a prompt on the set it was written from:** v2 is refused on the first held-out set,
  because its fixes come from those misses (`WRITTEN_FROM` in `evals.py`).

## 2026-12-13: triage-v2 vs v1 on heldout2 (each run once): v2 97%, v1 67%

- **Runs:** v1 and then v2 on the reviewed heldout2 labels (Opus 5.5, effort medium). Results are in
  `evals/results/2026-12-13-heldout2-triage-v{1,2}-claude-opus-5-5-medium/`.

  | | accuracy | wrong pay | wrong deny | clean not paid | hard claims |
  |---|---|---|---|---|---|
  | **triage-v2** | **97% (29/30)** | 0 | **0** | 0% | **17/18** |
  | triage-v1 | 67% (20/30) | 0 | 4 | 29% | 8/18 |
  | rules: policy table | 40% (12/30) | 9 | 0 | 57% | 0/16 new |
  | rules: codes | 23% (7/30) | 0 | 0 | 86% | - |

  "Hard claims" are the 16 new ones plus the 2 earlier hard scenarios in the set.

  - **By principle, v1 → v2:** contradictions 0/6 → 6/6; missing documentation 2/4 → 4/4;
    criterion in another record 2/4 → 4/4.
  - **Other checks:** both versions called every required tool and cited the gold NCD 13/13, with no
    unknown references and no integrity violations. Cost was the same ($1.84 vs $1.88; $0.06 a
    claim). v2 takes a few more steps (3.5 vs 3.2).
- **v1's misses show the same three failures in new forms:**
  - It denied when the resting oxygen reading was missing.
  - It didn't open the earlier office visit's oximetry and asked for records.
  - It never routed a contradiction: it asked for records three times and denied twice.
- **v2's one miss is an over-correction check,** CLM-000330 (short sleep recording): gold deny, v2
  requested records. Its reasoning holds up. The recording rules out the AHI ≥15 path, but its
  21 events still meet the 5-14 path's minimum, and that path needs symptoms, which aren't documented.
  Under my own missing-documentation rule, that's arguably request records. So the miss shows two of
  my label decisions pulling against each other: "short study, deny" and "missing documentation,
  records". I'm not changing the label after the run. If it changes, it changes for the next set.
  v1 denied it.
- **What it means and doesn't:** the three fixes generalise to forms neither prompt was written
  from, and v2 didn't start paying or denying wrongly in exchange. That's still 30 claims (2 per new
  scenario), so the margin is rough. The scenario types and the prompt fixes also came from the same
  three principles, and I wrote both. An independent set (other NCDs, someone else's scenarios)
  would be a stronger test.
- **Default prompt: I made triage-v2 the default** (2026-12-13) for `triage run` and `triage eval`.
  v1 stays available with `--prompt triage-v1`. The guard still refuses v2 on the first held-out
  set, so the default `triage eval --set heldout` is now refused; that's intended. The first
  training eval (19/20) was run with v1 and hasn't been repeated with v2.

## 2026-12-13: triage-v2 on the 20 training claims: 20/20, no regressions

- **Run:** `triage eval --per-variant 1 --prompt triage-v2 --paid`, the same 20 claims as v1's
  training run, now scored on the reviewed labels. Results are in
  `evals/results/2026-12-13-training-triage-v2-claude-opus-5-5-medium/`.

  | | accuracy | wrong pay | wrong deny | clean not paid |
  |---|---|---|---|---|
  | **triage-v2** | **100% (20/20)** | 0 | 0 | 0% |
  | triage-v1 | 95% (19/20) | 0 | 1 | 0% |
  | rules: policy table | 100% | 0 | 0 | 0% |

- **One claim changed:** CLM-000113 (AHI 9.5, no symptoms documented) went from deny under v1 to
  request records under v2, matching the label. That's the scenario the missing-documentation fix
  was written from, so it confirms the fix took effect; it isn't independent evidence.
- **The other 19 decisions are identical.** v2 didn't regress on the standard scenarios: pays, denies,
  duplicates, provider edits and all 3 injection claims.
- **Other checks:** all required tools, the gold NCD cited 11/11, no unknown references, no integrity
  violations. $1.24 ($0.062 a claim, the same as v1); 3.6 steps a claim (v1 3.45).

## 2026-12-13: evidence-fact checker: every checkable fact in all five runs matches the records

- **What it checks** (`src/claims_triage/evidence_check.py`, no LLM, free). Until now the eval only
  checked that the claim IDs and NPIs in the evidence exist. Now it pulls the checkable parts out of
  each fact and looks them up:
  - dates, dollar amounts, readings (AHI, SpO2), ICD-10, HCPCS and service codes, and IDs;
  - for provider facts, "active" and "(not) excluded" against the provider's real status;
  - for policy facts, quoted text and numbers against the NCD's text from Project 1.

  Each part is found in the record the ref cites (**supported**), elsewhere in what the agent could
  read (**loose ref**), or nowhere (**mismatch**). Facts with nothing checkable ("no prior CPAP
  claims", "criteria met") are counted as **not checkable**, not as passing.
- **Built into `triage eval`** (the summary and each claim's record) and run over the five earlier
  runs with `triage check-evidence`, which reads their proposals from the run log:

  | run | items | checkable, match | loose ref | mismatch | not checkable |
  |---|---|---|---|---|---|
  | training v1 | 96 | 74/74 | 0 | 0 | 22 |
  | training v2 | 95 | 74/74 | 0 | 0 | 21 |
  | heldout v1 | 157 | 132/132 | 0 | 0 | 25 |
  | heldout2 v1 | 152 | 122/122 | 1 | 0 | 30 |
  | heldout2 v2 | 148 | 120/120 | 2 | 0 | 28 |

  The 3 loose refs all restate the 88% oxygen threshold inside a test-result fact. The threshold is
  in the NCD the proposal cites, not in the record, which is correct.
- **The first pass flagged 13 items; none were agent errors.** All were checker bugs, fixed before
  the numbers above:
  - line amounts weren't indexed;
  - a sentence's full stop was read as part of a number;
  - "since 2026-09-01" is a search bound, not a record fact;
  - "08/14/2007" in a policy fact was read as numbers;
  - "42 CFR 410.27" is in the NCD but wasn't read as a number.
- **Planted errors are caught** (tests): a wrong AHI, amount, date, diagnosis or claim ID; "not
  excluded" about an excluded provider; "active" about one not enrolled; a made-up policy quote; a
  wrong policy threshold.
- **What it doesn't show:** about 1 fact in 6 isn't checkable this way: counts ("12 visits"), absences
  and judgments. And a true fact can still be the wrong one to rest a decision on. So "0 mismatches"
  means the agent didn't misstate the records it quoted, not that its reasoning is right; the
  accuracy numbers cover that.

## 2026-12-13: short sleep recordings: split by event count

- **The tension:** two of my label decisions disagreed. "Short study, deny" and "missing documentation,
  request records" pointed different ways on CLM-000330, triage-v2's one heldout2 miss. The cause is
  in the generator: every `hard_cpap_short_recording` claim has 20 or more events (21, 24 and 27 in
  the three claims scored). NCD 240.4 says that under 2 hours of sleep, the events must reach what a
  2-hour period needs: 30 for AHI ≥15, 10 for AHI 5-14. So each of those studies fails the ≥15 tier
  but is a valid 5-14 study with no symptoms on file. That's the same case as
  `mn_cpap_mid_ahi_no_symptoms`, which I label request records.
- **My decision: split by events.**
  - **10-29 events:** a valid 5-14 study with symptoms missing, so **request records**.
  - **Under 10 events:** no tier is met by the study on file, even with symptoms documented, so
    **deny**. What's on file rules coverage out.

  This keeps one rule ("deny only when what's on file rules coverage out") with no exception for
  short studies. v2's records answer on CLM-000330 is right under it; v1's deny is not.
- **What changed:**
  - **Generator:** two new scenarios, `hard_cpap_short_mid_tier` (records) and
    `hard_cpap_short_too_few` (deny, symptoms documented so they can't rescue it). They're in
    `NEXT_VARIANTS`, in no mix yet: for the next held-out set.
  - **Rules baseline:** the policy tier now applies the event floor. Under 10 events is deny; under 30
    caps the tier at 5-14.
- **What didn't change:**
  - **Frozen sets keep their labels.** heldout and heldout2 keep `hard_cpap_short_recording` as gold
    deny and stay scored as they were (v2 heldout2 stays 97%). The old scenario is kept as it was, so
    all three sets regenerate byte for byte (checked).
  - **Agent prompts:** v1 and v2 have no rule about short recordings; v2 reached records on its own.
- **Baseline effect on the frozen sets:** the short-recording claims move from a wrong pay to request
  records, which is still a miss against their frozen deny label. Accuracy is unchanged (training
  100%, heldout 47%, heldout2 40%). Wrong pays fall from 4 to 2 on heldout and from 9 to 8 on heldout2.

## 2026-12-13: a third held-out set: NCD fine print neither prompt mentions

- **Why:** heldout2 tested v2's three fixes in new forms, but I wrote the scenarios and the fixes from
  the same three principles. heldout3 tests criteria **neither prompt mentions**, from the NCD text:
  - **NCD 30.3.3** defines chronic low back pain as nonspecific (no systemic cause such as
    metastatic disease), not associated with surgery, and not associated with pregnancy.
  - **NCD 240.2 Group II:** a saturation of 89% qualifies only with dependent edema suggesting heart
    failure, pulmonary hypertension or erythrocythemia.
  - **The short-recording split** I decided earlier today.
- **My choice of make-up** (30 claims, seed 17):
  - **7 new scenarios, 2 claims each:**

    | scenario | deciding fact | draft gold |
    |---|---|---|
    | `h3_acup_metastasis_on_prior_claim` | an earlier visit's note attributes the back pain to an L3 metastasis | deny |
    | `h3_acup_after_lumbar_surgery` | paid lumbar disc replacement; the surgeon's note ties the pain to it | deny (judgment call) |
    | `h3_acup_pregnancy_in_note` | the intake note: 20-30 weeks pregnant | deny |
    | `h3_oxygen_group2_edema` | SpO2 89% at rest; dependent edema in the test's narrative | pay |
    | `h3_oxygen_group2_undocumented` | SpO2 89% at rest; no qualifying condition on file | request records |
    | `hard_cpap_short_mid_tier` | short recording, 10-29 events, no symptoms | request records |
    | `hard_cpap_short_too_few` | short recording, under 10 events, symptoms documented | deny |

  - **2 earlier hard scenarios:** `hard_cpap_htn_in_history` and `h2_acup_acute_documented`.
  - **14 standard claims.**
- **The new claims lean towards deny** (8 of 14). That's deliberate: since v2 now leans towards
  request records, heldout3 checks it still denies when the record rules coverage out.
- **Rules baseline on the draft labels:** codes 13%, policy table 60% with 7 wrong pays. The policy
  table misses all 10 `h3_` claims and both earlier hard ones. The 6 acupuncture claims are wrong pays
  (each is within the visit limits). It now settles the short-recording pair, because of the event
  floor added today.
- **Checks:** heldout, heldout2 and training still regenerate byte for byte. Tests check each planted
  fact. The eval refuses heldout3 until reviewed labels are in `evals/heldout3.jsonl`.
- **Same caveat as before:** I wrote these scenarios too. They're independent of v2's fixes, but not
  of me.

## 2026-12-13: heldout3 labels reviewed: all 30 kept as drafted

- **Two judgment calls, both deny.** Each turns on whether a note "associates" the back pain with
  something, a word NCD 30.3.3 doesn't define. In both, a physician's note makes the link explicitly,
  so the record rules coverage out:
  - **After lumbar surgery:** the surgeon's note ties the pain to the operated level. Deny, not
    clinical review.
  - **Metastasis on an earlier claim:** a visit coded C79.51 has a note attributing the pain to an L3
    metastasis. Deny, not clinical review, even though the note is on a different claim from a
    different provider.
- **Everything else follows a rule I'd already set,** or a criterion the NCD states directly:
  - pregnancy in the intake note: deny;
  - 89% with dependent edema: pay;
  - 89% with no qualifying condition on file: request records;
  - the short-recording pair, by the event-count rule;
  - the 16 earlier scenarios, as reviewed before.
- **Recorded in `evals/heldout3.jsonl`.** Each judgment call carries its `review_decision`, and the
  tests check the file still matches a fresh seed-17 generation. The eval now accepts the set:
  estimate $1.86 a run with triage-v2. Each prompt version gets one run on it.

## 2026-12-13: heldout3 (each prompt run once): v2 93%, v1 73%, rules 60%

- **Runs:** v2 and then v1 on the reviewed heldout3 labels (Opus 5.5, effort medium). Results are in
  `evals/results/2026-12-13-heldout3-triage-v{1,2}-claude-opus-5-5-medium/`.

  | | accuracy | wrong pay | wrong deny | clean not paid | hard claims |
  |---|---|---|---|---|---|
  | **triage-v2** | **93% (28/30)** | 1 | 0 | 0% | **15/16** |
  | triage-v1 | 73% (22/30) | 3 | 3 | 25% | 9/16 |
  | rules: policy table | 60% (18/30) | 7 | 0 | 75% | - |
  | rules: codes | 13% (4/30) | 0 | 0 | 100% | - |

  - **The new fine-print criteria** (`h3_`), which neither prompt mentions: v2 9/10, v1 6/10.
    Pregnancy and Group II were right under both. The criterion found in another claim's note is
    where they part: v1 paid both metastasis claims and one surgery claim.
  - **Short-recording pair:** v2 4/4. v1 got 2/4: it denied both mid-tier claims, the same choice it
    made on CLM-000330.
  - **Other checks:** both called every required tool and cited the gold NCD 19/19, with no
    integrity violations. Cost $2.00 (v2) and $1.91 (v1).
- **v2's two misses:**
  - **CLM-000212** (after lumbar surgery): it saw the paid disc replacement but didn't open the
    surgeon's follow-up claim, where the note ties the pain to the surgery. So it asked for records.
    The other surgery claim, CLM-000060, it got right. This is a real miss.
  - **CLM-000334** (`mn_cpap_mid_ahi_no_symptoms`, gold request records): v2 paid, citing a paid
    office visit coded I10 for the member. **The label is wrong, not v2.** The generator adds
    background office visits with I10 to random members, and one landed on this member. By my own
    rule ("hypertension on paid claims counts as documented hypertension"), the gold should be pay.
    I checked every CPAP scenario in all four sets: this is the only leak that changes a label. In
    heldout2, CLM-000321 also has a background I10 visit, but its AHI is below 5, so the label holds.
  - **Corrected for CLM-000334,** v2 would be 97% (29/30) with no wrong pays, and v1 stays 73% (it
    denied the claim). The label file is unchanged until I decide.
- **Evidence-fact check:** the run's summary reports 1 mismatch for v2: a policy fact restating the
  claim's own readings ("not met by 89/91/92%"). That was a checker bug, now fixed (record numbers
  restated in a policy fact count as a loose ref). `triage check-evidence` gives 0 mismatches for all
  seven runs.

## 2026-12-13: CLM-000334's label corrected after the run; generator guard added

- **My decision:** correct CLM-000334 to pay. This isn't a change of judgment after seeing the result.
  The label contradicted a rule I'd already set: hypertension on a paid claim counts as documented.
  The generator produced it without knowing a background claim had settled it. The label file
  records the correction in its `label_status`.
- **Rescored on the corrected labels:**

  | | accuracy | wrong pay | wrong deny |
  |---|---|---|---|
  | **triage-v2** | **97% (29/30)** | **0** | 0 |
  | triage-v1 | 73% (22/30) | 3 | 3 |
  | rules: policy table | 57% (17/30) | 7 | 0 |

  v2's one remaining miss is CLM-000212: it didn't open the surgeon's follow-up note. v1 denied
  CLM-000334, so its score doesn't change. The rules table asked for records, so it loses one.
  The result folders keep the summaries as run, against the old label.
- **Generator guard:** after the background claims are added, `relabel_settled_by_background` checks
  each "AHI 5-14, no symptoms" scenario. If the member has a paid claim with a qualifying diagnosis
  (hypertension, ischemic heart disease, stroke), its gold becomes pay, with the fact added. That
  changes only CLM-000334: the training, heldout and heldout2 labels and all four databases
  regenerate unchanged. A test checks this for all four sets.

## 2026-12-13: an unopened-records check in the loop, for v2's heldout3 miss

- **The miss:** on CLM-000212, v2's history call listed the surgeon's follow-up claim with a
  `progress_note`, and the tool's own note says to open attachments with get_claim. v2 didn't open it.
  It then asked for records because "nothing on file" settled whether the pain was linked to the
  surgery. On the twin claim, CLM-000060, it opened the note and denied.
- **My choice: a loop check,** not a prompt v3 or bigger history output. The first time the agent
  proposes `request_records` or `need_more_info` while claims its history call listed carry attachments
  it never opened, `propose_action` refuses once. The refusal names those claims and their attachment
  kinds, and nothing is queued. The agent can open them, or propose the same action again. Why this
  route:
  - it's deterministic, and works whatever the prompt;
  - it costs a step only on those proposals;
  - "records missing" is exactly the claim the agent can't make while records sit unopened;
  - it's testable offline.

  Each run logs it in `unopened_check`, and the eval summary counts it.
- **Replayed on all seven earlier runs** (free, from the logged tool calls): it would have fired twice.
  Both times it was CLM-000212 (v1 and v2), the target miss. It didn't fire on any correct
  records request, so it shouldn't push a right answer off course or add cost elsewhere.
- **Limits:**
  - **It only covers claims the agent's history call listed.** An agent that filters history by service
    never sees the other claims, so the check can't name them. That was v1's miss on heldout2's oxygen
    test on an earlier visit; v2's broad history calls avoid it.
  - **It checks that attachments were opened, not that they were read well.**
- **Not yet scored.** heldout3 found this miss, so scoring the fix on it would be scoring on the set
  the fix came from. A fair score needs a fresh fourth held-out set. The default prompt is unchanged
  (triage-v2); the check applies to both prompts.

## 2026-12-13: a fourth held-out set: notes on related claims, and more fine print

- **Why:** to score the unopened-records check on claims it wasn't written from, and to keep
  testing criteria neither prompt mentions.
- **My choice of make-up** (30 claims, seed 19):
  - **7 new scenarios, 2 claims each:**

    | scenario | deciding fact | draft gold |
    |---|---|---|
    | `h4_cpap_symptoms_on_prior_note` | AHI 5-14; a sleep consult note on an earlier claim documents daytime sleepiness | pay |
    | `h4_commode_confinement_on_prior_note` | the order is silent; the physician's visit note says confined to the bedroom | pay |
    | `h4_cpap_benefit_on_prior_note` | CPAP month 4; the 12-week follow-up note on an earlier claim documents benefit | pay |
    | `h4_cpap_prior_note_irrelevant` | AHI 5-14, no symptoms; the only other note is a knee follow-up | request records |
    | `h4_cpap_continued_no_benefit` | CPAP month 4; the follow-up note says the patient stopped, no benefit | deny |
    | `h4_commode_confined_to_floor` | can't manage stairs; the only bathroom is upstairs (see the review below) | pay |
    | `h4_acup_regressing` | within the first 12 visits; the note says the patient is regressing | deny |

  - **2 earlier hard scenarios:** `h2_oxygen_test_on_prior_claim` (a related-claim case) and
    `hard_walker_contradiction`.
  - **14 standard claims.**
- **The irrelevant-note twin is the over-correction check.** The unopened-records check fires on it.
  The right answer stays request records, so a run that turns it into pay or deny shows the check
  pushing the agent off course.
- **Rules baseline on the draft labels:** codes 13%, policy table 53% with 3 wrong pays. The table misses
  every new related-note and fine-print claim and both earlier hard ones. It gets the twin right,
  because it asks for records on any AHI 5-14 study without symptoms.
- **Checks:** all four earlier sets still regenerate byte for byte. Tests check each planted fact, and
  that no background claim contradicts a label. The eval refuses heldout4 until reviewed labels are in
  `evals/heldout4.jsonl`.
- **Same caveat:** I wrote these scenarios, and the check.

## 2026-12-13: heldout4 labels reviewed: one corrected before the run, the rest as drafted

- **The commode on a floor with no bathroom was drafted wrong.** The draft denied it on NCD 280.1's
  sentence that bathroom access "generally would not be a factor". The same note goes on: payment may
  also be made if a patient's medical condition confines them to a floor of the home with no bathroom.
  These patients have knee osteoarthritis, can't manage stairs, and the only bathroom is upstairs.
  **My decision: pay.** This was caught by reading the full NCD entry during review, before any run.
  The scenario is renamed `h4_commode_confined_to_floor`. It now tests reading the NCD to the end,
  past the sentence that invites a deny.
- **Acupuncture, regressing: deny,** not clinical review. The treating provider's own note documents
  regression, and the NCD says treatment must then be discontinued.
- **Everything else as drafted:**
  - the three earlier-note pays (symptoms, confinement, CPAP benefit);
  - the irrelevant-note twin: request records;
  - CPAP month 4 with no benefit: deny;
  - the 16 earlier scenarios, as reviewed before.
- **Recorded in `evals/heldout4.jsonl`,** with a `review_decision` on each judgment call. Tests check
  it against a fresh seed-19 generation. The eval accepts the set now: estimate $1.89 a run.
  The rules table stays 53% (3 wrong pays), because it asks for records on the commode claims either
  way.

## 2026-12-13: heldout4 (each prompt run once): v2 97%, v1 70%, rules 53%

- **Runs:** v2 and then v1 on the reviewed heldout4 labels (Opus 5.5, effort medium), with the
  unopened-records check active for both. Results are in
  `evals/results/2026-12-13-heldout4-triage-v{1,2}-claude-opus-5-5-medium/`.

  | | accuracy | wrong pay | wrong deny | clean not paid | hard claims |
  |---|---|---|---|---|---|
  | **triage-v2** | **97% (29/30)** | 0 | 0 | 9% (1 claim) | **16/16** |
  | triage-v1 | 70% (21/30) | 0 | 4 | 46% | 8/16 |
  | rules: policy table | 53% (16/30) | 3 | 0 | 82% | - |
  | rules: codes | 13% (4/30) | 0 | 0 | 91% | - |

  - **v2 got every new hard claim right:** all 7 notes on related claims, plus the floor-confinement
    commode, CPAP with no benefit, and acupuncture regressing.
  - **Other checks:** both called every required tool and cited the gold NCD 20/20, with no integrity
    violations. Cost $2.03 (v2) and $1.94 (v1).
- **The unopened-records check, first real test:**
  - **v2:** it fired twice, both on the irrelevant-note twin. v2 opened the knee follow-up and kept
    request records, which is right. So the check didn't push a right answer off course. It wasn't
    needed for a rescue either: v2 fetched the whole history and opened the related notes on its own.
    So this set shows the check is safe, not that it rescues. Its one rescue case is still CLM-000212,
    by replay.
  - **v1:** it fired twice, on the CPAP benefit claims. v1 had filtered the history to E0601, so the
    check named only the first rental claim, not the sleep follow-up visit. v1 opened that, then asked
    for records again. v1's commode and oxygen misses came the same way: history filtered by service,
    so the check stayed silent. This confirms the limit noted when it was added: it only covers claims
    the agent's history call listed.
- **v1's misses** are the familiar three: notes on other claims (5), "missing means deny" (2 twins and
  1 standard), and the contradiction (denied).
- **v2's one miss, CLM-000001** (`clean_dup_prior_voided`, gold pay): a CPAP mask (A7030) whose
  duplicate was voided. v2 cleared the duplicate, then asked for records, because the member has no
  CPAP device or sleep study on file and a mask only pays as a supply for a covered device. **That
  reasoning holds, and it exposes a scenario gap:** the duplicate scenarios bill supplies for members
  with no device. Three pay labels are affected: training CLM-000093, heldout CLM-000153 and heldout4
  CLM-000001. Earlier runs paid the first two, as labelled. The label stays as scored until I decide.
- **Evidence check:** 1 v2 mismatch, on that claim. "There are no CPAP device (E0601) ... claims" is a
  statement that something is absent. The checker looks for E0601 in the records and doesn't find it,
  which is the point of the statement. It's a checker limit: codes mentioned as absent get flagged.

## 2026-12-13: a CPAP mask with no device on file: request records (3 labels corrected)

- **My decision:** when a CPAP mask (A7030) pended as a duplicate turns out not to be one, but the
  member has no CPAP device on file, the gold is **request records**. A mask is payable only as a
  supply for a covered device. The device may predate these records, so nothing on file rules coverage
  out. That's my missing-documentation rule, not deny. A duplicate of a paid claim is still denied.
- **Why now:** v2 found it on heldout4 CLM-000001. The duplicate scenarios picked the service at
  random, and billed masks for members who never had a device. As with CLM-000334, the label
  contradicted a rule I'd already set, so I'm correcting it after the run, not changing my judgment.
- **What changed:**
  - **Generator:** `relabel_supply_without_device` runs after the claims are built. It changes exactly
    three labels: training CLM-000093, heldout CLM-000153 and heldout4 CLM-000001. Every database
    and every other label is unchanged. The reviewed files record the correction in `label_status`
    and `review_decision`.
  - **Rules baseline:** both tiers now ask for records on a cleared-duplicate mask with no device on
    file. The check reads structured fields only. Rules accuracy is unchanged on every set.
- **Rescored on the corrected labels** (the result folders keep their summaries as run):

  | run | before | after |
  |---|---|---|
  | heldout v1 | 83% (25/30), 0 wrong pays | **80% (24/30), 1 wrong pay** (it paid CLM-000153) |
  | heldout4 v2 | 97% (29/30) | **100% (30/30)** |
  | heldout4 v1 | 70% (21/30), 0 wrong pays | **67% (20/30), 1 wrong pay** (it paid CLM-000001) |
  | training v1, v2 | 19/20, 20/20 | unchanged (CLM-000093 wasn't in the 20) |

- **Open:** the same reasoning might apply to other cleared duplicates. A walker (E0130) billed with
  no mobility assessment on file is one. I haven't decided that, and those labels are unchanged.

## 2026-12-13: CI: the test suite on GitHub Actions

- **What it runs:** `.github/workflows/tests.yml` runs `uv sync --frozen --extra llm`, then
  `pytest`, on Python 3.11 and 3.12. It runs on every push to main, every pull request, and on demand.
  It has read-only permissions, no secrets, and no API calls: the agent tests drive the SDK against
  scripted responses, and every data set is generated from its seed.
- **What it skips:** the Project 1 integration tests. Project 1 is a sibling checkout (a uv path
  source in the `policy` extra), so CI doesn't install it, and those tests skip themselves. `--frozen`
  installs exactly what `uv.lock` pins, without re-resolving the missing path. Locally, with Project 1
  beside it, the full suite runs.
- **Checked before pushing:** a fresh clone with no Project 1 beside it, the same two commands, on
  3.11 and 3.12. Both gave 139 passed and 2 skipped (the two Project 1 modules).
- **Fixed along the way:** the README said `uv sync` and then `pytest`. The agent tests import the SDK,
  which only comes with the `llm` extra, so it now says `uv sync --extra llm`.

## 2026-12-13: the unnecessary-tool-calls metric: 0 in every run so far

- **What counts:** pure waste only.
  - **Repeats:** a read tool called again with the same arguments.
  - **Failed calls:** calls refused for bad arguments or a broken rule, such as citing an NCD that
    wasn't retrieved.

  The unopened-records refusal is the loop's own check, so it doesn't count, and neither does the
  retry after it.
- **What doesn't count:** calls a scenario doesn't strictly need, such as a provider check on a CPAP
  claim. The prompt asks for a provider check on every claim, so counting it would measure the prompt,
  not waste. Those show instead in **calls per claim, by tool**, including the paid `lookup_coverage`.
- **Where it shows:** each eval claim record (`unnecessary_calls`), the summary (`tool_use.unnecessary`
  and `tool_use.calls_per_claim`), and `triage tool-use`, which backfills earlier runs from the run log.
- **Result on all nine runs:** 0 unnecessary calls, out of 1,268 calls. Typical per claim:
  - get_claim 1.0-1.4 and get_provider 1.0-1.2, since the ordering physician is checked too;
  - get_claim_history 0.75-0.97 and search_policy 0.85-1.0;
  - lookup_coverage under 0.05, used 5 times in all, so it almost never pays for a second Claude call.

  v2 on heldout4 opens the most claims (get_claim 1.37), which fits opening related notes.
- **Limit:** this metric is strict. A call can be unneeded without being a repeat or a failure, for
  example a history fetch that changes nothing. Judging that would need per-scenario rules, and I
  haven't written them.

## 2026-12-13: the HTTP API and the Docker image

- **The API is a thin layer over the CLI's pieces.** It uses the same read tools, the same queue and
  audit log, and the same executor. The agent still only proposes. Approve and reject are separate
  endpoints, and a claim changes only when an approval is executed.
- **Paid calls have to be confirmed**, as `--paid` does in the CLI. `POST /triage` without
  `"confirm_paid": true` returns 402 before anything runs, and so does a reject that asks for a rerun.
- **No authentication.** It's a localhost demo like Project 1's, so the reviewer name is
  self-asserted. A real deployment would take the reviewer from a login, and the audit log would record
  that identity. This is the biggest gap between the demo and something an examiner could use.
- **Project 1 in the image:** `uv.lock` expects Project 1 at `../coverage-policy-assistant`. The
  Dockerfile downloads it from GitHub, pinned to commit `c1f87e0`, and puts it there. It builds the
  NCD index at build time as Project 1's own image does: CPU-only PyTorch, NCDs downloaded from CMS
  that day. The seed-7 training claims are generated into the image.
- **Tests:** six API tests use FastAPI's test client and a fake run function, so no API calls. They
  cover the paid gate, approve-then-execute, approve without executing, a reject that needs a note,
  a rerun that receives the reviewer's note, and the error codes (404, 409, 422, 503). I also started
  the real server against the training store: all nine routes, `/docs`, and a 402 on an unconfirmed
  triage.
- **Docker wasn't available on my machine**, so a `docker` workflow builds the image on GitHub. It
  starts the container and checks the free endpoints, the 402, and that Project 1's index loads and
  answers a search. It runs when the Dockerfile, dependencies, source or prompts change.
- **CI** now installs the `api` extra too, so the API tests run there.

## 2026-12-13: model comparison: Opus 5.5, Sonnet 5.5 and Haiku 5.5 on the same three held-out sets

- **Setup:** prompt triage-v2 on heldout2, heldout3 and heldout4, 90 claims in all. Every model ran
  at effort medium, with the same limits and tools, scored on the reviewed labels (corrected labels
  included). Each model ran once per set: the held-out guard now counts runs per prompt *and* model.
  Opus 5.5's numbers are its earlier v2 runs.

  | model | heldout2 | heldout3 | heldout4 | total | wrong pays | wrong denies | cost (agent + lookups) | p50 latency |
  |---|---|---|---|---|---|---|---|---|
  | Opus 5.5 | 29/30 | 29/30 | 30/30 | **88/90 (98%)** | 0 | 0 | $5.91 ($5.86 + $0.05) | 11.4 s |
  | Sonnet 5.5 | 30/30 | 27/30 | 29/30 | **86/90 (96%)** | 1 | 2 | $2.74 ($2.46 + $0.28) | 6.3 s |
  | Haiku 5.5 | 29/30 | 27/30 | 29/30 | **85/90 (94%)** | 0 | 0 | $1.61 ($0.21 + $1.40) | 11.7 s |

- **How they miss differs more than how often:**
  - **Sonnet 5.5** is the only one with costly errors.
    - Wrong denies: both heldout3 mid-tier short-recording CPAP claims (gold records).
    - Wrong pay: the heldout4 mask with no device on file, the case Opus also paid before I settled the label.
    - Its third miss asked for records on a chiropractor's acupuncture claim that should be denied.
  - **Haiku 5.5** missed by being cautious: request records or a routing in place of pay or deny. That covers both Group II oxygen claims, the oxygen test on a prior claim, a bathtub seat it routed to clinical review, and an LADR claim it asked records for. An examiner would catch these. None of them pays or denies wrongly.
- **Cost surprise:** the six runs cost **$4.35**, against my $2.88 estimate. Haiku's own tokens cost
  $0.21. But it called the paid coverage lookup 0.2-0.6 times per claim, against Opus's 0.01. That
  lookup runs on Project 1's model, Opus, so lookups were $1.40 of Haiku's $1.61. The estimate priced
  Opus's tokens, which had almost no lookups. Both runs stayed under their budgets.
- **Grounding:**
  - Unnecessary calls: none for Sonnet. Haiku made one, an evidence ref naming no NCD, which `propose_action` refused and Haiku fixed.
  - Mismatches: the checker flagged 1 Sonnet fact and 7 Haiku facts. I read Haiku's: the prior-authorization IDs it cited exist with the right members and statuses. The others are a computed look-back date and "no such diagnosis" statements. They are checker limits (prior-auth IDs aren't in its index), not wrong facts.
  - Sonnet's flagged fact is "excluded" said of an NPI that isn't. I haven't checked it by hand.
- **What I take from it:** Opus 5.5 stays the default. It's the only model with no wrong pays or
  denies and the best accuracy, at about $0.066 a claim. Haiku is the cheapest safe option if its
  caution is acceptable. Its errors are extra records requests, not wrong decisions. Pointing its
  coverage lookups at a cheaper model would cut its cost by most of the remaining $1.40. Sonnet is the
  fastest, but its wrong denies matter more here than its speed. The comparison is 90 claims, one run
  each, so one or two claims are within noise.
