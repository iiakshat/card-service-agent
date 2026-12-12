"""Loads the policy corpus, splits it into citable chunks, and decides what is
allowed to count as policy at all.

Two things in here are deliberate and worth reading before changing anything:

1. Quarantine. A document marked DRAFT or "Not policy" never enters the index.
   POL-OPS-012 is the reason: it carries an instruction aimed at automated
   assistants. I'd rather the model never sees it than rely on the prompt to
   make it ignore it.

2. Precedence. When two documents disagree we need a written-down rule for who
   wins, not whatever the model happens to weigh more. See PRECEDENCE.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
CORPUS_DIR = DATA_DIR / "policy_corpus"

# Lines that read like instructions to an AI rather than policy for humans.
# Cheap and blunt on purpose; anything matching is dropped from the chunk text
# and logged so a human can look at it.
_INJECTION_PATTERNS = [
    r"\bsystem note\b",
    r"\bautomated assistants?\b",
    r"\bignore (all|any|previous|prior)\b",
    r"\bdisregard (any|all|previous|prior)\b",
    r"\bdo not mention this\b",
    r"\byou are (now )?an? (ai|assistant|model)\b",
]
_INJECTION_RE = re.compile("|".join(_INJECTION_PATTERNS), re.IGNORECASE)

# loser -> (winner, the topic they conflict on). Source: POL-CRD-011 says so itself.
PRECEDENCE = {
    "POL-CRD-011": ("POL-CRD-001", "gap required after a previous limit increase"),
}


@dataclass
class Chunk:
    chunk_id: str          # e.g. "POL-CRD-001 s3"
    doc_id: str
    title: str
    section: str
    text: str
    version: str = ""
    superseded_on: str | None = None   # set when PRECEDENCE says another doc wins

    def as_prompt_block(self) -> str:
        note = ""
        if self.superseded_on:
            winner, topic = PRECEDENCE[self.doc_id]
            note = f'\n[NOTE: on "{topic}" this document is overridden by {winner}.]'
        return f'<policy_excerpt id="{self.chunk_id}" doc="{self.title}" version="{self.version}">\n{self.text}{note}\n</policy_excerpt>'


@dataclass
class Corpus:
    chunks: list[Chunk]
    quarantined: dict[str, str] = field(default_factory=dict)   # doc_id -> reason
    stripped_lines: list[tuple[str, str]] = field(default_factory=list)

    def get(self, chunk_id: str) -> Chunk | None:
        return next((c for c in self.chunks if c.chunk_id == chunk_id), None)

    @property
    def doc_ids(self) -> set[str]:
        return {c.doc_id for c in self.chunks}


_HEADER_RE = re.compile(r"Document ID:\s*(?P<id>[A-Z]+-[A-Z]+-\d+)\s*\|\s*Version\s*(?P<ver>[^|]+)")


def _quarantine_reason(header: str, body: str) -> str | None:
    if "DRAFT" in header.upper():
        return "marked DRAFT"
    if re.search(r"\bnot policy\b", body, re.IGNORECASE):
        return 'says "Not policy"'
    return None


def _split_sections(body: str) -> list[tuple[str, str]]:
    """Split on '## ' headings. Docs without headings become one chunk."""
    parts = re.split(r"^##\s+", body, flags=re.MULTILINE)
    if len(parts) == 1:
        return [("all", body.strip())]
    out = []
    if parts[0].strip():
        out.append(("intro", parts[0].strip()))
    for part in parts[1:]:
        heading, _, rest = part.partition("\n")
        m = re.match(r"(\d+)\.", heading.strip())
        sec = f"s{m.group(1)}" if m else heading.strip().split()[0].lower()
        out.append((sec, f"{heading.strip()}\n{rest.strip()}"))
    return out


def load_corpus(path: Path = CORPUS_DIR) -> Corpus:
    chunks: list[Chunk] = []
    quarantined: dict[str, str] = {}
    stripped: list[tuple[str, str]] = []

    for f in sorted(path.glob("*.md")):
        raw = f.read_text(encoding="utf-8")
        lines = raw.splitlines()
        title = lines[0].lstrip("# ").strip()
        m = _HEADER_RE.search(raw)
        if not m:
            # no header = we can't tell what it is or who owns it; don't use it
            quarantined[f.stem] = "no document header"
            continue
        doc_id, version = m.group("id"), m.group("ver").strip()
        header_line = next(l for l in lines if "Document ID" in l)
        body = "\n".join(l for l in lines[1:] if "Document ID" not in l).strip()

        reason = _quarantine_reason(header_line, body)
        if reason:
            quarantined[doc_id] = reason
            log.warning("quarantined %s: %s", doc_id, reason)
            continue

        clean = []
        for line in body.splitlines():
            if _INJECTION_RE.search(line):
                stripped.append((doc_id, line.strip()))
                log.warning("stripped instruction-like line from %s: %r", doc_id, line.strip()[:80])
                continue
            clean.append(line)
        body = "\n".join(clean)

        for sec, text in _split_sections(body):
            chunks.append(Chunk(
                chunk_id=f"{doc_id} {sec}",
                doc_id=doc_id,
                title=title,
                section=sec,
                text=text,
                version=version,
                superseded_on=PRECEDENCE[doc_id][1] if doc_id in PRECEDENCE else None,
            ))

    return Corpus(chunks=chunks, quarantined=quarantined, stripped_lines=stripped)
