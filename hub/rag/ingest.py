"""Ingestion pipeline: extract -> clean (redact PII) -> chunk -> tag -> quarantine check -> index.

Change detection by content hash: unchanged docs are skipped, removed docs are
deleted from the index (a withdrawn policy must stop answering questions).
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path

import yaml

from hub.gateway.guardrails import detect_injection, redact_pii
from hub.rag.index import Chunk, HybridIndex

REQUIRED_META = ("doc_id", "version", "owner", "classification", "allowed_groups")


def parse_document(text: str) -> tuple[dict, str]:
    if text.startswith("---"):
        _, front, body = text.split("---", 2)
        return yaml.safe_load(front) or {}, body.strip()
    return {}, text.strip()


def chunk_text(body: str, max_words: int = 120, overlap: int = 20) -> list[str]:
    """Split on markdown headings, then into overlapping word windows; keep the heading on each chunk."""
    sections, heading, buf = [], "", []
    for line in body.splitlines():
        if re.match(r"^#{1,6}\s", line):
            if buf:
                sections.append((heading, " ".join(buf)))
            heading, buf = line.lstrip("#").strip(), []
        elif line.strip():
            buf.append(line.strip())
    if buf:
        sections.append((heading, " ".join(buf)))
    chunks = []
    for head, text in sections:
        words = text.split()
        step = max(max_words - overlap, 1)
        for start in range(0, max(len(words), 1), step):
            piece = " ".join(words[start:start + max_words])
            if piece:
                chunks.append(f"{head}: {piece}" if head else piece)
            if start + max_words >= len(words):
                break
    return chunks


class Ingestor:
    def __init__(self, index: HybridIndex):
        self.index = index
        self.seen: dict[str, str] = {}   # doc_id -> content hash

    def run(self, source_dir: Path) -> dict:
        report = {"added": [], "updated": [], "unchanged": [], "deleted": [], "quarantined": [], "errors": []}
        current = set()
        for path in sorted(Path(source_dir).glob("*.md")):
            raw = path.read_text(encoding="utf-8")
            meta, body = parse_document(raw)
            missing = [k for k in REQUIRED_META if k not in meta]
            if missing:
                report["errors"].append({"file": path.name, "missing_metadata": missing})
                continue
            doc_id = meta["doc_id"]
            current.add(doc_id)
            digest = hashlib.sha256(raw.encode()).hexdigest()
            if self.seen.get(doc_id) == digest:
                report["unchanged"].append(doc_id)
                continue
            body, pii = redact_pii(body)
            pieces = chunk_text(body)
            flagged = [p for p in pieces if detect_injection(p)]
            if flagged:
                # Untrusted content with embedded instructions is kept out of the index for review.
                self.index.delete_document(doc_id)
                self.seen[doc_id] = digest
                report["quarantined"].append({"doc_id": doc_id, "reason": "possible prompt injection"})
                continue
            tags = {k: meta[k] for k in ("owner", "classification", "allowed_groups")}
            tags["pii_redacted"] = pii
            chunks = [Chunk(f"{doc_id}#{i}", doc_id, str(meta["version"]), p, tags) for i, p in enumerate(pieces)]
            self.index.upsert_document(doc_id, chunks)
            report["updated" if doc_id in self.seen else "added"].append(doc_id)
            self.seen[doc_id] = digest
        for doc_id in set(self.seen) - current:
            self.index.delete_document(doc_id)
            del self.seen[doc_id]
            report["deleted"].append(doc_id)
        return report
