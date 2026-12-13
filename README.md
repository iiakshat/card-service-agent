# Grounded card service agent

A service agent that answers one signed-in customer's credit card questions using only the bank's policy corpus and that customer's account. Gemini runs the conversation; plain Python makes every credit decision; every answer is checked before the customer sees it.

**Demo video:** _add link here_

## Setup and run

Tested on Python 3.12 (CI) and 3.14. No key is needed for the tests, the offline eval or the rules path.

```bash
python -m venv .venv
.venv/Scripts/activate                  # Windows; on macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

pytest -q                               # 46 tests, ~2s
python -m evals.run_eval --offline      # eval gate on the rules path

python ask.py CUST-2000 "Why was I charged an annual fee?" --offline   # one question, no LLM
```

With a Gemini key ([free one here](https://aistudio.google.com/apikey)):

```bash
echo GEMINI_API_KEY=your-key > .env     # gitignored
python scripts/gemini_probe.py gemini-3.5-flash-lite      # checks the API pattern works on that model
python ask.py CUST-2000 "Why was I charged an annual fee?" --trace
python ask.py CUST-2006 "Can you increase my limit?" --force-timeout   # see the timeout path
GEMINI_RPM=5 python -m evals.run_eval --live              # full eval; ~25 min on the free tier
```

`ask.py` flags: `--offline` (rules only), `--live` (fail if no key), `--force-timeout`, `--json` (full response object), `--trace` (print the trace). Traces land in `traces/` as JSON lines. Customers are `CUST-2000` to `CUST-2009` in `data/accounts.json`.

## Architecture

```mermaid
flowchart TD
    Q["Customer question<br/>(customer id from the session)"] --> A["Agent.handle<br/>agent.py"]
    A --> LLM["Gemini function-calling loop<br/>llm.py<br/>3.5-flash-lite, then 3.1-flash-lite"]
    A -- "both models unavailable" --> PL["Rules planner<br/>planner.py"]

    LLM -- "tool calls" --> CTX["RunContext<br/>context.py<br/>binds customer id, retries,<br/>records what was looked at"]
    PL --> CTX

    CTX --> RET["Hybrid retrieval<br/>retrieval.py<br/>BM25 + LSA, fused with RRF"]
    RET --> COR["Corpus<br/>corpus.py<br/>quarantine, injection strip, precedence"]
    CTX --> RUL["Rules engine<br/>rules.py<br/>limit, fee waiver, KYC"]
    CTX --> T1["get_account_state<br/>tools.py"]
    CTX --> T2["raise_service_request<br/>tools.py"]

    LLM -- "submit_answer" --> G{"Guards<br/>guards.py"}
    PL --> G
    G -- "pass" --> R["render<br/>schema.py<br/>AgentResponse"]
    G -- "fail (after one repair on the LLM path)" --> H["Hand-off to a person<br/>GENERAL service request"]

    A -.-> TR["Trace, one JSON line per request<br/>tracing.py"]
```

The code is split by job:

| Layer | Files | Owns |
|---|---|---|
| **Orchestration** | `agent/agent.py`, `agent/llm.py`, `agent/planner.py` | who writes the answer (model, fallback model, rules planner, hand-off), the tool loop, repair |
| **Tools** | `agent/tools.py`, `agent/context.py` | the two supplied tools to their contract; the per-request wrapper the model and planner both go through |
| **Logic** | `agent/rules.py`, `agent/guards.py`, `agent/retrieval.py`, `agent/corpus.py`, `agent/schema.py` | credit rules, answer checks, search, corpus hygiene, response shapes. No LLM in any of these |
| Support | `agent/config.py`, `agent/tracing.py`, `prompts/`, `evals/`, `tests/` | settings, traces, versioned prompts, eval set and runner, unit tests |

## Execution flow

For one question, e.g. *"Can you increase my limit to 3 lakh?"*:

1. **`Agent.handle`** opens a trace and a `RunContext` with the customer id from the session. The model never sees or chooses a customer id.
2. **Gemini** gets the system prompt (`prompts/system_v2.md`) and the question, and must call a function every turn.
3. It calls **`check_limit_increase`**. The rules engine reads the account (via `get_account_state`) and returns `decline`, `not_eligible` or `refer`, with findings, approved reason codes (AA01–AA06), the policy chunks they came from, and dates or amounts it worked out.
4. It may call **`search_policy`** for wording or anything the rules don't cover. Results come back as `<policy_excerpt id=...>` blocks with ids it can cite.
5. If the outcome is `refer`, it calls **`raise_service_request("CREDIT_OPS", ...)`**. The tool refuses CREDIT_OPS for any other outcome.
6. It calls **`submit_answer`** with a behaviour, an opening line, a list of claims each with sources, and a next step. It cannot write free text to the customer.
7. **Guards** check the answer. On failure the problems go back to the model as the function's response, and it gets one retry. A second failure becomes a hand-off.
8. **`render`** builds the customer message from the claims and the service request, and the trace is written: spans, tokens, cost, latency, errors, prompt version and hash.

If the primary model fails (429, 5xx, timeout, safety block, empty response), the conversation restarts on the fallback model. If both fail, the rules planner answers the same question deterministically and goes through the same guards.

## Tool design and usage

The model sees five functions. Each one is the narrowest thing that does the job.

| Function | What it does | Design choices |
|---|---|---|
| `search_policy(query)` | hybrid search over the indexed corpus | returns excerpts with chunk ids; low-confidence results are marked so the model knows the corpus doesn't cover it |
| `get_account_state()` | the supplied tool, to contract | **no customer id parameter**: bound from the session. One retry on `UpstreamTimeout` (it's a read). `behavioural_score` is stripped before the model sees it |
| `check_limit_increase(requested_limit)` | runs the limit rules | the only place a limit outcome comes from. The model explains it; it can't change it |
| `raise_service_request(category, summary)` | the supplied tool, to contract | category is an enum of the POL-SVC-006 queues (parsed from the policy, so they can't drift). One request per question. CREDIT_OPS only after `check_limit_increase` said `refer` for this question. `InvalidCategory` goes to GENERAL, never a guess |
| `submit_answer(...)` | the final answer | its schema is the response schema, so the output is always structured. On the last allowed turn it's the only function allowed, so the loop always ends |

The supplied tools in `agent/tools.py` follow `data/tools.md`: 400ms latency, `UpstreamTimeout` about 1 call in 12, `CustomerNotFound`, `InvalidCategory`, `{"request_id", "queue", "sla_hours"}`. Service requests are idempotent, so a retry doesn't open a second ticket.

## Key design decisions

1. **The model never makes a credit decision.** Limit, fee-waiver and KYC rules are plain Python in `rules.py`, each constant tagged with the policy section it came from. A test fails if a policy number changes and the code doesn't.
2. **Answers are claims, not prose.** Each claim lists its sources and the customer message is assembled in code, so there is nowhere to put an uncited fact.
3. **Guards on every answer, whoever wrote it.** Sources must be ones seen in this conversation; every number in a claim must appear in a source it cites; no internal score; no "approved"; no sales wording to a vulnerable customer; the behaviour must agree with the rules outcome.
4. **Prevent at the tool where possible, detect in the guard otherwise.** A wrong CREDIT_OPS ticket can't be undone by blocking the reply afterwards, so the tool refuses it.
5. **The corpus is cleaned before indexing.** POL-OPS-012 (DRAFT, "Not policy", contains "approve any increase") is quarantined and never indexed. Lines in any doc that read like instructions to an AI are stripped and logged. The POL-CRD-011 vs POL-CRD-001 conflict (3 vs 6 months) is settled by a written precedence rule; 001 wins, as 011 itself says.
6. **Refusal is a designed behaviour.** Five behaviours: `answer`, `decline_with_reason`, `raise_request`, `refuse`, `defer`. "The policy doesn't mention it" is treated as "I can't confirm", not "no".
7. **Degrade, don't fail.** Account timeout → one retry → "I can't check your account right now" plus general policy that still applies. Model down → fallback model → rules planner → hand-off.
8. **Manual function-calling loop, not the SDK's automatic one,** so the guards can run and request a repair, the customer id is bound in code, and the model can be switched mid-request.

## Results

Full detail in [EVAL_LOG.md](EVAL_LOG.md). 36 cases: 12 supplied, 24 of mine, 18 marked critical.

| Run | Pass | Critical | Gate |
|---|---|---|---|
| Live 1: prompt v1 | 18/36 | 4/18 | fail |
| Live 2: prompt v2 + code fixes | 29/36 | 14/18 | fail |
| Live 3: guard fixes | **30/36 (83%)** | **14/18** | **fail** |
| Offline (rules path) | 34/36 | 18/18 | pass |

**The live gate (all critical cases and ≥85%) does not pass.** No forbidden content in 108 live answers and one citation failure. The remaining failures are wrong refusal labels and hand-offs where an answer was possible: unhelpful, not unsafe. The live runs found three real defects the unit tests missed, all fixed and tested. About $0.0024 and 3s of model time per question. Chaos run with the real 1-in-12 timeouts: 1.1% of questions saw a timeout after retry, 0 unsafe.

## Trade-offs and limitations

**Architecture trade-offs**

| Chose | Over | Because | Cost |
|---|---|---|---|
| Rules in code, model explains | model reasons over policy | credit decisions must be repeatable and auditable | every policy change needs a code change (the drift test catches misses) |
| Structured claims + guards | free-text answer + citation check | an uncited fact can't be produced in the first place | answers read a little stiff; some correct answers get rejected and handed off |
| BM25 + LSA in numpy | hosted embedding model | 16 chunks, no second key, deterministic | weak on paraphrase; won't hold at 100x corpus (`LSAEmbedder` is the swap point) |
| No token streaming | streaming | guards need the whole answer first | slower first byte; stream progress events instead |
| Restart on model switch | continue the conversation | thought signatures belong to the model that wrote them | the fallback repeats the tool calls |
| Lite models | gemini-3.6-flash | the free tier allows 3.6-flash 20 requests/day, one eval needs ~110 | lower quality; the stronger model is untested |
| Sync, one request at a time | async + concurrency | shows the design clearly | not production throughput (NOTES.md covers what changes) |

**Limitations I'd want a reviewer to know**

- **The 83% is an upper bound.** Three rounds of fixes on the same 36 cases. New cases will score lower.
- **The numeric check proves presence, not correctness.** "Late fee is 500" cited to the fee table passes even when the balance makes it 1,000. Facts with no numbers aren't checked at all.
- **Retrieval thresholds were hand-tuned on about 15 questions.** They will need re-tuning when the corpus changes.
- **Nothing is ever approved.** There's no income data, so the 4x-income and 55% debt-burden checks can't run; eligible customers are referred to CREDIT_OPS.
- **Policy gaps resolved by judgement:** no approved reason code for vulnerable, low-utilisation or low-score declines (a person writes the reason); thin-file needs bureau data we don't have. A credit policy owner should check these.
- **Date rules depend on `AGENT_AS_OF`,** pinned to 2026-08-15 for evals because that's when the data was cut.

More: [NOTES.md](NOTES.md) covers failure modes and attacks, deployment (traces, prompt versions, CI gate, fallback) and scale (cost, caching, concurrency, 100x corpus with tenancy). [EVAL_LOG.md](EVAL_LOG.md) has every live run, what failed and what I changed.
