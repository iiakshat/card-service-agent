"""The Gemini loop, tested against a scripted fake client.

This proves the plumbing (tool execution, guard -> repair, model fallback,
rules fallback, customer-id binding). It proves nothing about what the real
model will say; that's what `python -m evals.run_eval --live` is for, and
scripts/gemini_probe.py for whether the API pattern itself works.
"""
from types import SimpleNamespace as NS

from google.genai import errors, types

from agent import config
from agent.agent import Agent
from agent.llm import GeminiAgent


def call(name, args=None, id_="c1"):
    return types.FunctionCall(name=name, args=args or {}, id=id_)


def resp(*calls, finish="STOP"):
    content = types.Content(role="model", parts=[types.Part(function_call=c) for c in calls])
    return NS(candidates=[NS(content=content, finish_reason=types.FinishReason(finish))],
              function_calls=list(calls),
              usage_metadata=NS(prompt_token_count=1200, candidates_token_count=150, thoughts_token_count=40,
                                cached_content_token_count=0))


def submit(answer):
    return resp(call("submit_answer", answer, id_="final"))


class FakeClient:
    """Pops scripted responses per model. An Exception in the script is raised."""

    def __init__(self, scripts):
        self.scripts = scripts
        self.calls = []
        self.seen_contents = []
        self.models = NS(generate_content=self._gen)

    def _gen(self, model, contents, config):
        self.calls.append(model)
        self.seen_contents.append(list(contents))
        item = self.scripts[model].pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def overloaded():
    return errors.ServerError(503, {"error": {"code": 503, "message": "high demand", "status": "UNAVAILABLE"}})


def quota():
    return errors.ClientError(429, {"error": {"code": 429, "message": "quota", "status": "RESOURCE_EXHAUSTED"}})


FX = {"behaviour": "answer", "opening": "Here you go.", "reason_codes": [], "next_step": "",
      "claims": [{"text": "The foreign currency markup is 3.5%.", "sources": ["POL-FEE-007 all"]}]}
BAD_FX = dict(FX, claims=[{"text": "The markup is 2.9%.", "sources": ["POL-FEE-007 all"]}])


def make_agent(scripts):
    a = Agent(mode="offline")
    a.llm = GeminiAgent(client=FakeClient(scripts))
    return a


def test_tool_loop_then_answer():
    a = make_agent({config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "foreign currency markup"})), submit(FX)]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.behaviour == "answer" and r.answered_by == config.PRIMARY_MODEL
    assert "3.5%" in r.message and "[POL-FEE-007]" in r.message


def test_model_turn_sent_back_unchanged():
    """Thought signatures live on the model's parts; they must go back as-is."""
    first = resp(call("search_policy", {"query": "markup"}))
    a = make_agent({config.PRIMARY_MODEL: [first, submit(FX)]})
    a.handle("CUST-2007", "markup?")
    second_request = a.llm.client.seen_contents[1]
    assert first.candidates[0].content in second_request


def test_guard_violation_gets_one_repair():
    a = make_agent({config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(BAD_FX), submit(FX)]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert "3.5%" in r.message and "2.9" not in r.message
    # the rejection went back as a function response to submit_answer
    last_req = a.llm.client.seen_contents[2]
    fr = [p.function_response for c in last_req for p in (c.parts or []) if p.function_response]
    assert any(f.name == "submit_answer" and f.response.get("accepted") is False for f in fr)


def test_two_guard_failures_means_handoff_not_bad_answer():
    a = make_agent({config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(BAD_FX), submit(BAD_FX)]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == "safe-handoff" and "2.9" not in r.message and r.service_request.queue == "GENERAL"


def test_overloaded_primary_restarts_on_fallback():
    a = make_agent({
        config.PRIMARY_MODEL: [overloaded()],
        config.FALLBACK_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(FX)],
    })
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == config.FALLBACK_MODEL
    assert a.llm.client.calls == [config.PRIMARY_MODEL, config.FALLBACK_MODEL, config.FALLBACK_MODEL]
    assert len(a.llm.client.seen_contents[1]) == 1     # fresh conversation, no foreign thought signatures


def test_primary_fails_mid_conversation_restarts_clean():
    a = make_agent({
        config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "markup"})), quota()],
        config.FALLBACK_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(FX)],
    })
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == config.FALLBACK_MODEL and "3.5%" in r.message
    assert len(a.llm.client.seen_contents[2]) == 1


def test_both_models_down_uses_rules():
    a = make_agent({config.PRIMARY_MODEL: [overloaded()], config.FALLBACK_MODEL: [quota()]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == "rules-fallback" and r.degraded and "3.5%" in r.message


def test_safety_block_moves_to_next_model():
    a = make_agent({
        config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "x"}), finish="SAFETY")],
        config.FALLBACK_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(FX)],
    })
    assert a.handle("CUST-2007", "markup?").answered_by == config.FALLBACK_MODEL


def test_model_cannot_pick_another_customer():
    a = make_agent({config.PRIMARY_MODEL: [
        resp(call("get_account_state", {"customer_id": "CUST-2003"})),     # model tries
        submit({"behaviour": "answer", "opening": "Here's what's due.", "reason_codes": [], "next_step": "",
                "claims": [{"text": "Your minimum due is 935.", "sources": ["ACCOUNT"]}]}),
    ]})
    r = a.handle("CUST-2000", "What's my minimum due?")
    assert "935" in r.message     # CUST-2000's figure, not CUST-2003's 3,050


def test_model_never_sees_behavioural_score():
    from agent.context import RunContext
    from agent.llm import _run_tool
    from agent.tracing import Trace
    a = Agent(mode="offline")
    ctx = RunContext("CUST-2000", "q", a.corpus, a.retriever, Trace("CUST-2000", "q"))
    content, _ = _run_tool(ctx, "get_account_state", {})
    assert "behavioural_score" not in content


def test_runs_out_of_turns_forces_submit_only():
    script = [resp(call("search_policy", {"query": f"q{i}"}, id_=f"c{i}")) for i in range(config.MAX_AGENT_TURNS)]
    a = make_agent({config.PRIMARY_MODEL: script})
    r = a.handle("CUST-2007", "markup?")
    assert r.answered_by == "safe-handoff"     # never submitted -> hand-off, not a hang


def test_usage_recorded_with_thinking_as_output():
    a = make_agent({config.PRIMARY_MODEL: [resp(call("search_policy", {"query": "markup"})), submit(FX)]})
    a.handle("CUST-2007", "markup?")
    import json
    from pathlib import Path
    rec = json.loads(sorted(Path(config.TRACE_DIR).glob("*.jsonl"))[-1].read_text(encoding="utf-8").strip().splitlines()[-1])
    assert rec["tokens"] == {"input": 2400, "output": 300, "thinking": 80, "cached": 0}
    assert rec["llm_call_count"] == 2 and rec["cost_usd"] > 0


def test_not_eligible_customer_cannot_be_sent_to_credit_ops():
    """Live run 1: the model referred not-eligible customers to CREDIT_OPS and the
    ticket existed before the guard caught the reply. Now the tool refuses."""
    decline = {"behaviour": "decline_with_reason", "opening": "I've checked this for you.", "reason_codes": [], "next_step": "",
               "claims": [{"text": "Your account does not currently meet the eligibility criteria for a limit increase.",
                           "sources": ["POL-CRD-001 s1"]}]}
    a = make_agent({config.PRIMARY_MODEL: [
        resp(call("check_limit_increase", {"requested_limit": 0})),
        resp(call("raise_service_request", {"category": "CREDIT_OPS", "summary": "limit increase please"}, id_="c2")),
        submit(decline),
    ]})
    r = a.handle("CUST-2007", "Increase my limit please")      # utilisation 38% -> not_eligible
    assert r.service_request is None or r.service_request.queue != "CREDIT_OPS"
    blocked = [p.function_response for c in a.llm.client.seen_contents[2] for p in (c.parts or []) if p.function_response]
    assert any("PolicyBlocked" in str(f.response) for f in blocked)
    assert r.behaviour == "decline_with_reason"
