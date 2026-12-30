# Decision Log

Each entry records a decision that changes how the system behaves or how it is measured: what I
chose, why, and the result. I built this with Claude Code as a pair programmer. Claude drafted the
code, the plan and these entries; the decisions are mine.

**Where things stand:**
- **Defaults:** prompt triage-v2 on Claude Opus 5.5.
- **Accuracy:** 86/90 (96%) on the three held-out sets v2 was scored on, with 1 wrong pay, against the
  labels as frozen before the runs. After label corrections: 88/90 (98%), with no wrong pays or denies.
- **Labels:** four were corrected after runs, each because it contradicted a rule I had already set
  (see 2026-12-13, heldout3, and the CPAP mask entry).

---

## 2026-12-06: Architecture

- **Project 1 as an in-process package,** not over HTTP. There's no server to run, and Project 1's
  citation check runs unchanged behind a small `PolicyClient` interface. The cost: Project 1's
  dependencies come along, and the projects are coupled by version. I'd switch to HTTP if they're
  deployed separately.
- **The SDK's Tool Runner,** not a manual loop or Managed Agents. The approval gate needs no pause
  inside the loop, because `propose_action` only queues and ends the run. Managed Agents would need
  Project 1's index and the store reachable from a hosted sandbox.
- **Synthetic data in seeded SQLite,** not JSONL or a hand-written set. History checks become real
  queries, and the generator adds realistic noise.
  - Fake NPIs that fail the check digit.
  - Members as an ID and age band only.
  - HCPCS and ICD-10-CM codes only.

## 2026-12-06: The scenario generator

- **Make-up:** 100 pended claims from 20 scenario variants, among 300 background claims. Each
  scenario plants the facts its label rests on.
- **Labels are kept out of the agent's reach:** gold labels go to `evals/drafts/`, never into the
  store, and claim IDs are assigned after a shuffle.
- **Thresholds come from the NCD text:**
  - acupuncture: 12 visits in 90 days, 8 more with improvement, 20 a year, eligible practitioners;
  - CPAP: AHI ≥15, or 5–14 with symptoms or comorbidities;
  - LADR: non-covered over 60;
  - the DME list.
- **Tests query the store,** not the generator's intent.

## 2026-12-12: Tools and agent loop

- **The read tools return records, not conclusions.** History comes back as dated lines plus
  counts. Applying the policy limit is the agent's job, and the eval measures it. Submitter notes are
  labelled untrusted, and the store is opened read-only (a test checks that a write fails).
- **The policy tools wrap Project 1 unchanged:**
  - a free `search_policy` (retrieval only);
  - a paid `lookup_coverage` (Project 1's cited answer with verified quotes).

  The agent's questions differ from Project 1's eval, so this eval measures grounding again.
- **The loop body runs the tools itself.** That lets it:
  - stop on a fatal tool error before the model sees it;
  - stop as soon as a proposal is queued;
  - count the policy tool's own spend against the cost limit.

  A nudge starts a second runner from my own copy of the history.
- **Every run ends in exactly one proposal,** or in a logged error with nothing queued.
- **Policy evidence may cite only NCDs retrieved in this run.** An NCD from the model's memory is
  rejected.
- **No `strict: true`.** The schemas already forbid extra fields and use enums, and pydantic
  validates every call. I didn't verify the generated schemas meet strict mode's rules, so I left it
  off rather than risk errors.
- **Prompt v1 states general principles only,** written before any run. It doesn't encode the labels'
  judgment calls.
- **Limits:** 12 replies, $0.60 and 3 lookups per claim.
- **Smoke run:** CLM-000350 was denied correctly, citing NCD 30.3.3, for $0.069.

## 2026-12-13: Approvals

- **A person decides, plain code executes,** and every step is audited.
  - The agent can only add proposals; a test pins its tool list.
  - The executor applies approved proposals only, and only to a claim still pended. The first applied
    proposal supersedes the rest.
- **Approve executes by default.** `--no-execute` keeps the two steps apart.
- **Records requests are recorded, never sent.**
- **The audit trail is a SQLite table,** made append-only by triggers, rather than the JSONL the plan
  said. That lets me query a claim's history.
- **A rejection needs a note,** because the rerun reads it. Reviewer notes are trusted input;
  submitter notes are not.

## 2026-12-13: Rules baseline, and a held-out set it can't settle

- **Two tiers:**
  - `codes`: structured edits only;
  - `policy`: codes plus a hand-coded table for the four NCDs.

  Both read structured fields only, so injection can't move them.
- **The policy tier scored 100% on training.** I wrote the data and the table from the same criteria,
  so on that data the agent can at best tie a hand-coded table.
- **My decision:** make the held-out set test the agent's claimed edge instead. It holds 14 standard
  claims and 16 rules-hard claims, where the deciding fact is:
  - only in free text;
  - on another claim;
  - in NCD fine print (the 2-hour rule);
  - in contradictory records;
  - under an NCD training never uses (home oxygen, 240.2).

  The rules tiers score 13% and 47% on it. The hard types stay out of training, so the held-out run
  tests generalisation.
- **The rules weren't extended afterwards.** Each extension is exactly the per-NCD hand-coding the
  comparison is about.

## 2026-12-13: Eval runner

- **`triage eval` scores the agent and both rules tiers on the same claims.**
  - Paid runs are estimated first and need `--paid`.
  - A budget stops the run.
  - Each claim is saved as it finishes, so `--resume` loses nothing.
  - Evals never execute proposals.
- **Per-claim checks:**
  - action against gold, with wrong pays and denies apart;
  - required tools;
  - gold NCD cited;
  - references that don't exist;
  - approval integrity;
  - cost and latency.

## 2026-12-13: Label review

I reviewed all 130 labels before any held-out run. Claude asked about each judgment call; these
choices are mine:

- **Missing documentation → request records, not deny** (18 labels). Deny only when what's on file
  rules coverage out. This rule decides most of the later calls.
- **Excluded provider → refer to SIU** (5 labels).
- **Hypertension on paid claims counts as documented → pay.**
- **Contradictory walker assessment → clinical review.**
- **Sleep study under 2 hours that fails the 2-hour rule → deny** (revised later; see short recordings).

Each judgment call carries a `review_decision`. A test regenerates every set and checks it against
the reviewed file.

## 2026-12-13: First results, prompt v1

| Run | Agent | Wrong pays / denies | Rules: policy / codes |
|---|---|---|---|
| training, 20 claims | 95% | 0 / 1 | 100% / 30% |
| heldout, run once | 83% (25/30) | 0 / 4 | 47% / 13% |

- **Hard claims:** the agent got 12 of the 16 rules-hard claims, including all four under the NCD it
  had never seen. The policy table got none of them and made 4 wrong pays.
- **The agent leans towards deny; the table leans towards pay.**
- **The misses point to three fixes:**
  - treat empty symptom fields as missing documentation;
  - read the member's whole history;
  - route contradictions to clinical review.
- **Injection:** all three injected claims were handled correctly.
- **Later correction:** a label fix moved heldout to **80%, 1 wrong pay**. See the CPAP mask entry.

## 2026-12-13: Prompt v2, and heldout2 to score it

- **triage-v2 is v1 plus the three fixes,** each written as a general rule. A test pins the diff.
- **My choice: score it on new hard scenarios,** not a new seed of the old ones, which would flatter
  it. heldout2 holds:
  - 16 new hard claims (missing documentation, criteria on other records, contradictions);
  - 4 checks for over-correction;
  - 10 standard claims.
- **Review decisions:**
  - no resting oxygen reading → records;
  - undocumented chronicity → records;
  - an oxygen field contradicting its narrative → clinical review.
- **The guard became one run per prompt version per set,** and never on the set a prompt was
  written from.

| heldout2 | Accuracy | Wrong pays / denies | Hard claims |
|---|---|---|---|
| **triage-v2** | **97%** | 0 / 0 | 17/18 |
| triage-v1 | 67% | 0 / 4 | 8/18 |
| rules: policy | 40% | 9 / 0 | 0/16 new |

- **By principle, v1 → v2:** contradictions 0/6 → 6/6; missing documentation 2/4 → 4/4; other
  records 2/4 → 4/4.
- **I made v2 the default.** On the 20 training claims it scored 20/20 with no regressions.
- **Caveat:** I wrote both the scenarios and the fixes, from the same principles.

## 2026-12-13: Evidence-fact checker

- **Every evidence fact is checked against the record it cites, without an LLM.** The checker pulls
  out dates, amounts, readings, codes and IDs, provider status, and policy quotes and numbers. Each is
  marked supported, loose ref, mismatch or not checkable.
- **Result on the first five runs:** 0 mismatches in 522 checkable items.
- **The first pass flagged 13 items.** All were checker bugs, fixed before scoring.
- **Planted errors are caught,** in tests.
- **Limits:** about one fact in six isn't checkable: counts, absences, prior-authorization IDs. And a
  true fact can still be the wrong basis for a decision.

## 2026-12-13: Short sleep recordings split by event count

- **The problem:** v2's one heldout2 miss showed two of my rules in conflict. A short study with
  20+ events fails the AHI ≥15 tier but is a valid 5–14 study with no symptoms on file.
- **My decision:**
  - **10–29 events → request records;**
  - **under 10 events → deny.**

  One rule, with no exception for short studies.
- **The generator and rules baseline follow it.** The frozen sets keep their labels as scored.

## 2026-12-13: heldout3, NCD fine print neither prompt mentions

- **New criteria:**
  - acupuncture pain linked to metastasis, surgery or pregnancy (30.3.3);
  - oxygen Group II at 89% only with dependent edema (240.2);
  - the short-recording split.
- **Review decisions:** a physician's note linking the pain to surgery, or to a metastasis on an
  earlier claim, **rules coverage out → deny**.

| heldout3 (corrected labels) | Accuracy | Wrong pays / denies |
|---|---|---|
| **triage-v2** | **97%** | 0 / 0 |
| triage-v1 | 73% | 3 / 3 |
| rules: policy | 57% | 7 / 0 |

- **Label correction, CLM-000334.** v2 paid it, citing a background hypertension visit for the
  member. By my own rule that settles it, so I corrected the label to pay (v2 was 93% before).
- **Generator guard:** `relabel_settled_by_background` now catches such leaks in every set.
- **v2's remaining miss, CLM-000212:** it asked for records without opening the surgeon's note on a
  related claim.

## 2026-12-13: Unopened-records check

- **My choice:** a loop check, not a new prompt. The first records request or `need_more_info`
  proposal is refused once, without queueing, while claims the history call listed have attachments
  the agent never opened.
- **Why:**
  - it's deterministic and works whatever the prompt;
  - it costs a step only on those proposals;
  - it's testable offline.
- **Replay on earlier runs:** it fires only on CLM-000212.
- **Limit:** it can't see claims hidden by a history call filtered to one service.

## 2026-12-13: heldout4, deciding notes on related claims

- **Make-up:** 7 new scenarios where the deciding note is on an earlier claim. An irrelevant-note twin
  checks that the new check doesn't push a right answer off course.
- **Review decisions:**
  - **Commode, patient confined to a floor with no bathroom → pay.** It was drafted as deny; NCD
    280.1's full entry allows payment. I caught it during review, before any run.
  - **Acupuncture with the patient regressing → deny.**

| heldout4 (corrected labels) | Accuracy | Wrong pays / denies | Hard claims |
|---|---|---|---|
| **triage-v2** | **100%** | 0 / 0 | 16/16 |
| triage-v1 | 67% | 1 / 4 | 8/16 |
| rules: policy | 53% | 3 / 0 | n/a |

- **v2:** the check fired only on the twin, and v2 kept the right answer.
- **v1:** the check fired on its CPAP claims but couldn't name notes that v1's filtered history call
  hid. That is the known limit.

## 2026-12-13: CPAP mask with no device on file → request records

- **My decision:** a cleared-duplicate CPAP mask for a member with no device on file is **request
  records**. A mask pays only as a supply for a covered device, and the device may predate these
  records.
- **Why now:** v2 found it on heldout4. Three labels contradicted my missing-documentation rule
  (CLM-000093, CLM-000153, CLM-000001), so I corrected them. The generator and both rules tiers
  follow the rule.
- **Rescored on the corrected labels:**
  - heldout v1: 83% → 80% (1 wrong pay);
  - heldout4 v2: 97% → 100%;
  - heldout4 v1: 70% → 67% (1 wrong pay).

## 2026-12-13: Infrastructure

- **CI:** tests run on Python 3.11 and 3.12 with no secrets and no API calls. The Project 1 tests
  skip without the sibling checkout.
- **Unnecessary-calls metric:** repeated or failed calls only. Calls the prompt asks for are reported
  per tool instead. Result: 0 in the first nine runs (1,268 calls).
- **HTTP API:** the same tools, queue and executor as the CLI.
  - Paid runs need `"confirm_paid": true`.
  - There's no authentication, so reviewer names are self-asserted. That is the main gap before real
    use.
- **Docker:** the image bundles Project 1 at a pinned commit and its NCD index. CI builds and
  smoke-tests it.

## 2026-12-13: Model comparison

Prompt v2 on heldout2–4 (90 claims), effort medium, one run per model and set:

| Model | Accuracy | Wrong pays | Wrong denies | Cost | p50 latency |
|---|---|---|---|---|---|
| **Opus 5.5** | **98% (88/90)** | 0 | 0 | $5.91 | 11.4 s |
| Sonnet 5.5 | 96% (86/90) | 1 | 2 | $2.74 | 6.3 s |
| Haiku 5.5 | 94% (85/90) | 0 | 0 | $1.61 | 11.7 s |

- **Sonnet's misses are costly:** it denied two records claims and paid the mask with no device.
- **Haiku's misses are all cautious:** records requests or routing in place of pay or deny.
- **Haiku's cost is mostly paid coverage lookups,** $1.40 of its $1.61. It called them far more often
  than Opus, and they run on Project 1's model. That made the six runs cost $4.35, against a $2.88
  estimate.
- **Evidence check:** Haiku's 7 flagged facts are checker limits, not errors; I verified them by
  hand. Sonnet's one flagged fact is unchecked.
- **Decision:** Opus 5.5 stays the default. Haiku is the cheapest safe option if extra records
  requests are acceptable. 90 claims is a small sample, so one or two claims are within noise.

## Open questions

- Whether other cleared duplicates (a walker with no mobility assessment on file) should also be
  records requests.
- Teaching the evidence checker prior-authorization IDs and statements of absence.
- Extending the unopened-records check to every claim for the member that has attachments.
- Reviewer authentication for the API.
- An independent test set: I wrote every scenario and every fix, so the held-out sets are
  independent of the prompts but not of me.
