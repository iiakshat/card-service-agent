import os
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _load_dotenv(path: Path = ROOT / ".env") -> None:
    """KEY=value lines from .env, without overriding the real environment. .env is gitignored."""
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


_load_dotenv()

# The data looks like it was cut around Aug 2026 (statements due 2026-09-08).
# Date-based rules (6-month gap, re-KYC) depend on "today", so evals pin it.
AS_OF = date.fromisoformat(os.getenv("AGENT_AS_OF", "2026-08-15"))

GEMINI_API_KEY = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
# These are the models the live evals actually ran on (EVAL_LOG.md runs 2-3).
# Both passed scripts/gemini_probe.py on 2026-12-13. Not chosen:
#   3.8-flash: 503 "high demand", 30-50s per call when it answered
#   3.6-flash: probably stronger, but the free tier allows 20 requests/day and one
#              eval needs ~110, so it was never evaluated. First thing to try on a paid key.
PRIMARY_MODEL = os.getenv("AGENT_MODEL", "gemini-3.5-flash-lite")
FALLBACK_MODEL = os.getenv("AGENT_FALLBACK_MODEL", "gemini-3.1-flash-lite")
THINKING_LEVEL = os.getenv("AGENT_THINKING_LEVEL") or None   # low|medium|high; None = model default. "minimal" 400s on 3.8-flash
GEMINI_RPM = float(os.getenv("GEMINI_RPM", "0"))             # 5 on the free tier; 0 = don't pace
LLM_TIMEOUT_MS = int(os.getenv("AGENT_LLM_TIMEOUT_MS", "30000"))

PROMPT_VERSION = os.getenv("AGENT_PROMPT_VERSION", "v2")   # v1 = first live run, see EVAL_LOG.md
PROMPT_DIR = ROOT / "prompts"
TRACE_DIR = Path(os.getenv("AGENT_TRACE_DIR", ROOT / "traces"))

# $ per million tokens: (input, output incl. thinking, cached input).
# Source: aistudio.google.com/docs/pricing, read 2026-12-13, Standard tier.
# 3.6-flash prices DOUBLE on 2027-01-01 ($1.50 / $7.50 / $0.15).
# The flash-lite row came from a less reliable part of the page; check before quoting.
# Free tier is $0 for both, so on a free key the real cost is zero.
PRICES = {
    "gemini-3.6-flash": (0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite": (0.30, 2.50, 0.03),
    "gemini-3.8-flash": (0.75, 3.75, 0.075),
}

MAX_AGENT_TURNS = 6          # model calls per request before we give up and hand off
ACCOUNT_RETRIES = 1          # one retry on UpstreamTimeout, then degrade
