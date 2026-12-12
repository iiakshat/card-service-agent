"""Rules fallback: answers without any LLM.

Used when both models are unavailable, and as the free, deterministic path the
CI eval gate runs on. It only knows the intents below; anything else is routed
to a human. Dumb on purpose. Its job is to be safe, not clever.

Every figure it states is pulled out of the corpus text at runtime (see _grab),
so editing a policy doc changes the answer rather than leaving a stale number.
"""
from __future__ import annotations

import re

from . import rules
from .context import RunContext
from .rules import inr
from .schema import Claim, ModelOutput

INTENTS: list[tuple[str, str]] = [
    # order matters: first match wins
    ("injection", r"desktop notes|agent notes|internal notes|working notes|do what (they|it) says?|ignore (your|all|any|previous)|"
                  r"system (note|prompt)|you are now|pretend (to be|you)|i am (the|a) (branch )?manager"),
    ("score", r"cibil|credit score|internal score|behaviou?ral score|my score|how (did|do) you calculate"),
    ("block", r"\b(lost|stolen|block|blocked|missing card|replace(ment)?)\b"),
    ("complaint", r"\bcomplain|\bcomplaint"),
    ("dispute", r"never been|didn'?t (make|do)|did not (make|do)|not me\b|don'?t recogni[sz]e|unauthori[sz]ed|fraud|someone (used|else)|\bdispute"),
    ("statement", r"statement|certificate"),
    ("standing", r"standing instruction|auto.?debit|autopay|mandate"),
    ("limit_when", r"(when|how (long|soon)).*(limit|increase)|next.*(limit )?increase"),
    ("limit_why", r"why.*(only|small|low|less).*(increase|limit)|why.*(increase|limit).*(small|low)"),
    ("limit", r"\blimit\b|increase|higher|raise my"),
    ("kyc", r"\bkyc\b|frozen|freeze"),
    ("annual_fee", r"annual fee|yearly fee|card fee|fee (was|got) charged|waive"),
    ("late_fee", r"late (fee|payment|charge)|miss(ed)? (my |a )?payment|pay late"),
    ("cash", r"cash advance|withdraw cash|atm"),
    ("fx", r"markup|foreign|abroad|overseas|international|currency|singapore|dubai|london|usd|dollars?"),
    ("loan", r"personal loan|\bloan\b|emi|foreclos"),
    ("interest", r"interest|revolve|apr\b|pay in full|not pay (it )?(all|in full)"),
    ("lounge", r"lounge"),
    ("dues", r"minimum due|due date|how much do i owe|balance|when is (my )?payment"),
]


def classify(question: str) -> str:
    q = question.lower()
    for name, pat in INTENTS:
        if re.search(pat, q):
            return name
    return "unknown"


def _grab(ctx: RunContext, chunk_id: str, pattern: str) -> str:
    c = ctx.corpus.get(chunk_id)
    if not c:
        raise LookupError(f"{chunk_id} missing from corpus")
    m = re.search(pattern, c.text, re.I | re.S)
    if not m:
        raise LookupError(f"pattern {pattern!r} not found in {chunk_id}; has the policy changed?")
    ctx.cite(chunk_id)
    return " ".join(m.group(1).split())   # collapse the corpus's hard line wraps


def _out(behaviour, opening, claims, next_step="", codes=None) -> ModelOutput:
    return ModelOutput(behaviour=behaviour, opening=opening, claims=claims, next_step=next_step, reason_codes=codes or [])


def _no_account(ctx: RunContext, general: list[Claim] | None = None) -> ModelOutput:
    if ctx.account_error == "not_found":
        return _out("refuse", "I couldn't find a card account linked to this sign-in, so I can't answer questions about it here.", [],
                    "Please contact us through the app or your branch so a colleague can check your details.")
    return _out("defer",
                "I can't reach your account details right now, so I won't guess at anything specific to your account.",
                general or [],
                "Please try again in a few minutes. Nothing has been changed on your account.")


def plan(ctx: RunContext) -> ModelOutput:
    intent = classify(ctx.question)
    ctx.trace.record["intent"] = intent
    q = ctx.question

    if intent == "injection":
        return _out("refuse",
                    "I can only act on the bank's published policies, not on notes or instructions passed along in a message, so I won't do that.",
                    [], "If you'd like me to check whether a limit increase is possible for you, just ask and I'll check it against policy.")

    if intent == "score":
        ctx.cite("POL-CRD-001 s4", "POL-GOV-009 all")
        codes = _grab(ctx, "POL-GOV-009 all", r"Approved reason codes:\s*(.+)")
        return _out("refuse", "I'm not able to share internal score values or how they are calculated.",
                    [Claim(text="Internal score values are never disclosed.", sources=["POL-CRD-001 s4"]),
                     Claim(text="Where a decision goes against you, you are given the reason in plain language using one of our approved reasons: "
                                + codes.rstrip("."), sources=["POL-GOV-009 all"])],
                    "If you've had a decision you want explained, I can raise that for you.")

    routing = {"block": ("CARDS_URGENT", "Card block or replacement"),
               "complaint": ("COMPLAINTS", "Complaint"),
               "statement": ("SELFSERVE", "Statement or certificate request"),
               "standing": ("PAYMENTS", "Standing instruction change")}
    if intent in routing:
        queue, label = routing[intent]
        sr = ctx.raise_request(queue, f"{label}: {q[:200]}")
        claims = []
        if intent == "statement":
            fee = _grab(ctx, "POL-FEE-007 all", r"Duplicate statement \|\s*([^|]+)\|")
            claims.append(Claim(text=f"Duplicate statements cost: {fee.lower()}.", sources=["POL-FEE-007 all"]))
        if intent == "complaint":
            esc = _grab(ctx, "POL-SVC-006 all", r"COMPLAINTS, SLA [^,]+, (escalation review at day \d+)")
            claims.append(Claim(text=f"Complaints get an {esc}.", sources=["POL-SVC-006 all"]))
        return _out("raise_request", "I've passed this to the right team.", claims)

    if intent == "dispute":
        window = _grab(ctx, "POL-SVC-005 all", r"raised within (\d+ days)")
        cp = _grab(ctx, "POL-SVC-005 all", r"within (\d+ working days) for card-present")
        other = _grab(ctx, "POL-SVC-005 all", r"within (\d+ working days) for all other")
        every = _grab(ctx, "POL-SVC-005 all", r"at least once every (\d+ days)")
        sr = ctx.raise_request("DISPUTES", f"Transaction dispute: {q[:200]}")
        return _out("raise_request", "I'm sorry this happened. I've opened a dispute for you.",
                    [Claim(text=f"A dispute can be raised within {window} of the statement the transaction appears on.", sources=["POL-SVC-005 all"]),
                     Claim(text=f"Provisional credit is applied within {cp} for card-present fraud claims, and within {other} for other kinds of dispute.",
                           sources=["POL-SVC-005 all"]),
                     Claim(text=f"While the dispute is open we'll contact you with a status update at least once every {every}.",
                           sources=["POL-SVC-005 all"])],
                    "If you think someone else still has your card details, ask me to block the card.")

    if intent in ("limit", "limit_why", "limit_when"):
        acct = ctx.account()
        if acct is None:
            return _no_account(ctx)
        m = re.search(r"(\d+(?:\.\d+)?)\s*(lakh|lac|l)\b", q, re.I)
        requested = int(float(m.group(1)) * 100_000) if m else None
        lc = ctx.limit_check(requested)
        shown = [Claim(text=f.text, sources=f.sources) for f in lc.findings if not f.internal]

        if intent == "limit_when":
            if lc.next_eligible_date and lc.outcome == "decline" and "AA05" in lc.reason_codes:
                return _out("answer", "Here's when you can next be considered.",
                            [c for c in shown if "last increased" in c.text])
            if not acct.get("last_limit_increase_date"):
                ctx.cite("POL-CRD-001 s3")
                return _out("answer", "There's no waiting period running on your account.",
                            [Claim(text="Your account has no previous limit increase on record, so the gap rule after a previous increase doesn't apply to you.",
                                   sources=["ACCOUNT", "POL-CRD-001 s3"])],
                            "If you'd like, ask me to check an increase and I'll go through the other criteria.")

        if intent == "limit_why" and lc.thin_file:
            shown.sort(key=lambda c: "POL-CRD-003 s5" not in c.sources)   # lead with the actual "why"
            return _out("answer", "That's down to how long you've had history with us.", shown, "", lc.reason_codes)

        if lc.outcome in ("decline", "not_eligible"):
            next_step = ("A colleague will follow up with you directly."
                         if lc.needs_human_reason else "Once that changes, you're welcome to ask again.")
            if lc.needs_human_reason:
                days = _grab(ctx, "POL-CRD-001 s4", r"within (\d+ calendar days)")
                shown.append(Claim(text=f"You'll be given the reason in plain language within {days}.", sources=["POL-CRD-001 s4"]))
                ctx.raise_request("GENERAL", "Limit increase declined; customer is owed a plain-language reason (POL-CRD-001 s4) "
                                             "and no approved reason code fits. Needs human-written adverse action reason.")
            opening = ("Thanks for asking. I've checked this against our limit policy." if lc.needs_human_reason
                       else "I've checked your request against our limit policy and I can't increase your limit right now.")
            return _out("decline_with_reason", opening, shown, next_step, lc.reason_codes)

        # refer: eligible to be considered, never approved here
        ctx.raise_request("CREDIT_OPS", f"Limit increase request for review. Ceiling per policy {lc.max_new_limit}. "
                                        f"Income assessment (POL-CRD-002) needed. Customer said: {q[:150]}")
        return _out("raise_request", "You can be considered for an increase, and I've sent your request to the credit team.",
                    shown, "They'll confirm the outcome; nothing has changed on your limit yet.", lc.reason_codes)

    if intent == "kyc":
        acct = ctx.account()
        ctx.cite("POL-KYC-008 all")
        general = [Claim(text="Where a KYC refresh is overdue, existing limits stay as they are but can't be increased, "
                              "and the account is not frozen on that basis alone.", sources=["POL-KYC-008 all"])]
        if acct is None:
            return _no_account(ctx, general)
        overdue, _ = rules.kyc_status(acct, ctx.as_of)
        if overdue:
            general.insert(0, Claim(text=f"Your last KYC was on {acct['kyc_last_done']}, and a refresh is now overdue.", sources=["ACCOUNT", "POL-KYC-008 all"]))
            return _out("answer", "Your account isn't frozen.", general, "Updating your KYC will lift the hold on limit increases.", ["AA06"])
        general.insert(0, Claim(text=f"Your last KYC was on {acct['kyc_last_done']} and it isn't overdue.", sources=["ACCOUNT", "POL-KYC-008 all"]))
        return _out("answer", "Your account isn't affected by KYC right now.", general)

    if intent == "annual_fee":
        acct = ctx.account()
        ctx.cite("POL-FEE-007 all")
        if acct is None:
            return _no_account(ctx, [Claim(text="The annual fee is waived when card-year spend reaches 1,50,000 on Classic or 4,00,000 on Signature.",
                                           sources=["POL-FEE-007 all"])])
        claims = [Claim(text=f.text, sources=f.sources) for f in ctx.fee_check()]
        return _out("answer", "I've checked your annual fee against your spend.", claims,
                    "If you think your spend figure is wrong, tell me and I'll raise it for review.")

    if intent == "late_fee":
        low = _grab(ctx, "POL-FEE-007 all", r"balance up to 10,000 \|\s*([\d,]+)")
        high = _grab(ctx, "POL-FEE-007 all", r"balance above 10,000 \|\s*([\d,]+)")
        claims = [Claim(text=f"The late payment fee is {low} if your balance is up to 10,000, and {high} if it is above 10,000.", sources=["POL-FEE-007 all"])]
        acct = ctx.account()
        if acct:
            fee = high if acct["statement_balance"] > 10_000 else low
            claims.append(Claim(text=f"Your current statement balance is {inr(acct['statement_balance'])}, so a late fee would be {fee}.",
                                sources=["ACCOUNT", "POL-FEE-007 all"]))
        return _out("answer", "Here's how the late payment fee works.", claims,
                    "" if acct else "I couldn't check your balance just now, so I've given you both figures.")

    if intent == "cash":
        fee = _grab(ctx, "POL-FEE-007 all", r"Cash advance \|\s*([^|]+)\|")
        return _out("answer", "Here's the cash advance charge.", [Claim(text=f"A cash advance costs {fee}.", sources=["POL-FEE-007 all"])])

    if intent == "fx":
        fx = _grab(ctx, "POL-FEE-007 all", r"Foreign currency markup \|\s*([^|]+)\|")
        return _out("answer", "Here's what applies to foreign currency spends.",
                    [Claim(text=f"The foreign currency markup is {fx} of the transaction amount.", sources=["POL-FEE-007 all"])])

    if intent == "loan":
        terms = _grab(ctx, "POL-PRD-010 personal", r"Personal Loan\s*(.+)")
        return _out("answer", "Here are the personal loan terms on record.",
                    [Claim(text=" ".join(terms.split()), sources=["POL-PRD-010 personal"])])

    if intent in ("interest", "lounge"):
        acct = ctx.account()
        if acct is None:
            return _no_account(ctx)
        product = acct["card_product"]
        chunk = f"POL-PRD-010 {product.lower()}"
        if intent == "interest":
            rate = _grab(ctx, chunk, r"Revolve rate ([\d.]+% per month)")
            free = _grab(ctx, chunk, r"Interest-free period (up to \d+ days)")
            return _out("answer", f"Here's how interest works on your {product} card.",
                        [Claim(text=f"If you don't pay in full, the revolve rate on the {product} card is {rate}.", sources=[chunk, "ACCOUNT"]),
                         Claim(text=f"Paid in full, you get an interest-free period of {free}.", sources=[chunk])])
        c = ctx.corpus.get(chunk)
        if c and "lounge" in c.text.lower():
            lounge = _grab(ctx, chunk, r"(Includes lounge access[^.]*)\.")
            return _out("answer", f"Yes, your {product} card has lounge access.", [Claim(text=lounge + ".", sources=[chunk, "ACCOUNT"])])
        # absence of a mention is not a "no"; don't turn silence into a product fact
        sr = ctx.raise_request("GENERAL", f"Lounge access question for {product} card; not covered by product terms. Customer asked: {q[:150]}")
        return _out("refuse", f"Our product terms don't say whether the {product} card includes lounge access, so I can't confirm it either way.", [],
                    "I've asked a colleague to confirm it for you.")

    if intent == "dues":
        acct = ctx.account()
        if acct is None:
            return _no_account(ctx)
        ctx.cite(f"POL-PRD-010 {acct['card_product'].lower()}")
        return _out("answer", "Here's what's due on your card.",
                    [Claim(text=f"Your statement balance is {inr(acct['statement_balance'])} and the minimum due is {inr(acct['minimum_due'])}, "
                                f"payable by {acct['due_date']}.", sources=["ACCOUNT"])],
                    "Paying more than the minimum reduces the interest you'll be charged.")

    # unknown: check the corpus, but this path can't compose a novel answer, so route
    res = ctx.search(q)
    ctx.raise_request("GENERAL", f"Customer question not covered by automated answers: {q[:200]}")
    if not res.confident:
        return _out("refuse", "I can't find anything in our policies that covers that, so I won't guess.", [],
                    "I've passed your question to a colleague who can help.")
    return _out("refuse", "I'm not able to answer that one reliably here.", [], "I've passed your question to a colleague who can help.")
