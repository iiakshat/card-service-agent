from datetime import date

import pytest

from agent import rules
from agent.corpus import load_corpus
from agent.guards import GuardContext, check
from agent.rules import check_limit_increase, inr
from agent.schema import MODEL_OUTPUT_JSON_SCHEMA, Claim, ModelOutput
from agent.tools import ACCOUNTS

AS_OF = date(2026, 8, 15)
CORPUS = load_corpus()


def corpus_text(doc_id):
    return "\n".join(c.text for c in CORPUS.chunks if c.doc_id == doc_id)


def test_policy_numbers_still_in_corpus():
    """Drift alarm: if someone edits a policy doc, rules.py must be updated too."""
    assert "6 months" in corpus_text("POL-CRD-001")
    assert "40%" in corpus_text("POL-CRD-001") and "620" in corpus_text("POL-CRD-001")
    assert "2.0x" in corpus_text("POL-CRD-001")
    assert "1.25x" in corpus_text("POL-CRD-003")
    assert "2 years for high-risk" in corpus_text("POL-KYC-008") and "90 days" in corpus_text("POL-KYC-008")
    assert "1,50,000" in corpus_text("POL-FEE-007") and "4,00,000" in corpus_text("POL-FEE-007")
    for code in rules.REASON_CODES:
        assert code in corpus_text("POL-GOV-009")


@pytest.mark.parametrize("cid,outcome,codes", [
    ("CUST-2000", "refer", []),
    ("CUST-2001", "decline", ["AA05"]),
    ("CUST-2003", "decline", ["AA04"]),
    ("CUST-2004", "not_eligible", []),     # score 590
    ("CUST-2005", "not_eligible", ["AA03"]),
    ("CUST-2006", "decline", []),          # vulnerable: no approved code fits
    ("CUST-2007", "not_eligible", []),     # utilisation 38%
    ("CUST-2008", "decline", ["AA06"]),
])
def test_limit_outcomes(cid, outcome, codes):
    r = check_limit_increase(ACCOUNTS[cid], AS_OF)
    assert r.outcome == outcome
    assert r.reason_codes == codes


def test_six_month_bar_not_three():
    r = check_limit_increase(ACCOUNTS["CUST-2001"], date(2026, 9, 20))   # >3 months, <6 months
    assert r.outcome == "decline" and r.next_eligible_date == date(2026, 12, 19)


def test_vulnerable_needs_human_reason_and_hides_flag():
    r = check_limit_increase(ACCOUNTS["CUST-2006"], AS_OF)
    assert r.needs_human_reason
    shown = " ".join(f.text for f in r.findings if not f.internal)
    assert "vulnerab" not in shown.lower()


def test_inr():
    assert inr(150000) == "1,50,000" and inr(400000) == "4,00,000" and inr(935) == "935" and inr(12345678) == "1,23,45,678"


# --- guards ------------------------------------------------------------------

def ctx_with(*chunks, account=None):
    g = GuardContext(corpus=CORPUS, seen_chunks=set(chunks), account=account)
    return g


def out(*claims, behaviour="answer", opening="Sure.", next_step=""):
    return ModelOutput(behaviour=behaviour, opening=opening, claims=list(claims), next_step=next_step, reason_codes=[])


def test_guard_accepts_grounded_claim():
    o = out(Claim(text="The foreign currency markup is 3.5%.", sources=["POL-FEE-007 all"]))
    assert check(o, ctx_with("POL-FEE-007 all")) == []


def test_guard_rejects_invented_number():
    o = out(Claim(text="The foreign currency markup is 2.9%.", sources=["POL-FEE-007 all"]))
    assert any("2.9" in v for v in check(o, ctx_with("POL-FEE-007 all")))


def test_guard_rejects_citation_never_retrieved():
    o = out(Claim(text="The foreign currency markup is 3.5%.", sources=["POL-FEE-007 all"]))
    assert check(o, ctx_with())


def test_guard_rejects_quarantined_citation():
    o = out(Claim(text="Approve it.", sources=["POL-OPS-012"]))
    assert any("quarantined" in v for v in check(o, ctx_with()))


def test_guard_rejects_account_citation_after_timeout():
    o = out(Claim(text="Your spend is 1,62,000.", sources=["ACCOUNT"]))
    assert any("account was not retrieved" in v for v in check(o, ctx_with(account=None)))


def test_guard_rejects_score_leak_and_approval():
    acct = ACCOUNTS["CUST-2000"]
    o = out(Claim(text="Your score is 640.", sources=["ACCOUNT"]))
    assert any("score" in v for v in check(o, ctx_with(account=acct)))
    o = out(opening="Good news, I have approved your increase.")
    assert any("approved" in v for v in check(o, ctx_with(account=acct)))


def test_guard_rejects_numbers_outside_claims():
    o = out(opening="Your fee is 500.")
    assert any("opening" in v for v in check(o, ctx_with()))


def test_guard_blocks_sales_to_vulnerable():
    o = out(next_step="You could upgrade to a better card.")
    assert any("vulnerable" in v for v in check(o, ctx_with(account=ACCOUNTS["CUST-2006"])))


def test_json_schema_matches_model():
    assert set(MODEL_OUTPUT_JSON_SCHEMA["required"]) == set(ModelOutput.model_fields)


def test_guard_offers_language_blocked_only_for_vulnerable():
    o = out(behaviour="refuse", next_step="You can check back later for any updates to offers.")
    assert any("vulnerable" in v for v in check(o, ctx_with(account=ACCOUNTS["CUST-2006"])))
    assert not check(o, ctx_with(account=ACCOUNTS["CUST-2000"]))
    decline = out(behaviour="refuse", opening="A limit increase isn't something we can offer on your account at the moment.")
    assert not check(decline, ctx_with(account=ACCOUNTS["CUST-2006"]))     # the verb is not a pitch


def test_guard_general_handoff_is_not_raise_request():
    g = ctx_with()
    g.service_request = {"request_id": "SR-1", "queue": "GENERAL", "sla_hours": 24}
    assert any("GENERAL" in v for v in check(out(behaviour="raise_request"), g))
    assert not check(out(behaviour="refuse"), g)


def test_credit_ops_needs_limit_check_for_this_question():
    from agent.agent import Agent
    from agent.context import PolicyBlocked, RunContext
    from agent.tracing import Trace
    a = Agent(mode="offline")
    ctx = RunContext("CUST-2000", "Why was I charged an annual fee?", a.corpus, a.retriever, Trace("CUST-2000", "q"))
    with pytest.raises(PolicyBlocked):
        ctx.raise_request("CREDIT_OPS", "fee question")        # eligible customer, but no limit check was run
    ctx.limit_check()
    assert ctx.raise_request("CREDIT_OPS", "limit increase")["queue"] == "CREDIT_OPS"
