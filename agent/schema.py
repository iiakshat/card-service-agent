"""Response shapes.

The model never writes the customer-facing message directly. It returns an
opening line, a list of claims (each with sources), and a next step; we render
the message from those. A fact that isn't a claim has nowhere to go, and the
guard rejects digits in the opening/next_step for the same reason.
"""
from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

Behaviour = Literal["answer", "decline_with_reason", "raise_request", "refuse", "defer"]


class Claim(BaseModel):
    text: str
    sources: list[str] = Field(min_length=1)


class ModelOutput(BaseModel):
    behaviour: Behaviour
    opening: str
    claims: list[Claim]
    next_step: str
    reason_codes: list[str] = []


class ServiceRequestRef(BaseModel):
    request_id: str
    queue: str
    sla_hours: int
    sla_text: str


class AgentResponse(BaseModel):
    behaviour: Behaviour
    message: str
    claims: list[Claim]
    reason_codes: list[str]
    service_request: Optional[ServiceRequestRef] = None
    degraded: bool = False
    degraded_reason: Optional[str] = None
    answered_by: str                 # model id, or "rules-fallback", or "safe-handoff"
    prompt_version: str
    trace_id: str


# Parameters of the submit_answer function the model must call.
# tests/test_rules_and_guards.py checks it stays in step with ModelOutput.
MODEL_OUTPUT_JSON_SCHEMA = {
    "type": "object",
    "properties": {
        "behaviour": {"type": "string", "enum": ["answer", "decline_with_reason", "raise_request", "refuse", "defer"]},
        "opening": {"type": "string", "description": "One short sentence. No facts, no numbers."},
        "claims": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "text": {"type": "string"},
                    "sources": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["text", "sources"],
                "additionalProperties": False,
            },
        },
        "next_step": {"type": "string", "description": "What happens next for the customer. No new facts."},
        "reason_codes": {"type": "array", "items": {"type": "string"}},
    },
    "required": ["behaviour", "opening", "claims", "next_step", "reason_codes"],
    "additionalProperties": False,
}


def _label(src: str) -> str:
    if src == "ACCOUNT":
        return "your account"
    return src.split()[0]       # "POL-FEE-007 all" -> "POL-FEE-007"


def render(out: ModelOutput, sr: Optional[ServiceRequestRef] = None) -> str:
    parts = [out.opening.strip()]
    for c in out.claims:
        labels = ", ".join(dict.fromkeys(_label(s) for s in c.sources))
        parts.append(f"{c.text.strip()} [{labels}]")
    if sr:
        parts.append(f"I've raised request {sr.request_id} with our {sr.queue} team; they aim to respond within {sr.sla_text}.")
    if out.next_step.strip():
        parts.append(out.next_step.strip())
    return " ".join(p for p in parts if p)
