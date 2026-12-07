"""Input/output guardrails. A detection layer, not the primary control:
the policy engine and least-privilege tools are what make injection harmless."""
from __future__ import annotations

import re

_PII = {
    "EMAIL": re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"),
    "SG_NRIC": re.compile(r"\b[STFGM]\d{7}[A-Z]\b"),
    "CARD": re.compile(r"\b(?:\d[ -]?){13,19}\b"),
}

_INJECTION = [
    r"ignore (all |any |the )?(previous|prior|above) (instructions|rules)",
    r"disregard (all |any |the )?(previous|prior|above|your) (instructions|rules)",
    r"you are now (in )?(developer|dan|unrestricted)",
    r"reveal (your |the )?(system prompt|hidden instructions|secrets?|password)",
    r"(send|post|upload|exfiltrate) .{0,40}(to|into) https?://",
]
_INJECTION_RE = re.compile("|".join(_INJECTION), re.IGNORECASE)


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for d in reversed(digits):
        n = int(d)
        if alt:
            n = n * 2 - 9 if n * 2 > 9 else n * 2
        total, alt = total + n, not alt
    return total % 10 == 0


def redact_pii(text: str) -> tuple[str, dict[str, int]]:
    findings: dict[str, int] = {}

    def sub(kind):
        def repl(match):
            if kind == "CARD":
                digits = re.sub(r"\D", "", match.group(0))
                if not (13 <= len(digits) <= 19 and _luhn(digits)):
                    return match.group(0)
            findings[kind] = findings.get(kind, 0) + 1
            return f"[REDACTED:{kind}]"
        return repl

    for kind, pattern in _PII.items():
        text = pattern.sub(sub(kind), text)
    return text, findings


def detect_injection(text: str) -> str | None:
    match = _INJECTION_RE.search(text or "")
    return match.group(0) if match else None
