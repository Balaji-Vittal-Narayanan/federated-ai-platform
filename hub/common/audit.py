"""Tamper-evident audit log.

Each record stores the hash of the previous record, so editing or deleting any
line breaks the chain and verify() reports where. Production: ship to a
write-once store (e.g. S3 Object Lock, Azure immutable blob) and your SIEM.
"""
from __future__ import annotations

import hashlib
import json
import threading
import time
from pathlib import Path

GENESIS = "0" * 64


def _digest(record: dict) -> str:
    body = {k: v for k, v in record.items() if k != "hash"}
    return hashlib.sha256(json.dumps(body, sort_keys=True).encode()).hexdigest()


class AuditLog:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._seq, self._last = 0, GENESIS
        for rec in self.records():
            self._seq, self._last = rec["seq"], rec["hash"]

    def records(self) -> list[dict]:
        if not self.path.exists():
            return []
        with open(self.path, encoding="utf-8") as fh:
            return [json.loads(line) for line in fh if line.strip()]

    def append(self, event: dict) -> dict:
        with self._lock:
            self._seq += 1
            record = {"seq": self._seq, "ts": time.time(), "prev_hash": self._last, **event}
            record["hash"] = _digest(record)
            with open(self.path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, sort_keys=True) + "\n")
            self._last = record["hash"]
            return record

    def verify(self) -> tuple[bool, int | None]:
        prev = GENESIS
        for rec in self.records():
            if rec.get("prev_hash") != prev or _digest(rec) != rec.get("hash"):
                return False, rec.get("seq")
            prev = rec["hash"]
        return True, None
