"""Hybrid (keyword BM25 + vector) index with entitlement filtering.

Local stand-in for Elasticsearch/OpenSearch. The embedder is a deterministic
hashing embedder so everything runs offline; swap in a real embedding model
(via the gateway) for production quality.
"""
from __future__ import annotations

import hashlib
import math
import re
import threading
from dataclasses import dataclass

import numpy as np

_TOKEN = re.compile(r"[a-z0-9][a-z0-9_\-]*")


def tokenize(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


class HashingEmbedder:
    def __init__(self, dim: int = 512):
        self.dim = dim

    def embed(self, text: str) -> np.ndarray:
        vec = np.zeros(self.dim)
        toks = tokenize(text)
        feats = toks + [f"{a} {b}" for a, b in zip(toks, toks[1:])]
        for feat in feats:
            h = int(hashlib.sha1(feat.encode()).hexdigest(), 16)
            vec[h % self.dim] += 1.0 if (h >> 20) & 1 else -1.0
        norm = np.linalg.norm(vec)
        return vec / norm if norm else vec


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    version: str
    text: str
    metadata: dict


class HybridIndex:
    def __init__(self, embedder=None, k1: float = 1.5, b: float = 0.75):
        self.embedder = embedder or HashingEmbedder()
        self.chunks: dict[str, Chunk] = {}
        self.vectors: dict[str, np.ndarray] = {}
        self.k1, self.b = k1, b
        self._lock = threading.Lock()

    def upsert_document(self, doc_id: str, chunks: list[Chunk]) -> None:
        with self._lock:
            self._delete(doc_id)
            for ch in chunks:
                self.chunks[ch.chunk_id] = ch
                self.vectors[ch.chunk_id] = self.embedder.embed(ch.text)

    def delete_document(self, doc_id: str) -> None:
        with self._lock:
            self._delete(doc_id)

    def _delete(self, doc_id: str) -> None:
        for cid in [c for c, ch in self.chunks.items() if ch.doc_id == doc_id]:
            del self.chunks[cid], self.vectors[cid]

    def search(self, query: str, groups: list[str], k: int = 4) -> list[dict]:
        with self._lock:
            # Entitlement filter is applied BEFORE scoring: unauthorised text never reaches a prompt.
            visible = [ch for ch in self.chunks.values()
                       if set(ch.metadata.get("allowed_groups", [])) & set(groups)]
            if not visible:
                return []
            q_toks = tokenize(query)
            docs = [tokenize(ch.text) for ch in visible]
            avgdl = sum(map(len, docs)) / len(docs)
            n = len(docs)
            bm25 = []
            for toks in docs:
                score = 0.0
                for term in set(q_toks):
                    tf = toks.count(term)
                    if not tf:
                        continue
                    df = sum(1 for d in docs if term in d)
                    idf = math.log(1 + (n - df + 0.5) / (df + 0.5))
                    score += idf * tf * (self.k1 + 1) / (tf + self.k1 * (1 - self.b + self.b * len(toks) / avgdl))
                bm25.append(score)
            top = max(bm25) or 1.0
            qv = self.embedder.embed(query)
            results = []
            for ch, kw in zip(visible, bm25):
                vec = float(np.dot(qv, self.vectors[ch.chunk_id]))
                score = 0.5 * (kw / top) + 0.5 * max(vec, 0.0)
                results.append({"chunk_id": ch.chunk_id, "doc_id": ch.doc_id, "version": ch.version,
                                "text": ch.text, "score": round(score, 4),
                                "classification": ch.metadata.get("classification")})
            results.sort(key=lambda r: r["score"], reverse=True)
            best = results[0]["score"] if results else 0
            # Keep only passages close to the best match, so unrelated chunks don't reach the prompt.
            return [r for r in results[:k] if r["score"] > 0.05 and r["score"] >= 0.6 * best]
