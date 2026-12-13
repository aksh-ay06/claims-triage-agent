"""The triage agent: the SDK's Tool Runner over the five read tools and propose_action.

One run triages one pended claim and ends in exactly one queued proposal:
- the agent's own, when it calls propose_action (the normal end);
- a need_more_info proposal filed by this code, when the run hits its step or cost limit, the model
  refuses, or it stops twice without proposing. Never a silent stop.
A run that fails for a reason the model can't fix (no credentials, Project 1 missing) files nothing
and raises after logging.

The loop runs each turn's tool calls itself (generate_tool_call_response, which the runner caches),
so it can stop on a fatal tool error before the model sees it, stop as soon as a proposal is queued,
and enforce the cost limit including the policy tool's own Claude calls. It keeps its own copy of
the conversation so that one nudge ("call propose_action") can continue a run whose model stopped
without proposing: the runner itself always ends on end_turn.

Unopened-records check (added 2026-12-13, after heldout3 CLM-000212): the first time the agent proposes
request_records or need_more_info while claims listed in the history it fetched carry attachments it
never opened, propose_action refuses once and names them. The agent can open them or propose again.
Nothing is queued by the refused call.
"""

from __future__ import annotations

import inspect
import json
import os
import sqlite3
import time
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .approvals import ProposalQueue
from .schemas import Action, Evidence, Proposal
from .tools import base, claims, policy, provider
from .tools.propose import check_proposal

ROOT = Path(__file__).resolve().parents[2]
PROMPT_VERSION = "triage-v2"  # the default since 2026-12-13 (heldout2: v2 97%, v1 67%); v1 via --prompt
PROMPT_VERSIONS = ("triage-v1", "triage-v2")


def load_prompt(version: str) -> str:
    if version not in PROMPT_VERSIONS:
        raise ValueError(f"unknown prompt version {version!r}; one of {PROMPT_VERSIONS}")
    return (ROOT / "prompts" / f"{version.replace('-', '_')}.md").read_text(encoding="utf-8")


SYSTEM_PROMPT = load_prompt(PROMPT_VERSION)
DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
MAX_STEPS = 12  # model replies per run
MAX_COST_USD = 0.60  # agent tokens plus lookup_coverage's own calls
MAX_LOOKUPS = 3
RUN_LOG = Path("logs/runs.jsonl")

# USD per 1M tokens: input, output, cache read. Cache writes bill at 1.25x input (5-minute TTL).
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}
MODELS = tuple(PRICES)
# Claude Haiku 5.5 has no server-side refusal fallback: the parameter is sent only to models that take it.
SERVER_FALLBACK = {"claude-opus-5-5", "claude-sonnet-5-5"}

# Proposals that say "the records don't settle it": checked once against attachments left unopened.
ASKS_FOR_MORE = frozenset({Action.REQUEST_RECORDS, Action.NEED_MORE_INFO})

NUDGE = ("You haven't called propose_action. Decide on one action for this claim from what you have "
         "found and call propose_action now; use need_more_info if you can't decide.")


class FatalToolError(RuntimeError):
    """A tool failed in a way the model can't fix; the run stops."""


@dataclass
class ToolCall:
    name: str
    input: dict
    is_error: bool
    result_chars: int
    error: str | None = None


@dataclass
class RunResult:
    run_id: str
    claim_id: str
    outcome: str  # proposed | limit_steps | limit_cost | no_proposal | refused | error
    proposal: dict | None
    queued: dict | None
    steps: int
    tool_calls: list[ToolCall] = field(default_factory=list)
    model: str = DEFAULT_MODEL
    served_by: str | None = None
    effort: str = DEFAULT_EFFORT
    prompt_version: str = PROMPT_VERSION
    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    agent_cost_usd: float = 0.0
    policy_cost_usd: float = 0.0
    latency_ms: int = 0
    error: str | None = None
    unopened_check: list[str] | None = None  # claims named when the unopened-records check fired

    @property
    def cost_usd(self) -> float:
        return round(self.agent_cost_usd + self.policy_cost_usd, 6)


def message_cost(model: str, usage) -> float:
    p_in, p_out, p_read = PRICES.get(model, PRICES[DEFAULT_MODEL])
    read = getattr(usage, "cache_read_input_tokens", 0) or 0
    write = getattr(usage, "cache_creation_input_tokens", 0) or 0
    return (usage.input_tokens * p_in + write * p_in * 1.25 + read * p_read + usage.output_tokens * p_out) / 1e6


class TriageRun:
    def __init__(self, claim_id: str, *, conn: sqlite3.Connection, policy_client: policy.PolicyClient,
                 queue: ProposalQueue, client=None, model: str | None = None, effort: str | None = None,
                 max_steps: int = MAX_STEPS, max_cost_usd: float = MAX_COST_USD, log_path: Path | None = RUN_LOG,
                 rejected: dict | None = None, prompt_version: str | None = None):
        """rejected: a proposal a reviewer rejected for this claim (its action and the reviewer's note);
        the rerun starts from that feedback."""
        self.claim_id = claim_id
        self.rejected = rejected
        self.conn = conn
        self.policy = policy_client
        self.queue = queue
        self.client = client
        self.model = model or os.environ.get("TRIAGE_MODEL") or DEFAULT_MODEL
        self.effort = effort or os.environ.get("TRIAGE_EFFORT") or DEFAULT_EFFORT
        self.prompt_version = prompt_version or os.environ.get("TRIAGE_PROMPT") or PROMPT_VERSION
        self.system_prompt = load_prompt(self.prompt_version)
        self.max_steps = max_steps
        self.max_cost_usd = max_cost_usd
        self.log_path = log_path
        self.run_id = "R-" + uuid.uuid4().hex[:10]
        self.retrieved_ncds: set[str] = set()
        self.lookups = 0
        self.history_attachments: dict[str, list[str]] = {}  # claim -> attachment kinds, from history calls
        self.opened: set[str] = {claim_id}
        self.proposal: Proposal | None = None
        self.queued: dict | None = None
        self.fatal: Exception | None = None
        self.result = RunResult(self.run_id, claim_id, "error", None, None, 0, model=self.model, effort=self.effort,
                                prompt_version=self.prompt_version)

    # ------------------------------------------------------------ tools

    def _call(self, name: str, args: dict, fn) -> str:
        from anthropic.lib.tools import ToolError as SDKToolError

        try:
            out = json.dumps(fn())
        except base.ToolError as e:
            self.result.tool_calls.append(ToolCall(name, args, True, 0, str(e)))
            raise SDKToolError(str(e)) from e
        except Exception as e:  # not the model's to fix: stop the run before it sees this
            self.fatal = e
            self.result.tool_calls.append(ToolCall(name, args, True, 0, f"{type(e).__name__}: {e}"))
            raise SDKToolError("internal error; this run is stopping") from e
        self.result.tool_calls.append(ToolCall(name, args, False, len(out)))
        return out

    def tools(self) -> list:
        from anthropic import beta_tool

        run = self

        def get_claim(claim_id: str) -> str:
            def go():
                out = claims.get_claim(run.conn, claim_id)
                run.opened.add(out["claim_id"])
                return out
            return run._call("get_claim", {"claim_id": claim_id}, go)

        def get_claim_history(member_id: str, service_code: str | None = None, since: str | None = None,
                              until: str | None = None) -> str:
            args = {"member_id": member_id, "service_code": service_code, "since": since, "until": until}

            def go():
                out = claims.get_claim_history(run.conn, **args)
                for ln in out["lines"]:
                    if ln["claim_attachments"]:
                        run.history_attachments[ln["claim_id"]] = ln["claim_attachments"]
                return out
            return run._call("get_claim_history", args, go)

        def get_provider(npi: str, member_id: str | None = None) -> str:
            args = {"npi": npi, "member_id": member_id}
            return run._call("get_provider", args, lambda: provider.get_provider(run.conn, **args))

        def search_policy(query: str, k: int = 5) -> str:
            def go():
                out = policy.search_policy(run.policy, query, k)
                run.retrieved_ncds.update(r["ncd_id"] for r in out["results"])
                return out
            return run._call("search_policy", {"query": query, "k": k}, go)

        def lookup_coverage(question: str) -> str:
            def go():
                if run.lookups >= MAX_LOOKUPS:
                    raise base.ToolError(f"lookup_coverage limit reached ({MAX_LOOKUPS} per claim); "
                                         "use search_policy or decide with what you have")
                run.lookups += 1
                out = policy.lookup_coverage(run.policy, question)
                run.result.policy_cost_usd += out.get("cost", {}).get("cost_usd", 0.0)
                run.retrieved_ncds.update(c["ncd_id"] for c in out.get("citations", []) if c.get("ncd_id"))
                return out
            return run._call("lookup_coverage", {"question": question}, go)

        def propose_action(claim_id: str, action: Action, rationale: str, evidence: list[Evidence],
                           confidence: float) -> str:
            def go():
                if run.proposal is not None:
                    raise base.ToolError("you already proposed an action for this claim")
                p = check_proposal(run.claim_id, claim_id, action, rationale, evidence, confidence,
                                   run.retrieved_ncds)
                unopened = run.unopened_attachments()
                if p.action in ASKS_FOR_MORE and unopened and run.result.unopened_check is None:
                    run.result.unopened_check = sorted(unopened)
                    listed = "; ".join(f"{c} ({', '.join(k)})" for c, k in sorted(unopened.items()))
                    raise base.ToolError(
                        f"Not queued yet. Before you propose {p.action.value}: the member's history lists "
                        f"claims with attachments you haven't opened: {listed}. Open the ones that could bear "
                        "on the deciding criterion with get_claim, then propose again. If none do, propose the "
                        "same action again; this check runs once.")
                run.queued = run.queue.add(p, run.run_id)
                run.proposal = p
                return {**run.queued, "message": "Proposal queued. Your work on this claim is done."}
            args = {"claim_id": claim_id, "action": getattr(action, "value", action), "confidence": confidence}
            return run._call("propose_action", args, go)

        propose_action.__doc__ = inspect.cleandoc("""Queue your one proposed next step for the claim. This ends your work on the claim.
        Pay, deny, records requests and SIU referrals wait for a person's approval; nothing is executed here.

        Args:
            claim_id: The claim you are triaging.
            action: One action from the list in your instructions.
            rationale: Why this action fits, in a few sentences, naming the deciding facts.
            evidence: The facts behind the decision, each with its source and a reference.
            confidence: How sure you are, from 0 to 1.
        """)
        docs = {
            get_claim: claims.get_claim, get_claim_history: claims.get_claim_history,
            get_provider: provider.get_provider, search_policy: policy.search_policy,
            lookup_coverage: policy.lookup_coverage,
        }
        for wrapper, original in docs.items():
            wrapper.__doc__ = original.__doc__
        return [beta_tool(f) for f in (get_claim, get_claim_history, get_provider, search_policy,
                                       lookup_coverage, propose_action)]

    def unopened_attachments(self) -> dict[str, list[str]]:
        return {c: k for c, k in self.history_attachments.items() if c not in self.opened}

    # ------------------------------------------------------------ loop

    def _account(self, message) -> None:
        u = message.usage
        r = self.result
        r.input_tokens += u.input_tokens
        r.output_tokens += u.output_tokens
        r.cache_read_tokens += getattr(u, "cache_read_input_tokens", 0) or 0
        r.cache_write_tokens += getattr(u, "cache_creation_input_tokens", 0) or 0
        r.served_by = getattr(message, "model", None) or r.served_by
        r.agent_cost_usd += message_cost(r.served_by or self.model, u)

    def run(self) -> RunResult:
        t0 = time.perf_counter()
        try:
            self._loop()
        except Exception as e:  # API errors (auth, rate limit after retries): log, then re-raise
            self.result.outcome, self.result.error = "error", f"{type(e).__name__}: {e}"
            self._finish(t0)
            raise
        if self.fatal is not None:
            self.result.outcome, self.result.error = "error", f"{type(self.fatal).__name__}: {self.fatal}"
            self._finish(t0)
            raise FatalToolError(self.result.error) from self.fatal
        if self.proposal is None:
            self._file_system_proposal()
        self._finish(t0)
        return self.result

    def _loop(self) -> None:
        import anthropic

        client = self.client or anthropic.Anthropic()
        tools = self.tools()
        as_of = self.conn.execute("SELECT value FROM meta WHERE key = 'as_of'").fetchone()[0]
        # Our own copy of the conversation: each reply and its tool results. The runner stops on end_turn
        # whatever the caller appends, so a nudge has to start a second runner from this history.
        history: list = [{"role": "user", "content": self.first_message(as_of)}]
        nudged = False
        self.result.outcome = "limit_steps"  # unless something below ends the run first
        while self.result.steps < self.max_steps:
            fallback = ({"betas": ["server-side-fallback-2026-07-01"], "fallbacks": "default"}
                        if self.model in SERVER_FALLBACK else {})
            runner = client.beta.messages.tool_runner(
                model=self.model,
                max_tokens=16000,
                system=self.system_prompt,
                tools=tools,
                messages=list(history),
                max_iterations=self.max_steps - self.result.steps,
                output_config={"effort": self.effort},
                cache_control={"type": "ephemeral"},
                # Server-side refusal fallback: if the model declines, the API retries on a fallback model.
                **fallback,
            )
            ended_without_tools = False
            for message in runner:
                self.result.steps += 1
                self._account(message)
                history.append(message.to_param())
                if message.stop_reason == "refusal":
                    self.result.outcome = "refused"
                    return
                if any(b.type == "tool_use" for b in message.content):
                    results = runner.generate_tool_call_response()  # runs this turn's tools now (cached)
                    if results is not None:
                        history.append(results)
                    if self.fatal is not None:
                        return
                    if self.proposal is not None:
                        self.result.outcome = "proposed"
                        return
                elif message.stop_reason == "max_tokens":
                    self.result.outcome = "no_proposal"
                    return
                else:
                    ended_without_tools = True
                if self.result.cost_usd >= self.max_cost_usd:
                    self.result.outcome = "limit_cost"
                    return
            if not ended_without_tools:
                return  # the runner used up its iterations: limit_steps
            if nudged:
                self.result.outcome = "no_proposal"
                return
            history.append({"role": "user", "content": NUDGE})
            nudged = True

    def first_message(self, as_of: str) -> str:
        text = f"Triage pended claim {self.claim_id}. Today is {as_of}."
        if self.rejected:
            text += (f"\n\nA claims reviewer rejected an earlier proposal for this claim "
                     f"({self.rejected['action']}) with this note: \"{self.rejected['note']}\"\n"
                     "Take the reviewer's feedback into account. You may reach the same action again only "
                     "if the records and the policy still support it, and then say why in your rationale.")
        return text

    def _file_system_proposal(self) -> None:
        p = Proposal(claim_id=self.claim_id, action=Action.NEED_MORE_INFO, confidence=0.0, evidence=[],
                     rationale=f"The triage agent ended without a proposal ({self.result.outcome}); "
                               "a person needs to triage this claim.")
        self.queued = self.queue.add(p, self.run_id, proposed_by="system")
        self.proposal = p

    def _finish(self, t0: float) -> None:
        r = self.result
        r.latency_ms = int((time.perf_counter() - t0) * 1000)
        r.agent_cost_usd = round(r.agent_cost_usd, 6)
        r.policy_cost_usd = round(r.policy_cost_usd, 6)
        r.proposal = self.proposal.model_dump(mode="json") if self.proposal else None
        r.queued = self.queued
        if self.log_path is not None:
            self.log_path.parent.mkdir(parents=True, exist_ok=True)
            record = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), **asdict(r),
                      "cost_usd": r.cost_usd}
            with self.log_path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record) + "\n")


def describe_tools() -> list[dict]:
    """The tool definitions as the API receives them (no API call). Used by tests and `triage tools`."""
    dummy = TriageRun("CLM-000000", conn=None, policy_client=None, queue=None, log_path=None)  # type: ignore[arg-type]
    return [t.to_dict() for t in dummy.tools()]

