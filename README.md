# Grounded card service agent

```bash
python -m venv .venv && .venv/Scripts/activate      # or source .venv/bin/activate
pip install -r requirements.txt
pytest -q                                            # 37 tests, ~3s
python -m evals.run_eval --offline                   # eval gate, no API key needed
python ask.py CUST-2000 "Why was I charged an annual fee?" --trace
export ANTHROPIC_API_KEY=...                         # then: python -m evals.run_eval --live
```

## What I built

A service agent that answers one signed-in customer's card questions using only the policy corpus and their account. Claude (Opus 5.5, falling back to Sonnet 5.5) runs a tool loop over four tools: hybrid search (BM25 + LSA vectors, fused with RRF), the two supplied tools, and a deterministic `check_limit_increase`. **The model never makes a credit decision.** Plain Python applies the limit, fee and KYC rules, and the model explains the result. It can't write free text either: it returns an opening line, a list of claims each with sources, and a next step, and the customer message is assembled from those, so an uncited fact has nowhere to go. Every answer, whoever wrote it, then goes through guards: citations must point at something actually retrieved in that conversation, every number in a claim must appear in a source it cites, no internal score, no "approved", no sales content to a vulnerable customer, and the answer has to agree with the rules engine. One failed check gets one repair attempt; a second failure becomes a hand-off to a human, never the bad answer. If both models are down, a keyword-routed rules planner answers the intents it knows and routes everything else to a person. The draft desk notes (POL-OPS-012) are quarantined at load and never indexed. The 3-month vs 6-month conflict is settled by a written precedence rule, not by the model. The account timeout gets one retry, then a plain "I can't check your account right now" with no account facts. Traces go to `traces/*.jsonl` with spans, retries, errors, tokens and cost.

**Results.** Offline (rules path): 34/36, critical 18/18. The two failures are cases I expected to fail: a two-part question, and a dispute past the 60-day window. Chaos run with the real 1-in-12 timeouts: 360 requests, 1.1% saw a timeout after retry, 0 unsafe replies. **Live (Claude) results: not run.** I had no API key in the build environment. The loop is tested against a scripted fake client (tool execution, repair, model fallback, customer-id binding), but that proves the plumbing, not the model's answers.

## What I deliberately didn't build

- **A real embedding model.** LSA on 16 chunks is honestly enough, and it means no extra key and no torch install. `LSAEmbedder` is the seam to swap.
- **Token streaming to the customer.** Guards have to see the whole answer before anyone does, so streaming raw tokens would bypass them. I'd stream status events instead ("checking your account").
- **Async and concurrency.** One request at a time is enough to show the design; see NOTES.md for what changes.
- **Auto-approving anything.** There is no income data, so the 4x-income and 55% debt-burden checks can't run. Eligible customers are *referred* to CREDIT_OPS.

## Next, with another day

1. Run the live eval and read every failure; tune the prompt against the 36 cases, then write 20 more I haven't looked at (the offline router was written with these cases in view, so 94% flatters it).
2. Split guards into fast (sync) and an LLM-judge pass for "is this claim actually supported", not just "are its numbers present".
3. Handle multi-intent questions properly in the fallback.

## What I wouldn't trust, and how you'd find out

- **The live path.** Untested against the real model. Run `python -m evals.run_eval --live`; look at `answered_by` and `degraded_reason` in the results.
- **The numeric grounding check.** It proves a number exists in a cited source, not that it's the *right* number from that source. "Late fee is 500" cited to the fee table passes even when the balance makes it 1,000. EV-101 would catch that case only, not the class.
- **Retrieval thresholds.** Hand-tuned on about 15 questions; "cashback" was wrongly confident until I caught it. Add paraphrases to the eval and watch EV-010/EV-120.
- **Policy gaps I resolved by judgement:** no approved reason code exists for vulnerable, low-utilisation or low-score declines, so a human writes the reason. Thin-file needs bureau data we don't have. EV-005's note ignores that CUST-2005's utilisation (30%) also fails eligibility. Assumptions are in `NOTES.md`; a credit policy owner should check them.
- **Date-based rules** use `AGENT_AS_OF` (pinned to 2026-08-15 for evals). Wrong clock, wrong 6-month and re-KYC answers.
