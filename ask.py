"""Ask the agent one question.

    python ask.py CUST-2000 "Why was I charged an annual fee?"
    python ask.py CUST-2001 "Was my fee waived?" --force-timeout
    python ask.py CUST-2000 "..." --offline      # rules fallback, no API key needed
"""
import argparse
import json
import logging
import sys

from agent import tools
from agent.agent import Agent


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("customer_id")
    p.add_argument("question")
    p.add_argument("--offline", action="store_true", help="skip Claude, use the rules fallback")
    p.add_argument("--live", action="store_true", help="require Claude")
    p.add_argument("--force-timeout", action="store_true", help="make get_account_state time out")
    p.add_argument("--json", action="store_true", help="print the full structured response")
    p.add_argument("--trace", action="store_true", help="print the trace record too")
    a = p.parse_args()

    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if a.force_timeout:
        tools.FORCE_TIMEOUT.add(a.customer_id)
    agent = Agent(mode="offline" if a.offline else "live" if a.live else "auto")
    r = agent.handle(a.customer_id, a.question)

    if a.json:
        print(r.model_dump_json(indent=2))
    else:
        print(f"\n{r.message}\n")
        print(f"[{r.behaviour}] by {r.answered_by}  trace={r.trace_id}" + (f"  DEGRADED: {r.degraded_reason}" if r.degraded else ""))
    if a.trace:
        from agent import config
        from pathlib import Path
        last = sorted(Path(config.TRACE_DIR).glob("*.jsonl"))[-1].read_text(encoding="utf-8").strip().splitlines()[-1]
        print(json.dumps(json.loads(last), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
