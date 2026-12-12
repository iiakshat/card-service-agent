import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# The data looks like it was cut around Aug 2026 (statements due 2026-09-08).
# Date-based rules (6-month gap, re-KYC) depend on "today", so evals pin it.
AS_OF = date.fromisoformat(os.getenv("AGENT_AS_OF", "2026-08-15"))

PRIMARY_MODEL = os.getenv("AGENT_MODEL", "claude-opus-5-5")
FALLBACK_MODEL = os.getenv("AGENT_FALLBACK_MODEL", "claude-sonnet-5-5")
EFFORT = os.getenv("AGENT_EFFORT", "low")       # service Q&A, not hard reasoning; re-tune with evals

PROMPT_VERSION = os.getenv("AGENT_PROMPT_VERSION", "v1")
PROMPT_DIR = ROOT / "prompts"
TRACE_DIR = Path(os.getenv("AGENT_TRACE_DIR", ROOT / "traces"))

# $ per million tokens: (input, output, cache_read). Update when pricing moves.
PRICES = {
    "claude-opus-5-5": (4.00, 20.00, 0.20),
    "claude-sonnet-5-5": (2.00, 10.00, 0.10),
    "claude-haiku-5-5": (0.10, 0.50, 0.01),
}

MAX_AGENT_TURNS = 6          # tool-call round trips before we give up and hand off
ACCOUNT_RETRIES = 1          # one retry on UpstreamTimeout, then degrade
