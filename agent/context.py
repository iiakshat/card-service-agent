"""Per-request wrapper around the tools. Both the LLM path and the rules
fallback go through this, so tracing, retries and the guard's record of
"what did we actually look at" are the same for both.

customer_id is bound here from the session. The model never gets to choose it:
otherwise "check CUST-2003's balance" is a data leak waiting to happen.
"""
from __future__ import annotations

import json
import time
from datetime import date
from typing import Optional

from . import config, rules, tools
from .corpus import Corpus
from .guards import GuardContext
from .retrieval import HybridRetriever, RetrievalResult
from .tracing import Trace


class PolicyBlocked(Exception):
    """A tool action that policy forbids for this customer. The message is for the model."""


class RunContext:
    def __init__(self, customer_id: str, question: str, corpus: Corpus, retriever: HybridRetriever,
                 trace: Trace, as_of: date | None = None):
        self.customer_id = customer_id
        self.question = question
        self.corpus = corpus
        self.retriever = retriever
        self.trace = trace
        self.as_of = as_of or config.AS_OF
        self.guard = GuardContext(corpus=corpus)
        self.account_error: Optional[str] = None     # "timeout" | "not_found"
        self._account_fetched = False
        self.limit_result: Optional[rules.LimitCheck] = None

    # --- retrieval -----------------------------------------------------------
    def search(self, query: str, k: int = 4) -> RetrievalResult:
        with self.trace.span("retrieve", query=query) as s:
            res = self.retriever.search(query, k=k)
            s["hits"] = [h.chunk.chunk_id for h in res.hits]
            s["confident"] = res.confident
            s["why"] = res.why
        for h in res.hits:
            self.guard.seen_chunks.add(h.chunk.chunk_id)
        return res

    def cite(self, *chunk_ids: str) -> None:
        """Rules-derived claims cite chunks directly; mark them as seen."""
        for c in chunk_ids:
            if c != "ACCOUNT" and self.corpus.get(c):
                self.guard.seen_chunks.add(c)

    # --- get_account_state ---------------------------------------------------
    def account(self) -> Optional[dict]:
        if self._account_fetched:
            return self.guard.account
        attempts = 1 + config.ACCOUNT_RETRIES
        for attempt in range(1, attempts + 1):
            try:
                with self.trace.span("tool.get_account_state", attempt=attempt):
                    acct = tools.get_account_state(self.customer_id)
                self.guard.account = acct
                self.account_error = None
                break
            except tools.UpstreamTimeout:
                self.account_error = "timeout"
                if attempt < attempts:
                    time.sleep(0.2)   # it's an idempotent read, one quick retry is safe
            except tools.CustomerNotFound:
                self.account_error = "not_found"
                break
        self._account_fetched = True
        return self.guard.account

    # --- rules -----------------------------------------------------------------
    def limit_check(self, requested_limit: int | None = None) -> Optional[rules.LimitCheck]:
        acct = self.account()
        if acct is None:
            return None
        with self.trace.span("rules.limit_increase") as s:
            res = rules.check_limit_increase(acct, self.as_of, requested_limit)
            s["outcome"] = res.outcome
            s["reason_codes"] = res.reason_codes
        self.limit_result = res
        self.guard.limit_check = res
        for f in res.findings:
            self.cite(*f.sources)
        self.guard.tool_texts.append(json.dumps(res.to_tool_result(), default=str))
        self.guard.tool_texts.extend(f.text for f in res.findings if not f.internal)
        return res

    def fee_check(self) -> Optional[list[rules.Finding]]:
        acct = self.account()
        if acct is None:
            return None
        with self.trace.span("rules.fee_waiver"):
            findings = rules.check_fee_waiver(acct)
        # arithmetic done by the rules engine (e.g. "2,38,000 short") counts as grounded;
        # arithmetic done in the model's head does not
        self.guard.tool_texts.extend(f.text for f in findings)
        for f in findings:
            self.cite(*f.sources)
        return findings

    # --- raise_service_request ------------------------------------------------
    def raise_request(self, category: str, summary: str) -> dict:
        # A limit review ticket only goes to CREDIT_OPS when the rules say "refer".
        # Found in the first live eval: the model sent not-eligible customers there,
        # the guard blocked the reply, but the ticket already existed. Prevent, don't detect.
        # Run 2: an annual-fee question got a CREDIT_OPS ticket because the customer
        # happened to be eligible. So the limit check must have been run *for this
        # question* first; the tool no longer runs it on the model's behalf.
        if category == "CREDIT_OPS":
            lc = self.limit_result
            if lc is None or lc.outcome != "refer":
                outcome = lc.outcome if lc else "not checked: CREDIT_OPS is only for limit increase requests, after check_limit_increase"
                self.trace.error("tool.raise_service_request", f"CREDIT_OPS blocked: limit outcome {outcome}")
                raise PolicyBlocked(f"Not raised. The limit rules outcome is '{outcome}', so this customer must not be "
                                    f"referred to CREDIT_OPS. Explain the outcome instead (behaviour decline_with_reason).")
        # One ticket per question. Stops a model restart (fallback) or a chatty
        # model from opening two requests for the same problem.
        if self.guard.service_request:
            existing = self.guard.service_request
            if existing["queue"] != category:
                self.trace.error("tool.raise_service_request", f"second request ({category}) ignored; already raised {existing['queue']}")
            return existing
        try:
            with self.trace.span("tool.raise_service_request", category=category):
                sr = tools.raise_service_request(self.customer_id, category, summary)
        except tools.InvalidCategory as e:
            # POL-SVC-006: can't categorise with confidence -> GENERAL. Never guess.
            self.trace.error("tool.raise_service_request", str(e))
            with self.trace.span("tool.raise_service_request", category="GENERAL", rerouted_from=category):
                sr = tools.raise_service_request(self.customer_id, "GENERAL", summary)
        sr["sla_text"] = tools.QUEUES[sr["queue"]]["sla_text"]
        self.guard.service_request = sr
        self.guard.tool_texts.append(json.dumps(sr))
        self.cite("POL-SVC-006 all")
        return sr
