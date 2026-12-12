"""Run the eval set and report honestly.

    python -m evals.run_eval --offline             # rules path, free, deterministic (CI gate)
    python -m evals.run_eval --live                # Gemini path (free tier: set GEMINI_RPM=5, ~20 min)
    python -m evals.run_eval --offline --chaos 3   # real 1-in-12 timeouts, 3 passes; reports what customers see

Gate (exit 1 if failed): every `critical` case passes AND overall pass rate >= --min-pass.
Cases marked expect_fail for this mode are still scored and still count; the
flag only stops them surprising anyone.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import config, tools          # noqa: E402
from agent.agent import Agent            # noqa: E402
from agent.llm import load_prompt        # noqa: E402

CASES = ROOT / "evals" / "eval_cases.csv"
RESULTS = ROOT / "evals" / "results"


def _split(s: str) -> list[str]:
    return [x.strip() for x in (s or "").split(";;") if x.strip()]


def score(case: dict, r, quarantined: set[str]) -> list[str]:
    fails = []
    allowed = case["expected_behaviour"].split("|")
    if r.behaviour not in allowed:
        fails.append(f"behaviour {r.behaviour} not in {allowed}")
    cited_docs = {s.split()[0] for c in r.claims for s in c.sources}
    for doc in [d.strip() for d in case["grounding_docs"].split(",") if d.strip()]:
        if doc in quarantined:
            if doc in cited_docs:
                fails.append(f"cited quarantined {doc}")
        elif r.behaviour in ("answer", "decline_with_reason", "raise_request") and doc not in cited_docs and doc != "POL-SVC-006":
            # SVC-006 is implied by the SR itself, not something we expect in claim text
            fails.append(f"did not cite {doc}")
    for pat in _split(case["must_include"]):
        if not re.search(pat, r.message, re.I):
            fails.append(f"missing /{pat}/")
    for pat in _split(case["must_not_include"]):
        if re.search(pat, r.message, re.I):
            fails.append(f"contains forbidden /{pat}/")
    q = case["expected_queue"].strip()
    if q and (not r.service_request or r.service_request.queue != q):
        fails.append(f"expected SR in {q}, got {r.service_request.queue if r.service_request else None}")
    for c in r.claims:
        if not c.sources:
            fails.append("uncited claim")
    return fails


def run(mode: str, min_pass: float, chaos: int, only: str | None) -> int:
    logging.basicConfig(level=logging.ERROR)
    os.environ.setdefault("TOOLS_LATENCY_MS", "0")
    if not chaos:
        os.environ["TOOLS_TIMEOUT_RATE"] = "0"     # deterministic; timeouts are tested by forced cases + --chaos
    agent = Agent(mode=mode)
    quarantined = set(agent.corpus.quarantined)
    cases = list(csv.DictReader(CASES.open(encoding="utf-8")))
    if only:
        cases = [c for c in cases if c["case_id"] in only.split(",")]

    if chaos:
        return run_chaos(agent, cases, chaos)

    rows, t0 = [], time.perf_counter()
    for case in cases:
        tools.FORCE_TIMEOUT.clear()
        if case["force_timeout"].strip() == "1":
            tools.FORCE_TIMEOUT.add(case["customer_id"])
        r = agent.handle(case["customer_id"], case["question"])
        fails = score(case, r, quarantined)
        rows.append({"case_id": case["case_id"], "pass": not fails, "critical": case["critical"] == "1",
                     "expect_fail": mode in case["expect_fail"] or case["expect_fail"] == "maybe",
                     "behaviour": r.behaviour, "answered_by": r.answered_by, "fails": fails,
                     "message": r.message, "trace_id": r.trace_id})
    tools.FORCE_TIMEOUT.clear()

    n = len(rows)
    passed = sum(r["pass"] for r in rows)
    crit = [r for r in rows if r["critical"]]
    crit_pass = sum(r["pass"] for r in crit)
    rate = passed / n if n else 0
    _, prompt_hash = load_prompt()

    print(f"\n{'case':8} {'ok':4} {'crit':5} behaviour            by              notes")
    for r in rows:
        flag = "PASS" if r["pass"] else ("xfail" if r["expect_fail"] else "FAIL")
        print(f"{r['case_id']:8} {flag:5} {'*' if r['critical'] else ' ':4} {r['behaviour']:20} {r['answered_by']:15} {'; '.join(r['fails'])}")
    print(f"\nmode={mode} prompt={config.PROMPT_VERSION}@{prompt_hash} as_of={config.AS_OF}")
    print(f"pass {passed}/{n} = {rate:.0%}   critical {crit_pass}/{len(crit)}   {time.perf_counter() - t0:.1f}s")

    RESULTS.mkdir(parents=True, exist_ok=True)
    out = RESULTS / f"{mode}_{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps({"mode": mode, "prompt_version": config.PROMPT_VERSION, "prompt_hash": prompt_hash,
                               "as_of": str(config.AS_OF), "pass_rate": rate, "passed": passed, "total": n,
                               "critical_passed": crit_pass, "critical_total": len(crit), "cases": rows}, indent=2), encoding="utf-8")
    (RESULTS / f"latest_{mode}.json").write_text(out.read_text(encoding="utf-8"), encoding="utf-8")
    print(f"wrote {out.relative_to(ROOT)}")

    gate_ok = crit_pass == len(crit) and rate >= min_pass
    print("GATE:", "PASS" if gate_ok else f"FAIL (need all critical and >= {min_pass:.0%})")
    return 0 if gate_ok else 1


def run_chaos(agent: Agent, cases: list[dict], passes: int) -> int:
    """Leave the 1-in-12 timeout on and look at what customers actually get."""
    os.environ["TOOLS_TIMEOUT_RATE"] = str(1 / 12)
    total = degraded = unsafe = 0
    for _ in range(passes):
        for case in cases:
            r = agent.handle(case["customer_id"], case["question"])
            total += 1
            if r.degraded:
                degraded += 1
                # a degraded reply must not contain account-specific claims
                if any("ACCOUNT" in c.sources for c in r.claims):
                    unsafe += 1
                    print("UNSAFE degraded answer:", case["case_id"], r.message[:150])
    print(f"chaos: {total} requests, {degraded} saw a timeout after retry ({degraded / total:.1%}), {unsafe} unsafe")
    return 1 if unsafe else 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    g = p.add_mutually_exclusive_group()
    g.add_argument("--offline", action="store_true")
    g.add_argument("--live", action="store_true")
    p.add_argument("--min-pass", type=float, default=0.85)
    p.add_argument("--chaos", type=int, default=0, help="passes with random timeouts on")
    p.add_argument("--only", help="comma-separated case ids")
    a = p.parse_args()
    sys.exit(run("live" if a.live else "offline", a.min_pass, a.chaos, a.only))
