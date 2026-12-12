"""The Claude path: a manual tool loop.

Manual rather than the SDK tool runner because I want to (a) run the guards on
the final answer and send violations back for one repair, (b) bind the
customer id in code, and (c) switch models mid-request if the primary dies.

Model chain: PRIMARY -> FALLBACK -> (caller falls back to rules planner).
"""
from __future__ import annotations

import hashlib
import json
import time

import anthropic
from pydantic import ValidationError

from . import config, guards, tools
from .context import RunContext
from .schema import MODEL_OUTPUT_JSON_SCHEMA, ModelOutput


class ModelsUnavailable(Exception):
    pass


def load_prompt(version: str = config.PROMPT_VERSION) -> tuple[str, str]:
    text = (config.PROMPT_DIR / f"system_{version}.md").read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode()).hexdigest()[:10]


TOOLS = [
    {
        "name": "search_policy",
        "description": "Search the bank's governed policy corpus (hybrid keyword + semantic). Returns policy excerpts with ids "
                       "you must cite. If results don't cover the question, try once more with different wording; "
                       "if still nothing, the corpus doesn't cover it.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {"query": {"type": "string"}},
                         "required": ["query"], "additionalProperties": False},
    },
    {
        "name": "get_account_state",
        "description": "Fetch the signed-in customer's card account. Takes no arguments; the customer is fixed by the session. "
                       "Can fail with an upstream timeout.",
        "strict": True,
        "input_schema": {"type": "object", "properties": {}, "required": [], "additionalProperties": False},
    },
    {
        "name": "check_limit_increase",
        "description": "Run the bank's credit limit increase rules for this customer. Outcome is final: decline, not_eligible "
                       "or refer. Use for any limit increase question.",
        "strict": True,
        "input_schema": {"type": "object",
                         "properties": {"requested_limit": {"type": "integer", "description": "New limit asked for in rupees, 0 if not stated"}},
                         "required": ["requested_limit"], "additionalProperties": False},
    },
    {
        "name": "raise_service_request",
        "description": "Create a service request in one of the POL-SVC-006 queues. Use GENERAL when unsure.",
        "strict": True,
        "input_schema": {"type": "object",
                         "properties": {"category": {"type": "string", "enum": sorted(tools.QUEUES)},
                                        "summary": {"type": "string"}},
                         "required": ["category", "summary"], "additionalProperties": False},
    },
]

# Fields the model has no reason to see. Data it never gets is data it can't leak.
_HIDE_FROM_MODEL = {"behavioural_score"}


def _run_tool(ctx: RunContext, name: str, args: dict) -> tuple[str, bool]:
    """Returns (content, is_error)."""
    if name == "search_policy":
        res = ctx.search(args["query"])
        body = "\n\n".join(h.chunk.as_prompt_block() for h in res.hits) or "(no excerpts matched)"
        if not res.confident:
            body = "[retrieval confidence LOW: the corpus probably does not cover this]\n" + body
        return body, False
    if name == "get_account_state":
        acct = ctx.account()
        if acct is None:
            if ctx.account_error == "not_found":
                return json.dumps({"error": "CustomerNotFound", "note": "No account for this session. Do not guess."}), True
            return json.dumps({"error": "UpstreamTimeout", "note": "Account service unavailable after retry. You know nothing "
                                                                  "about this account; do not guess. Use behaviour 'defer'."}), True
        return json.dumps({k: v for k, v in acct.items() if k not in _HIDE_FROM_MODEL}), False
    if name == "check_limit_increase":
        lc = ctx.limit_check(args.get("requested_limit") or None)
        if lc is None:
            return json.dumps({"error": "account unavailable, limit rules could not run. Do not decide anything."}), True
        return json.dumps(lc.to_tool_result(), default=str), False
    if name == "raise_service_request":
        sr = ctx.raise_request(args["category"], args["summary"])
        return json.dumps(sr), False
    return json.dumps({"error": f"unknown tool {name}"}), True


class ClaudeAgent:
    def __init__(self, client: anthropic.Anthropic | None = None):
        self.client = client or anthropic.Anthropic(max_retries=1, timeout=60.0)
        self.system, self.prompt_hash = load_prompt()

    def _call(self, ctx: RunContext, models: list[str], messages: list) -> tuple[object, str]:
        """Try models in order. Returns (response, model_used). Sticky: once the
        primary fails, `models` is trimmed so the rest of the request stays on the fallback."""
        last_err = None
        while models:
            model = models[0]
            t0 = time.perf_counter()
            try:
                resp = self.client.beta.messages.create(
                    model=model,
                    max_tokens=16000,
                    system=self.system,
                    tools=TOOLS,
                    messages=messages,
                    output_config={"effort": config.EFFORT,
                                   "format": {"type": "json_schema", "schema": MODEL_OUTPUT_JSON_SCHEMA}},
                    cache_control={"type": "ephemeral"},
                    # server-side refusal fallback: if a safety classifier declines, the API reruns on a fallback model
                    betas=["server-side-fallback-2026-07-01"],
                    fallbacks="default",
                )
                ctx.trace.llm_usage(model, resp.usage, (time.perf_counter() - t0) * 1000, resp.stop_reason)
                return resp, model
            except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
                # same credentials for every model, no point trying the next one
                ctx.trace.error(f"llm.{model}", f"{type(e).__name__}: {e}")
                raise ModelsUnavailable(f"auth: {e}") from e
            except anthropic.APIError as e:
                # overloaded, 5xx, timeouts, connection, rate limit after SDK retries, bad model id...
                ctx.trace.llm_usage(model, None, (time.perf_counter() - t0) * 1000, "error")
                ctx.trace.error(f"llm.{model}", f"{type(e).__name__}: {e}")
                last_err = e
                models.pop(0)
        raise ModelsUnavailable(str(last_err))

    def run(self, ctx: RunContext) -> tuple[ModelOutput, str]:
        ctx.trace.record["prompt_hash"] = self.prompt_hash
        models = [config.PRIMARY_MODEL, config.FALLBACK_MODEL]
        messages = [{"role": "user", "content":
                     f"<customer_question>\n{ctx.question}\n</customer_question>\n"
                     f"(Customer is signed in. Today's date: {ctx.as_of.isoformat()}.)"}]
        repaired = False
        model_used = models[0]

        for turn in range(config.MAX_AGENT_TURNS):
            with ctx.trace.span("llm.turn", turn=turn):
                resp, model_used = self._call(ctx, models, messages)
            messages.append({"role": "assistant", "content": resp.content})

            if resp.stop_reason == "tool_use":
                results = []
                for block in resp.content:
                    if block.type != "tool_use":
                        continue
                    content, is_err = _run_tool(ctx, block.name, dict(block.input))
                    results.append({"type": "tool_result", "tool_use_id": block.id, "content": content, "is_error": is_err})
                messages.append({"role": "user", "content": results})
                continue

            if resp.stop_reason == "refusal":
                raise ModelsUnavailable("model refused (after server-side fallback)")
            if resp.stop_reason == "max_tokens":
                raise ModelsUnavailable("hit max_tokens before finishing")

            text = next((b.text for b in resp.content if b.type == "text"), "")
            try:
                out = ModelOutput.model_validate_json(text)
                problems = guards.check(out, ctx.guard)
            except ValidationError as e:
                out, problems = None, [f"schema: {e.errors()[:3]}"]

            if not problems:
                return out, model_used
            ctx.trace.error("guards", "; ".join(problems))
            if repaired:
                raise GuardFailure(problems)
            repaired = True
            messages.append({"role": "user", "content":
                             "Your reply failed these checks and was not shown to the customer:\n- " + "\n- ".join(problems)
                             + "\nFix them. Cite only ids you received from tools in this conversation; every number in a claim "
                               "must appear in a source it cites. Return the corrected JSON."})

        raise GuardFailure([f"no final answer after {config.MAX_AGENT_TURNS} turns"])


class GuardFailure(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems
