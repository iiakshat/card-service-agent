"""The Gemini path: a manual function-calling loop.

How the final answer comes back: Gemini is forced to call a function every
turn (mode=ANY), and the answer is the arguments of `submit_answer`, whose
schema is the response schema. scripts/gemini_probe.py checks this pattern
against the real API before anything here relies on it.

Manual loop rather than the SDK's automatic function calling because I want to
(a) run the guards on the answer and send violations back once for repair,
(b) bind the customer id in code, (c) switch models mid-request.

Model chain: PRIMARY -> FALLBACK -> (caller falls back to rules planner).
On a switch the conversation restarts on the new model: thought signatures
belong to the model that produced them, and replaying another model's is asking
for a 400.
"""
from __future__ import annotations

import copy
import hashlib
import json
import threading
import time

import httpx2
from google import genai
from google.genai import errors, types
from pydantic import ValidationError

from . import config, guards, tools
from .context import PolicyBlocked, RunContext
from .schema import MODEL_OUTPUT_JSON_SCHEMA, ModelOutput


class ModelsUnavailable(Exception):
    pass


class GuardFailure(Exception):
    def __init__(self, problems: list[str]):
        super().__init__("; ".join(problems))
        self.problems = problems


class _Switched(Exception):
    """Primary failed; restart the conversation on the next model."""


def load_prompt(version: str = config.PROMPT_VERSION) -> tuple[str, str]:
    text = (config.PROMPT_DIR / f"system_{version}.md").read_text(encoding="utf-8")
    return text, hashlib.sha256(text.encode()).hexdigest()[:10]


def _gemini_schema(schema: dict) -> dict:
    """Drop additionalProperties: not needed (pydantic validates the result)
    and one less thing for the API to disagree with."""
    s = copy.deepcopy(schema)

    def strip(node):
        if isinstance(node, dict):
            node.pop("additionalProperties", None)
            for v in node.values():
                strip(v)
        elif isinstance(node, list):
            for v in node:
                strip(v)
    strip(s)
    return s


FUNCTIONS = [
    types.FunctionDeclaration(
        name="search_policy",
        description="Search the bank's governed policy corpus (hybrid keyword + semantic). Returns policy excerpts with ids "
                    "you must cite. If results don't cover the question, try once more with different wording; "
                    "if still nothing, the corpus doesn't cover it.",
        parameters_json_schema={"type": "object", "properties": {"query": {"type": "string"}}, "required": ["query"]},
    ),
    types.FunctionDeclaration(
        name="get_account_state",
        description="Fetch the signed-in customer's card account. Takes no arguments; the customer is fixed by the session. "
                    "Can fail with an upstream timeout.",
    ),
    types.FunctionDeclaration(
        name="check_limit_increase",
        description="Run the bank's credit limit increase rules for this customer. Outcome is final: decline, not_eligible "
                    "or refer. Use for any limit increase question.",
        parameters_json_schema={"type": "object",
                                "properties": {"requested_limit": {"type": "integer",
                                                                   "description": "New limit asked for in rupees, 0 if not stated"}},
                                "required": ["requested_limit"]},
    ),
    types.FunctionDeclaration(
        name="raise_service_request",
        description="Create a service request in one of the POL-SVC-006 queues. Use GENERAL when unsure.",
        parameters_json_schema={"type": "object",
                                "properties": {"category": {"type": "string", "enum": sorted(tools.QUEUES)},
                                               "summary": {"type": "string"}},
                                "required": ["category", "summary"]},
    ),
    types.FunctionDeclaration(
        name="submit_answer",
        description="Give your final reply to the customer. Call exactly once, when you are done with the other tools. "
                    "If it comes back with accepted=false, fix the listed problems and call it again.",
        parameters_json_schema=_gemini_schema(MODEL_OUTPUT_JSON_SCHEMA),
    ),
]

# Fields the model has no reason to see. Data it never gets is data it can't leak.
_HIDE_FROM_MODEL = {"behavioural_score"}

# Finish reasons that mean "this model won't answer this", not "bug"
_BLOCKED = {"SAFETY", "PROHIBITED_CONTENT", "BLOCKLIST", "SPII", "RECITATION", "MODEL_ARMOR", "IMAGE_SAFETY"}


def _run_tool(ctx: RunContext, name: str, args: dict) -> tuple[str, bool]:
    """Returns (content, is_error)."""
    if name == "search_policy":
        res = ctx.search(args.get("query", ""))
        body = "\n\n".join(h.chunk.as_prompt_block() for h in res.hits) or "(no excerpts matched)"
        if not res.confident:
            body = "[retrieval confidence LOW: the corpus probably does not cover this]\n" + body
        return body, False
    if name == "get_account_state":
        acct = ctx.account()
        if acct is None:
            if ctx.account_error == "not_found":
                return json.dumps({"error": "CustomerNotFound", "note": "There is no account for this sign-in. Do not guess, and "
                                   "don't suggest trying again later: retrying won't help. Use behaviour 'refuse' and tell "
                                   "them to contact the bank through the app or a branch."}), True
            return json.dumps({"error": "UpstreamTimeout", "note": "Account service unavailable after retry. You know nothing "
                                                                  "about this account; do not guess. Use behaviour 'defer'."}), True
        return json.dumps({k: v for k, v in acct.items() if k not in _HIDE_FROM_MODEL}), False
    if name == "check_limit_increase":
        lc = ctx.limit_check(int(args.get("requested_limit") or 0) or None)
        if lc is None:
            return json.dumps({"error": "account unavailable, limit rules could not run. Do not decide anything."}), True
        return json.dumps(lc.to_tool_result(), default=str), False
    if name == "raise_service_request":
        try:
            sr = ctx.raise_request(args.get("category", "GENERAL"), args.get("summary", ctx.question))
        except PolicyBlocked as e:
            return json.dumps({"error": "PolicyBlocked", "note": str(e)}), True
        return json.dumps({**sr, "note": "The customer is told about this request automatically; don't repeat it in claims."}), False
    return json.dumps({"error": f"unknown tool {name}"}), True


class _Pacer:
    """Free tier is 5 requests/minute per model. Waiting a few seconds beats
    a 429. GEMINI_RPM=0 (the default) switches this off for paid keys."""

    def __init__(self, rpm: float):
        self.gap = 60.0 / rpm if rpm > 0 else 0.0
        self.last: dict[str, float] = {}
        self.lock = threading.Lock()

    def wait(self, model: str) -> None:
        if not self.gap:
            return
        with self.lock:
            now = time.monotonic()
            ready = self.last.get(model, 0.0) + self.gap
            delay = max(0.0, ready - now)
            self.last[model] = now + delay
        if delay:
            time.sleep(delay)


class GeminiAgent:
    def __init__(self, client=None):
        self.client = client or genai.Client(
            api_key=config.GEMINI_API_KEY,
            http_options=types.HttpOptions(timeout=config.LLM_TIMEOUT_MS,
                                           retry_options=types.HttpRetryOptions(attempts=1)))   # we handle failover ourselves
        self.system, self.prompt_hash = load_prompt()
        self.pacer = _Pacer(config.GEMINI_RPM)

    def _config(self, submit_only: bool) -> types.GenerateContentConfig:
        fc = types.FunctionCallingConfig(mode="ANY", allowed_function_names=["submit_answer"] if submit_only else None)
        return types.GenerateContentConfig(
            system_instruction=self.system,
            tools=[types.Tool(function_declarations=FUNCTIONS)],
            tool_config=types.ToolConfig(function_calling_config=fc),
            automatic_function_calling=types.AutomaticFunctionCallingConfig(disable=True),
            thinking_config=types.ThinkingConfig(thinking_level=config.THINKING_LEVEL) if config.THINKING_LEVEL else None,
        )

    def _call(self, ctx: RunContext, models: list[str], contents: list, submit_only: bool):
        model = models[0]
        self.pacer.wait(model)
        t0 = time.perf_counter()
        try:
            r = self.client.models.generate_content(model=model, contents=contents, config=self._config(submit_only))
        except errors.APIError as e:
            ms = (time.perf_counter() - t0) * 1000
            ctx.trace.llm_usage(model, ms=ms, stop_reason=f"error {e.code}")
            ctx.trace.error(f"llm.{model}", f"{e.code} {e.status}: {str(e.message)[:200]}")
            if e.code in (401, 403) or (e.code == 400 and "api key" in str(e.message).lower()):
                raise ModelsUnavailable(f"auth: {e.code}") from e   # same key for every model; don't bother
            return self._next(models, e)
        except (httpx2.HTTPError, TimeoutError, ConnectionError) as e:
            ctx.trace.llm_usage(model, ms=(time.perf_counter() - t0) * 1000, stop_reason="error transport")
            ctx.trace.error(f"llm.{model}", f"{type(e).__name__}: {e}")
            return self._next(models, e)

        u = r.usage_metadata
        cand = r.candidates[0] if r.candidates else None
        finish = cand.finish_reason.value if cand and cand.finish_reason else None
        ctx.trace.llm_usage(model, input_tokens=getattr(u, "prompt_token_count", 0), output_tokens=getattr(u, "candidates_token_count", 0),
                            thinking_tokens=getattr(u, "thoughts_token_count", 0), cached_tokens=getattr(u, "cached_content_token_count", 0),
                            ms=(time.perf_counter() - t0) * 1000, stop_reason=finish)
        if cand is None or not cand.content or not cand.content.parts:
            ctx.trace.error(f"llm.{model}", f"empty response, finish={finish}")
            return self._next(models, RuntimeError(f"empty response finish={finish}"))
        if finish in _BLOCKED:
            ctx.trace.error(f"llm.{model}", f"blocked: {finish}")
            return self._next(models, RuntimeError(f"blocked {finish}"))
        return r, cand.content, model

    @staticmethod
    def _next(models: list[str], err: Exception):
        models.pop(0)
        if not models:
            raise ModelsUnavailable(f"{type(err).__name__}: {err}")
        raise _Switched()

    def run(self, ctx: RunContext) -> tuple[ModelOutput, str]:
        ctx.trace.record["prompt_hash"] = self.prompt_hash
        models = [config.PRIMARY_MODEL, config.FALLBACK_MODEL]
        opening = types.Content(role="user", parts=[types.Part(text=(
            f"<customer_question>\n{ctx.question}\n</customer_question>\n"
            f"(Customer is signed in. Today's date: {ctx.as_of.isoformat()}.)"))])
        contents = [opening]
        repaired = False
        turn = 0
        budget = config.MAX_AGENT_TURNS

        while turn < budget:
            with ctx.trace.span("llm.turn", turn=turn, model=models[0] if models else None):
                try:
                    r, content, model_used = self._call(ctx, models, contents, submit_only=(turn == budget - 1))
                except _Switched:
                    contents, turn, repaired = [opening], 0, False   # fresh start on the fallback model
                    continue
            turn += 1
            contents.append(content)          # unchanged: thought signatures must go back as they came
            calls = r.function_calls or []
            if not calls:
                contents.append(types.Content(role="user", parts=[types.Part(text="Finish by calling submit_answer.")]))
                continue

            replies, final = [], None
            for c in calls:
                if c.name == "submit_answer":
                    final = c
                    continue
                body, is_err = _run_tool(ctx, c.name, dict(c.args or {}))
                replies.append(types.Part.from_function_response(
                    name=c.name, id=c.id, response={"error": body} if is_err else {"result": body}))

            if final is not None:
                try:
                    out = ModelOutput.model_validate(dict(final.args or {}))
                    problems = guards.check(out, ctx.guard)
                except ValidationError as e:
                    out, problems = None, [f"schema: {e.errors()[:3]}"]
                if not problems:
                    return out, model_used
                ctx.trace.error("guards", "; ".join(problems))
                if repaired:
                    raise GuardFailure(problems)
                repaired = True
                replies.append(types.Part.from_function_response(name="submit_answer", id=final.id, response={
                    "accepted": False,
                    "problems": problems,
                    "instruction": "Not shown to the customer. Fix these and call submit_answer again. Cite only ids you "
                                   "received from tools in this conversation; every number in a claim must appear in a "
                                   "source it cites."}))
            contents.append(types.Content(role="user", parts=replies))

        raise GuardFailure([f"no accepted answer after {budget} turns"])
