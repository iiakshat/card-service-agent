"""Hybrid retrieval: BM25 for exact terms, LSA vectors for loose paraphrase,
fused with reciprocal rank fusion.

Why LSA and not a proper embedding model: no extra API key, no 1GB torch
install, and on ~25 chunks it is honestly fine. The Embedder interface is the
seam to swap in a real model (voyage, bge, etc.) once the corpus is big enough
for it to matter. See NOTES.md "Scale".
"""
from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

import numpy as np

from .corpus import Chunk, Corpus

_STOP = set("""
a an the and or of to in on for is are was were be been it its this that with as at by from
i me my we our you your can could would should will do does did have has had please want
like get got what why how when which who there their them they he she his her if not no
about into than then so just also any all some more most only own same such very card
""".split())

# A handful of domain synonyms. Small on purpose: every entry here is a claim
# about how customers talk, and each one should come from a real miss.
_SYNONYMS = {
    "abroad": ["foreign", "currency"],
    "overseas": ["foreign", "currency"],
    "international": ["foreign", "currency"],
    "singapore": ["foreign", "currency"],
    "dubai": ["foreign", "currency"],
    "usd": ["foreign", "currency"],
    "markup": ["foreign", "currency", "markup"],
    "lost": ["block", "replacement"],
    "stolen": ["block", "replacement"],
    "fraud": ["dispute", "transaction"],
    "never": ["dispute", "transaction"],
    "apr": ["revolve", "rate", "interest"],
    "interest": ["revolve", "rate"],
    "higher": ["increase"],
    "raise": ["increase"],
    "cibil": ["score", "bureau"],
}


def tokenize(text: str) -> list[str]:
    toks = re.findall(r"[a-z0-9]+", text.lower())
    out = []
    for t in toks:
        if t in _STOP or len(t) < 2:
            continue
        # crude stemming, good enough for policy English
        for suf in ("ing", "ed", "es", "s"):
            if t.endswith(suf) and len(t) - len(suf) >= 4:
                t = t[: -len(suf)]
                break
        out.append(t)
    return out


def expand(tokens: list[str]) -> list[str]:
    extra = [s for t in tokens for s in _SYNONYMS.get(t, [])]
    return tokens + tokenize(" ".join(extra))


class BM25:
    def __init__(self, docs: list[list[str]], k1: float = 1.5, b: float = 0.75):
        self.docs, self.k1, self.b = docs, k1, b
        self.N = len(docs)
        self.avgdl = sum(map(len, docs)) / max(self.N, 1)
        self.tf = [Counter(d) for d in docs]
        df = Counter(t for d in docs for t in set(d))
        self.idf = {t: math.log(1 + (self.N - n + 0.5) / (n + 0.5)) for t, n in df.items()}

    def scores(self, query: list[str]) -> np.ndarray:
        out = np.zeros(self.N)
        for i, tf in enumerate(self.tf):
            dl = len(self.docs[i])
            for t in set(query):
                if t not in tf:
                    continue
                f = tf[t]
                out[i] += self.idf[t] * f * (self.k1 + 1) / (f + self.k1 * (1 - self.b + self.b * dl / self.avgdl))
        return out


class LSAEmbedder:
    """TF-IDF -> truncated SVD. Deterministic, offline, tiny."""

    def __init__(self, docs: list[list[str]], dims: int = 16):
        self.vocab = {t: i for i, t in enumerate(sorted({t for d in docs for t in d}))}
        df = Counter(t for d in docs for t in set(d))
        self.idf = np.array([math.log((1 + len(docs)) / (1 + df[t])) + 1 for t in sorted(self.vocab)])
        X = np.stack([self._tfidf(d) for d in docs])
        U, S, Vt = np.linalg.svd(X, full_matrices=False)
        k = min(dims, len(S))
        self.Vt = Vt[:k]
        self.doc_vecs = self._norm(X @ self.Vt.T)

    def _tfidf(self, toks: list[str]) -> np.ndarray:
        v = np.zeros(len(self.vocab))
        for t, n in Counter(toks).items():
            if t in self.vocab:
                v[self.vocab[t]] = n
        return v * self.idf

    @staticmethod
    def _norm(m: np.ndarray) -> np.ndarray:
        n = np.linalg.norm(m, axis=-1, keepdims=True)
        return m / np.where(n == 0, 1, n)

    def similarities(self, query: list[str]) -> np.ndarray:
        q = self._norm(self._tfidf(query) @ self.Vt.T)
        return self.doc_vecs @ q


@dataclass
class Hit:
    chunk: Chunk
    score: float        # fused RRF score
    bm25: float
    dense: float


@dataclass
class RetrievalResult:
    hits: list[Hit]
    confident: bool     # False = treat as "corpus doesn't cover this"
    why: str


class HybridRetriever:
    # Thresholds picked by looking at the seed questions. LSA on a tiny vocab is
    # generous: "cashback on fuel" scored dense 0.60 because "offer" matched
    # "outbound credit offers" in the KYC doc. So dense alone is not allowed to
    # vouch for a query; it needs at least some keyword evidence too.
    # These WILL need re-tuning when the corpus changes. Known weak spot.
    MIN_BM25 = 2.5
    MIN_DENSE = 0.70
    MIN_BM25_WITH_DENSE = 1.0

    def __init__(self, corpus: Corpus):
        self.corpus = corpus
        self.chunks = corpus.chunks
        # index title + text so "Fees and Charges" helps match "fee"
        docs = [tokenize(c.title + " " + c.text) for c in self.chunks]
        self.bm25 = BM25(docs)
        self.dense = LSAEmbedder(docs)

    def search(self, query: str, k: int = 4, rrf_k: int = 60) -> RetrievalResult:
        q = expand(tokenize(query))
        if not q:
            return RetrievalResult([], False, "query has no searchable terms")
        b = self.bm25.scores(q)
        d = self.dense.similarities(q)
        rank_b = {i: r for r, i in enumerate(np.argsort(-b))}
        rank_d = {i: r for r, i in enumerate(np.argsort(-d))}
        fused = {i: 1 / (rrf_k + rank_b[i]) + 1 / (rrf_k + rank_d[i]) for i in range(len(self.chunks))}
        order = sorted(fused, key=fused.get, reverse=True)[:k]
        hits = [Hit(self.chunks[i], fused[i], float(b[i]), float(d[i])) for i in order if b[i] > 0 or d[i] > 0.2]

        best_b, best_d = float(b.max()), float(d.max())
        confident = best_b >= self.MIN_BM25 or (best_d >= self.MIN_DENSE and best_b >= self.MIN_BM25_WITH_DENSE)
        why = f"best_bm25={best_b:.2f} best_dense={best_d:.2f}"
        return RetrievalResult(hits, confident, why)
