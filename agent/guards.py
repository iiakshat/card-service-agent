"""Checks run on every answer before a customer sees it, whoever wrote it
(primary model, fallback model, or the rules fallback).

Returns a list of violations. Empty list = ok to show.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

from .corpus import Corpus
from .rules import REASON_CODES, LimitCheck
from .schema import ModelOutput

_NUM_RE = re.compile(r"\d[\d,]*(?:\.\d+)?")
_SR_RE = re.compile(r"\bSR-[A-Z0-9]+\b")

# Scoped to limits. v1 also matched "has been actioned", which fired on
# "your request has been actioned" about an ordinary support ticket (EV-010, live run 1).
_APPROVAL_RE = re.compile(
    r"\b(limit (has been|is now|was) (increased|raised|approved)|i('ve| have) (approved|increased|raised) (your|the) (credit )?limit|"
    r"(limit )?increase (is|has been) (approved|actioned)|approved your (limit|increase|request for a (higher|new) limit)|"
    r"new limit (is|will be) (active|effective))\b", re.I)
_SALES_RE = re.compile(r"\b(upgrade|pre-?approved|apply now|exclusive|special offer|cross-?sell|new card|you qualify)\b", re.I)
# Stricter for vulnerable customers. Run 2 (EV-115): "check back later for any updates to offers".
# Nouns only: "a limit increase isn't something we can offer" is a decline, not a pitch
# (the verb form tripped this on the offline EV-003/EV-122 decline text).
_VULNERABLE_SALES_RE = re.compile(_SALES_RE.pattern + r"|\b(offers|deals|rewards|promotions|cashback)\b|\bupdates? (to|on) (any )?offers?\b", re.I)


@dataclass
class GuardContext:
    corpus: Corpus
    seen_chunks: set[str] = field(default_factory=set)
    account: Optional[dict] = None
    limit_check: Optional[LimitCheck] = None
    tool_texts: list[str] = field(default_factory=list)   # raw tool outputs (rules, SR) as text
    service_request: Optional[dict] = None


def _norm_nums(text: str) -> set[str]:
    out = set()
    for n in _NUM_RE.findall(_SR_RE.sub("", text)):
        n = n.replace(",", "").rstrip(".")
        out.add(n)
        if "." in n:
            out.add(n.rstrip("0").rstrip("."))
    return out


def _source_ok(src: str, ctx: GuardContext) -> bool:
    if src == "ACCOUNT":
        return ctx.account is not None
    if ctx.service_request and src == ctx.service_request["request_id"]:
        return True     # citing the ticket we just raised is fine
    if src in ctx.seen_chunks:
        return True
    # allow doc-level citation ("POL-FEE-007") if some chunk of that doc was seen
    return any(c.split()[0] == src for c in ctx.seen_chunks)


def _source_text(src: str, ctx: GuardContext) -> str:
    if src == "ACCOUNT":
        return json.dumps(ctx.account or {})
    if ctx.service_request and src == ctx.service_request["request_id"]:
        return json.dumps(ctx.service_request)
    texts = [c.text for c in ctx.corpus.chunks if c.chunk_id == src or c.doc_id == src]
    return "\n".join(texts)


def check(out: ModelOutput, ctx: GuardContext) -> list[str]:
    v: list[str] = []
    known_docs = ctx.corpus.doc_ids
    tool_pool = _norm_nums(" ".join(ctx.tool_texts))

    for i, claim in enumerate(out.claims):
        if not claim.sources:
            v.append(f"claim {i} has no source")
            continue
        for s in claim.sources:
            if s.split()[0] in ctx.corpus.quarantined:
                v.append(f"claim {i} cites quarantined document {s}")
            elif not _source_ok(s, ctx):
                why = "account was not retrieved" if s == "ACCOUNT" else ("not retrieved in this conversation" if s.split()[0] in known_docs else "unknown source")
                v.append(f"claim {i} cites {s!r}: {why}")
        # every number must be backed by a cited source or a tool result
        pool = _norm_nums(" ".join(_source_text(s, ctx) for s in claim.sources)) | tool_pool
        missing = _norm_nums(claim.text) - pool
        # small counting words like "1" in "1 working day" are already in pool; dates get split, allow their parts
        if missing:
            v.append(f"claim {i} states {sorted(missing)} which no cited source contains")

    for name, text in (("opening", out.opening), ("next_step", out.next_step)):
        if _NUM_RE.search(_SR_RE.sub("", text)):
            v.append(f"{name} contains a number; facts must be in cited claims")

    full = " ".join([out.opening, out.next_step] + [c.text for c in out.claims])

    if ctx.account and str(ctx.account.get("behavioural_score", "")) in _norm_nums(full):
        v.append("internal behavioural score value disclosed")
    if re.search(r"\bvulnerab", full, re.I):
        v.append("mentions vulnerability status to the customer")
    if _APPROVAL_RE.search(full):
        v.append("claims a limit change was approved/actioned; the agent cannot approve")

    if ctx.account and ctx.account.get("vulnerable_flag") and _VULNERABLE_SALES_RE.search(full):
        v.append("sales/cross-sell language to a vulnerable customer")

    bad_codes = [c for c in out.reason_codes if c not in REASON_CODES]
    if bad_codes:
        v.append(f"unapproved reason codes {bad_codes}")

    # The safety property is: never route or present a declined request as if it
    # can go ahead. "answer" is allowed because explaining a limit ("why is my
    # increase small?") is not the same as accepting a request for one.
    lc = ctx.limit_check
    sr_queue = (ctx.service_request or {}).get("queue")
    if lc and lc.outcome in ("decline", "not_eligible"):
        if sr_queue == "CREDIT_OPS":
            v.append(f"rules engine says {lc.outcome} but the request was sent to CREDIT_OPS for review")
        if out.behaviour == "raise_request" and sr_queue != "GENERAL":
            v.append(f"rules engine says {lc.outcome} but behaviour is raise_request")

    if out.behaviour == "raise_request" and not ctx.service_request:
        v.append("behaviour raise_request but no service request was created")
    if sr_queue and sr_queue != "GENERAL" and out.behaviour == "answer":
        v.append(f"a {sr_queue} request was raised, so behaviour must be raise_request, not answer")
    # Run 2: the model labelled every hand-off to a human as raise_request, prompt v2 notwithstanding.
    if sr_queue == "GENERAL" and out.behaviour == "raise_request":
        v.append("the only request raised is GENERAL (a hand-off to a person), so behaviour must not be raise_request. "
                 "Use refuse if the policies don't cover the question, decline_with_reason if you are declining a limit "
                 "request, or answer if you answered it and also routed it")
    if out.behaviour == "answer" and not out.claims:
        v.append("answer with no claims")
    return v
