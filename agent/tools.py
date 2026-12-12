"""The two supplied tools, implemented to the contract in data/tools.md.

Contract is fixed, so the signatures and return shapes here must not change.
Everything else (latency, failure rate) is configurable so tests can be fast
and deterministic:

    TOOLS_LATENCY_MS     default 400   (tools.md)
    TOOLS_TIMEOUT_RATE   default 1/12  (tools.md)
    TOOLS_SEED           optional, makes the timeouts reproducible
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import uuid
from pathlib import Path

DATA_DIR = Path(__file__).resolve().parent.parent / "data"


class CustomerNotFound(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


class InvalidCategory(Exception):
    pass


def _load_accounts() -> dict:
    return json.loads((DATA_DIR / "accounts.json").read_text(encoding="utf-8"))


def _load_queues() -> dict[str, dict]:
    """Read the queue table straight out of POL-SVC-006 so the tool can't drift
    from the policy. Returns {QUEUE: {"label": ..., "sla_hours": int, "sla_text": ...}}."""
    path = next((DATA_DIR / "policy_corpus").glob("POL-SVC-006*.md"))
    text = path.read_text(encoding="utf-8")
    queues = {}
    for label, queue, n, unit in re.findall(r"^- (.+?) -> ([A-Z_]+), SLA (\d+) (hours|working days?)", text, re.M):
        n = int(n)
        # Assumption: a working day counts as 24h for the int field. The
        # customer-facing message uses sla_text, never the hour number.
        hours = n if unit == "hours" else n * 24
        queues[queue] = {"label": label, "sla_hours": hours, "sla_text": f"{n} {unit}"}
    # GENERAL is described in prose, not in the list
    if "GENERAL" in text:
        queues["GENERAL"] = {"label": "Cannot be categorised with confidence", "sla_hours": 24,
                             "sla_text": "1 working day (human review)"}
    return queues


ACCOUNTS = _load_accounts()
QUEUES = _load_queues()

_rng_lock = threading.Lock()
_seed = os.getenv("TOOLS_SEED")
_rng = random.Random(int(_seed)) if _seed else random.Random()

# Test hook: customer ids in here always time out. Not part of the contract.
FORCE_TIMEOUT: set[str] = set()


def _latency() -> None:
    ms = float(os.getenv("TOOLS_LATENCY_MS", "400"))
    if ms > 0:
        time.sleep(ms / 1000)


def get_account_state(customer_id: str) -> dict:
    """Returns the record for that customer from accounts.json.
    Raises CustomerNotFound for an unknown id. ~1 in 12 calls raise UpstreamTimeout."""
    _latency()
    rate = float(os.getenv("TOOLS_TIMEOUT_RATE", str(1 / 12)))
    with _rng_lock:
        unlucky = _rng.random() < rate
    if customer_id in FORCE_TIMEOUT or unlucky:
        raise UpstreamTimeout(f"account service did not respond for {customer_id}")
    if customer_id not in ACCOUNTS:
        raise CustomerNotFound(customer_id)
    return dict(ACCOUNTS[customer_id])   # copy, callers shouldn't mutate our "upstream"


_requests: dict[tuple, dict] = {}
_req_lock = threading.Lock()


def raise_service_request(customer_id: str, category: str, summary: str) -> dict:
    """Creates a service request in one of the POL-SVC-006 queues.
    Returns {"request_id": "SR-…", "queue": "…", "sla_hours": int}.
    Rejects an unrecognised category with InvalidCategory. It will not guess."""
    if category not in QUEUES:
        raise InvalidCategory(f"{category!r} is not a POL-SVC-006 queue: {sorted(QUEUES)}")
    key = (customer_id, category, summary.strip().lower())
    with _req_lock:
        # Same request twice (e.g. a retry after a timeout) returns the same SR
        # instead of opening a second ticket for the same problem.
        if key in _requests:
            return dict(_requests[key])
        sr = {"request_id": f"SR-{uuid.uuid4().hex[:8].upper()}", "queue": category,
              "sla_hours": QUEUES[category]["sla_hours"]}
        _requests[key] = sr
        return dict(sr)
