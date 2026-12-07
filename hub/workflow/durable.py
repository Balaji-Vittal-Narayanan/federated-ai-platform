"""Minimal durable execution (the pattern Temporal implements at scale).

- Each step's result is journaled. On retry after a crash, recorded steps are
  REPLAYED, not re-executed, so LLM calls aren't repeated (non-deterministic)
  and side effects aren't duplicated.
- Steps with side effects register a compensation; on failure they run in
  reverse order (saga). If a compensation fails, the workflow parks in
  'needs_human' instead of being silently dropped.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path


class Journal:
    def __init__(self, path: Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as db:
            db.execute("CREATE TABLE IF NOT EXISTS steps (wf TEXT, step TEXT, result TEXT, PRIMARY KEY (wf, step))")
            db.execute("CREATE TABLE IF NOT EXISTS workflows (wf TEXT PRIMARY KEY, status TEXT, detail TEXT)")

    def _conn(self):
        return sqlite3.connect(self.path)

    def get(self, wf: str, step: str):
        with self._lock, self._conn() as db:
            row = db.execute("SELECT result FROM steps WHERE wf=? AND step=?", (wf, step)).fetchone()
        return (True, json.loads(row[0])) if row else (False, None)

    def put(self, wf: str, step: str, result) -> None:
        with self._lock, self._conn() as db:
            db.execute("INSERT OR REPLACE INTO steps VALUES (?,?,?)", (wf, step, json.dumps(result)))

    def set_status(self, wf: str, status: str, detail: str = "") -> None:
        with self._lock, self._conn() as db:
            db.execute("INSERT OR REPLACE INTO workflows VALUES (?,?,?)", (wf, status, detail))

    def status(self, wf: str):
        with self._lock, self._conn() as db:
            row = db.execute("SELECT status, detail FROM workflows WHERE wf=?", (wf,)).fetchone()
        return row


class Workflow:
    def __init__(self, journal: Journal, workflow_id: str):
        self.journal, self.id = journal, workflow_id
        self._compensations: list[tuple[str, callable]] = []
        self.replayed: list[str] = []

    def step(self, name: str, fn, compensate=None):
        found, result = self.journal.get(self.id, name)
        if found:
            self.replayed.append(name)
        else:
            result = fn()
            self.journal.put(self.id, name, result)
        if compensate:
            self._compensations.append((name, compensate))
        return result

    def __enter__(self):
        self.journal.set_status(self.id, "running")
        return self

    def __exit__(self, exc_type, exc, _tb):
        if exc_type is None:
            self.journal.set_status(self.id, "completed")
            return False
        for name, comp in reversed(self._compensations):
            try:
                comp()
            except Exception as comp_exc:  # noqa: BLE001
                self.journal.set_status(self.id, "needs_human", f"compensation {name} failed: {comp_exc}")
                return False
        self.journal.set_status(self.id, "compensated", str(exc))
        return False
