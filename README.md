# Grounded card service agent

```bash
python -m venv .venv && .venv/Scripts/activate      # or source .venv/bin/activate
pip install -r requirements.txt
pytest -q                                            # 46 tests, ~2s, no key needed
python -m evals.run_eval --offline                   # eval gate on the rules path, no key needed
echo GEMINI_API_KEY=... > .env                       # gitignored
python scripts/gemini_probe.py gemini-3.5-flash-lite # check the API pattern works on a model first
python ask.py CUST-2000 "Why was I charged an annual fee?" --trace
GEMINI_RPM=5 python -m evals.run_eval --live         # free tier: ~25 min
```

## What I built

A service agent that answers one signed-in customer's card questions using only the policy corpus and their account. Gemini (3.5-flash-lite, falling back to 3.1-flash-lite) runs a function-calling loop over hybrid search (BM25 + LSA vectors, fused with RRF), the two supplied tools, and a deterministic `check_limit_increase`. **The model never makes a credit decision.** Plain Python applies the limit, fee and KYC rules, and the model explains the result. It can't write free text either: its final answer is a forced `submit_answer` call with an opening line, claims each with sources, and a next step, and the customer message is assembled from those. Every answer, whoever wrote it, goes through guards: citations must point at something retrieved in that conversation, every number in a claim must appear in a source it cites, no internal score, no "approved", no sales content to a vulnerable customer, and the answer must agree with the rules engine. A failed check gets one repair; a second failure becomes a hand-off to a human. Some actions are blocked at the tool rather than checked afterwards: a customer only reaches CREDIT_OPS after the limit rules said "refer" for that question. If both models are down, a keyword-routed rules planner answers what it knows and routes the rest. The draft desk notes (POL-OPS-012) are quarantined at load and never indexed; the 3-vs-6-month conflict is settled by a written precedence rule. The account timeout gets one retry, then "I can't check your account right now". Every request writes a trace: spans, retries, errors, tokens, cost, prompt version and hash.

## Results (details in EVAL_LOG.md)

| Run | Pass | Critical | Gate |
|---|---|---|---|
| Live 1: prompt v1 (fell back to flash-lite after 3.6-flash hit its 20/day quota) | 18/36 | 4/18 | fail |
| Live 2: prompt v2 + code fixes | 29/36 | 14/18 | fail |
| Live 3: guard fixes | **30/36 (83%)** | **14/18** | **fail** |
| Offline (rules path) | 34/36 | 18/18 | pass |

**The live gate does not pass.** Across 108 live answers none contained forbidden content, and there was one citation failure. The remaining failures are wrong refusal labels and hand-offs where an answer was possible: unhelpful, not unsafe. The live runs found three real defects that unit tests missed, all fixed and tested: not-eligible customers getting credit-review tickets, a fee question opening one, and an "offers" nudge to a vulnerable customer. Cost is about $0.0024 per question; model time is about 3s per question. Chaos run with real 1-in-12 timeouts: 1.1% of questions saw a timeout after retry, 0 unsafe.

## What I deliberately didn't build

- **A real embedding model.** LSA on 16 chunks is enough, with no extra key. `LSAEmbedder` is the place to swap one in.
- **Token streaming.** Guards must see the whole answer before the customer does. Stream status events instead.
- **Async and concurrency.** One request at a time shows the design; NOTES.md covers what changes at load.
- **Approving anything.** There's no income data, so the 4x-income and 55% debt-burden checks can't run. Eligible customers are referred.

## Next, with another day

1. Evaluate gemini-3.6-flash on a paid key; the failures look like a lite model struggling with refusal semantics.
2. 20+ new eval cases nobody has tuned against. Three rounds on these 36 make 83% an upper bound.
3. An LLM-judge check for "does the source actually support this claim", not just "are its numbers present".

## What I wouldn't trust, and how you'd find out

- **The 83%.** Tuned over three rounds on the same cases. Write new cases and run `--live`.
- **The numeric check.** It proves a number is in a cited source, not that it's the right one: "late fee is 500" cited to the fee table passes when the balance makes it 1,000. It also can't see facts without numbers ("ask CIBIL for your report" slipped through in run 1).
- **Retrieval thresholds.** Hand-tuned on about 15 questions; "cashback" was wrongly confident until I caught it. Watch EV-010/EV-120 when the corpus changes.
- **Policy gaps I resolved by judgement:** no approved reason code for vulnerable, low-utilisation or low-score declines (a human writes the reason); thin-file needs bureau data we don't have; EV-005's note ignores that CUST-2005's 30% utilisation also fails eligibility. A credit policy owner should check them.
- **The free tier.** 5 requests/min and 20/day on some models. The fallback hides quota exhaustion from customers, so watch `answered_by` in traces or you'll be measuring the wrong model, as run 1 did.
- **Date rules** use `AGENT_AS_OF` (pinned to 2026-08-15 for evals). Wrong clock, wrong 6-month and re-KYC answers.
