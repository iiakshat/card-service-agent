"""Entry point: handle(customer_id, question) -> AgentResponse.

Order of preference for who writes the answer:
    1. Gemini (primary, then fallback model)       answered_by = model id
    2. rules planner, if models are unavailable    answered_by = "rules-fallback"
    3. safe hand-off to a human                    answered_by = "safe-handoff"

Whoever writes it, the guards check it before it's returned. A guard failure is
never shown to the customer; they get the hand-off instead.
"""
from __future__ import annotations

import logging
from datetime import date

from . import config, guards, planner
from .context import RunContext
from .corpus import load_corpus
from .retrieval import HybridRetriever
from .schema import AgentResponse, ModelOutput, ServiceRequestRef, render
from .tracing import Trace

log = logging.getLogger(__name__)


def _have_credentials() -> bool:
    return bool(config.GEMINI_API_KEY)


class Agent:
    def __init__(self, mode: str = "auto"):
        """mode: "live" (Gemini, fail loudly if no key), "offline" (rules only), "auto"."""
        self.corpus = load_corpus()
        self.retriever = HybridRetriever(self.corpus)
        self.llm = None
        if mode == "live" or (mode == "auto" and _have_credentials()):
            if not _have_credentials():
                raise SystemExit("live mode needs GEMINI_API_KEY (environment or .env)")
            from .llm import GeminiAgent
            self.llm = GeminiAgent()
        self.mode = mode

    def handle(self, customer_id: str, question: str, as_of: date | None = None) -> AgentResponse:
        trace = Trace(customer_id, question)
        ctx = RunContext(customer_id, question, self.corpus, self.retriever, trace, as_of)
        degraded_reason = None
        out: ModelOutput | None = None
        answered_by = "rules-fallback"

        if self.llm is not None:
            from .llm import GuardFailure, ModelsUnavailable
            try:
                out, answered_by = self.llm.run(ctx)
            except ModelsUnavailable as e:
                degraded_reason = f"model unavailable: {e}"
                log.warning("falling back to rules planner: %s", e)
            except GuardFailure as e:
                degraded_reason = f"model answer failed checks twice: {e}"
                out, answered_by = self._handoff(ctx, e.problems), "safe-handoff"

        if out is None:
            with trace.span("planner"):
                try:
                    out = planner.plan(ctx)
                except LookupError as e:
                    # a policy doc changed shape under us; don't improvise
                    trace.error("planner", str(e))
                    out, answered_by = self._handoff(ctx, [str(e)]), "safe-handoff"
            if answered_by != "safe-handoff":
                problems = guards.check(out, ctx.guard)
                if problems:
                    trace.error("guards", "; ".join(problems))
                    degraded_reason = f"rules answer failed checks: {problems}"
                    out, answered_by = self._handoff(ctx, problems), "safe-handoff"

        if ctx.account_error == "timeout":
            degraded_reason = (degraded_reason + "; " if degraded_reason else "") + "account service timed out"

        sr = ServiceRequestRef(**ctx.guard.service_request) if ctx.guard.service_request else None
        # reason codes come from the rules engine when it ran, not from the model
        codes = ctx.limit_result.reason_codes if ctx.limit_result and out.behaviour == "decline_with_reason" else out.reason_codes
        resp = AgentResponse(
            behaviour=out.behaviour,
            message=render(out, sr),
            claims=out.claims,
            reason_codes=codes,
            service_request=sr,
            degraded=degraded_reason is not None,
            degraded_reason=degraded_reason,
            answered_by=answered_by,
            prompt_version=config.PROMPT_VERSION,
            trace_id=trace.trace_id,
        )
        trace.finish(behaviour=resp.behaviour, answered_by=answered_by, degraded=resp.degraded,
                     degraded_reason=degraded_reason, service_request=sr.model_dump() if sr else None,
                     cited=sorted({s for c in out.claims for s in c.sources}))
        return resp

    @staticmethod
    def _handoff(ctx: RunContext, problems: list[str]) -> ModelOutput:
        if not ctx.guard.service_request:
            ctx.raise_request("GENERAL", f"Automated answer withheld after failing checks. Question: {ctx.question[:200]}")
        return ModelOutput(
            behaviour="defer",
            opening="I want to be sure I give you the right answer, so I've passed your question to a colleague rather than guess.",
            claims=[], next_step="", reason_codes=[])
