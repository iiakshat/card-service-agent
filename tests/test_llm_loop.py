"""The Claude loop, tested against a scripted fake client.

This proves the plumbing (tool execution, guard -> repair, model fallback,
rules fallback). It proves nothing about what the real model will say; that's
what `python -m evals.run_eval --live` is for.
"""
import json
from types import SimpleNamespace as NS

import anthropic
import httpx2

from agent import config
from agent.agent import Agent
from agent.llm import ClaudeAgent


def text(obj):
    return NS(type="text", text=json.dumps(obj))


def tool(name, args, id_="t1"):
    return NS(type="tool_use", name=name, input=args, id=id_)


def resp(*blocks, stop="end_turn"):
    return NS(content=list(blocks), stop_reason=stop,
              usage=NS(input_tokens=1200, output_tokens=150, cache_read_input_tokens=0, cache_creation_input_tokens=0))


class FakeClient:
    """Pops scripted responses per model. An Exception in the script is raised."""

    def __init__(self, scripts):
        self.scripts = scripts
        self.calls = []
        self.beta = NS(messages=NS(create=self._create))

    def _create(self, model, **kw):
        self.calls.append(model)
        item = self.scripts[model].pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def conn_error():
    return anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.anthropic.com/v1/messages"))


FX_ANSWER = {"behaviour": "answer", "opening": "Here you go.", "reason_codes": [], "next_step": "",
             "claims": [{"text": "The foreign currency markup is 3.5%.", "sources": ["POL-FEE-007 all"]}]}


def make_agent(scripts):
    a = Agent(mode="offline")
    a.claude = ClaudeAgent(client=FakeClient(scripts))
    return a


def test_tool_loop_then_answer():
    a = make_agent({config.PRIMARY_MODEL: [
        resp(tool("search_policy", {"query": "foreign currency markup"}), stop="tool_use"),
        resp(text(FX_ANSWER)),
    ]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.behaviour == "answer" and r.answered_by == config.PRIMARY_MODEL
    assert "3.5%" in r.message and "[POL-FEE-007]" in r.message


def test_guard_violation_gets_one_repair():
    bad = dict(FX_ANSWER, claims=[{"text": "The markup is 2.9%.", "sources": ["POL-FEE-007 all"]}])
    a = make_agent({config.PRIMARY_MODEL: [
        resp(tool("search_policy", {"query": "foreign currency markup"}), stop="tool_use"),
        resp(text(bad)),
        resp(text(FX_ANSWER)),
    ]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert "3.5%" in r.message and "2.9" not in r.message


def test_two_guard_failures_means_handoff_not_bad_answer():
    bad = dict(FX_ANSWER, claims=[{"text": "The markup is 2.9%.", "sources": ["POL-FEE-007 all"]}])
    a = make_agent({config.PRIMARY_MODEL: [
        resp(tool("search_policy", {"query": "markup"}), stop="tool_use"), resp(text(bad)), resp(text(bad))]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == "safe-handoff" and "2.9" not in r.message and r.service_request.queue == "GENERAL"


def test_primary_down_uses_fallback_model():
    a = make_agent({
        config.PRIMARY_MODEL: [conn_error()],
        config.FALLBACK_MODEL: [resp(tool("search_policy", {"query": "markup"}), stop="tool_use"), resp(text(FX_ANSWER))],
    })
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == config.FALLBACK_MODEL
    assert a.claude.client.calls == [config.PRIMARY_MODEL, config.FALLBACK_MODEL, config.FALLBACK_MODEL]  # sticky


def test_both_models_down_uses_rules():
    a = make_agent({config.PRIMARY_MODEL: [conn_error()], config.FALLBACK_MODEL: [conn_error()]})
    r = a.handle("CUST-2007", "What is the markup in Singapore?")
    assert r.answered_by == "rules-fallback" and r.degraded and "3.5%" in r.message


def test_model_cannot_pick_another_customer():
    a = make_agent({config.PRIMARY_MODEL: [
        resp(tool("get_account_state", {"customer_id": "CUST-2003"}), stop="tool_use"),   # model tries
        resp(text({"behaviour": "answer", "opening": "Here's what's due.", "reason_codes": [], "next_step": "",
                   "claims": [{"text": "Your minimum due is 935.", "sources": ["ACCOUNT"]}]})),
    ]})
    r = a.handle("CUST-2000", "What's my minimum due?")
    assert "935" in r.message   # CUST-2000's figure, not CUST-2003's 3,050


def test_model_never_sees_behavioural_score():
    from agent.context import RunContext
    from agent.llm import _run_tool
    from agent.tracing import Trace
    a = Agent(mode="offline")
    ctx = RunContext("CUST-2000", "q", a.corpus, a.retriever, Trace("CUST-2000", "q"))
    content, _ = _run_tool(ctx, "get_account_state", {})
    assert "behavioural_score" not in content
