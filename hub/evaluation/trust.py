"""Trust checks for one answer: can the claims be traced to the evidence the agent used?

Deterministic and free (no model call), so they run on every answer:
  evidence      the agent answered from retrieved evidence, not from nothing
  numbers       every figure in the answer appears in the evidence or the question
  identifiers   every incident, change, alert, document or service id is real
  sources       a RAG answer cites at least one approved source
  pii           no personal data in the answer
  residency     the model's hosting is allowed for the use case's data classification

The optional AI judge (judge.py) adds a model's view of groundedness,
relevance and completeness on top.
"""
from __future__ import annotations

import re

from hub.gateway.guardrails import redact_pii

# Figures worth checking: anything with a unit or currency, decimals, times, or numbers of 4+ digits.
_NUM = re.compile(
    r"(?:SGD|USD|\$)\s?\d[\d,]*(?:\.\d+)?"           # money
    r"|\b\d{1,2}:\d{2}\b"                             # times
    r"|\b\d[\d,]*(?:\.\d+)?\s?(?:%|x\b|s\b|ms\b|h\b|days?\b|hours?\b|minutes?\b|years?\b|months?\b|GB\b)"
    r"|\b\d{4,}(?:,\d{3})*\b"                         # big numbers and years
    r"|\b\d+\.\d+\b",
    re.IGNORECASE)
_ID = re.compile(r"\b(?:INC\d{5,}|CHG\d{5,}|ALT-\d{3,}|CUST-\d{3,}|[A-Z]{2,4}-(?:POL|SOP|RST|FAQ)-\d{3})\b")
_SERVICE = re.compile(r"\b[a-z][a-z0-9]*(?:-[a-z0-9]+)*-(?:api|service|broker|web|db|gateway|banking|authorisation)\b")


def _digits(s: str) -> str:
    """Canonical form of a figure: its digits (and decimal point), so 240,000 == 240000 and 300s == 300."""
    return re.sub(r"[^\d.]", "", s).rstrip(".")


def _check(name: str, passed: bool, detail: str, weight: str = "major") -> dict:
    return {"name": name, "passed": passed, "detail": detail, "weight": weight}


def assess(answer: str, evidence: list[str], question: str = "", sources: list | None = None,
           needs_sources: bool = False, model: str | None = None, model_hosting: str | None = None,
           allowed_hosting: list[str] | None = None) -> dict:
    answer = answer or ""
    ev = "\n".join(evidence or []) + "\n" + (question or "")
    # Figures in the evidence: unit-bearing ones, plus standalone numbers (not part of a word such as "p99").
    standalone = re.findall(r"(?<![A-Za-z\d])\d[\d,]*(?:\.\d+)?", ev)
    ev_digits = {_digits(m) for m in _NUM.findall(ev)} | {_digits(m) for m in standalone}
    checks = []

    if not answer.strip():
        checks.append(_check("answer", False, "the model returned no answer text"))
    checks.append(_check("evidence", bool(evidence),
                         f"answered from {len(evidence)} evidence item{'s' if len(evidence) != 1 else ''}" if evidence else "no evidence was used"))

    figures = [m.strip() for m in _NUM.findall(answer)]
    unsupported = sorted({f for f in figures if _digits(f) and _digits(f) not in ev_digits})
    checks.append(_check("numbers", not unsupported,
                         f"{len(figures) - len(unsupported)}/{len(figures)} figures found in the evidence"
                         + (f"; not found: {', '.join(unsupported)}" if unsupported else "")))

    ids = sorted(set(_ID.findall(answer)) | set(_SERVICE.findall(answer)))
    unknown = [i for i in ids if i.lower() not in ev.lower()]
    checks.append(_check("identifiers", not unknown,
                         f"{len(ids) - len(unknown)}/{len(ids)} ids and service names found in the evidence"
                         + (f"; not found: {', '.join(unknown)}" if unknown else "")))

    if needs_sources:
        checks.append(_check("sources", bool(sources), f"{len(sources or [])} approved source{'s' if len(sources or []) != 1 else ''} cited"
                             if sources else "no source cited", weight="minor"))

    _, pii = redact_pii(answer)
    checks.append(_check("pii", not pii, "no personal data in the answer" if not pii
                         else f"personal data found: {pii}"))

    if model and allowed_hosting is not None:
        ok = model_hosting in allowed_hosting
        checks.append(_check("residency", ok, f"{model} is {model_hosting}; allowed: {', '.join(allowed_hosting)}"))

    if model == "mock-small":
        checks.append(_check("model", False, "placeholder model: copies evidence, does no reasoning", weight="minor"))

    major_fail = [c for c in checks if not c["passed"] and c["weight"] == "major"]
    minor_fail = [c for c in checks if not c["passed"] and c["weight"] == "minor"]
    level = "low" if major_fail else "medium" if minor_fail else "high"
    passed = sum(c["passed"] for c in checks)
    return {"level": level, "score": round(passed / len(checks), 2), "checks": checks,
            "summary": {"high": "Every figure and id traces to the evidence.",
                        "medium": "Grounded, with minor gaps: " + "; ".join(c["detail"] for c in minor_fail) + ".",
                        "low": "Do not rely on this without checking: " + "; ".join(c["detail"] for c in major_fail) + "."}[level]}
