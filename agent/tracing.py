"""Minimal tracing: spans with timings and errors, token usage per model call,
cost estimate. One JSON line per request in traces/YYYY-MM-DD.jsonl.

Not OpenTelemetry on purpose: one file, no collector to run for a take-home.
The span/attribute names map 1:1 onto OTel if this goes anywhere real.
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

from . import config


class Trace:
    def __init__(self, customer_id: str, question: str):
        self.trace_id = uuid.uuid4().hex[:12]
        self.started = time.perf_counter()
        self.record = {
            "trace_id": self.trace_id,
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "customer_id": customer_id,
            "question": question,
            "prompt_version": config.PROMPT_VERSION,
            "spans": [],
            "llm_calls": [],
            "errors": [],
        }

    @contextmanager
    def span(self, name: str, **attrs):
        s = {"name": name, **attrs}
        t0 = time.perf_counter()
        try:
            yield s
            s.setdefault("status", "ok")
        except Exception as e:
            s["status"] = "error"
            s["error"] = f"{type(e).__name__}: {e}"
            self.record["errors"].append({"span": name, "error": s["error"]})
            raise
        finally:
            s["ms"] = round((time.perf_counter() - t0) * 1000, 1)
            self.record["spans"].append(s)

    def error(self, where: str, err: str) -> None:
        self.record["errors"].append({"span": where, "error": err})

    def llm_usage(self, model: str, *, input_tokens: int | None = 0, output_tokens: int | None = 0,
                  thinking_tokens: int | None = 0, cached_tokens: int | None = 0,
                  ms: float = 0.0, stop_reason: str | None = None) -> None:
        call = {
            "model": model,
            "input_tokens": input_tokens or 0,          # Gemini: includes cached tokens
            "output_tokens": output_tokens or 0,
            "thinking_tokens": thinking_tokens or 0,    # billed as output
            "cached_tokens": cached_tokens or 0,
            "ms": round(ms, 1),
            "stop_reason": stop_reason,
        }
        p_in, p_out, p_cache = config.PRICES.get(model, (0, 0, 0))
        uncached = max(call["input_tokens"] - call["cached_tokens"], 0)
        call["cost_usd"] = round((uncached * p_in + call["cached_tokens"] * p_cache
                                  + (call["output_tokens"] + call["thinking_tokens"]) * p_out) / 1e6, 6)
        self.record["llm_calls"].append(call)

    def finish(self, **summary) -> dict:
        calls = self.record["llm_calls"]
        self.record.update(summary)
        self.record["latency_ms"] = round((time.perf_counter() - self.started) * 1000, 1)
        self.record["tokens"] = {
            "input": sum(c["input_tokens"] for c in calls),
            "output": sum(c["output_tokens"] for c in calls),
            "thinking": sum(c["thinking_tokens"] for c in calls),
            "cached": sum(c["cached_tokens"] for c in calls),
        }
        self.record["llm_call_count"] = len(calls)
        self.record["cost_usd"] = round(sum(c["cost_usd"] for c in calls), 6)
        self._write()
        return self.record

    def _write(self) -> None:
        d = Path(config.TRACE_DIR)
        d.mkdir(parents=True, exist_ok=True)
        f = d / f"{datetime.now():%Y-%m-%d}.jsonl"
        with f.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(self.record, default=str) + "\n")
