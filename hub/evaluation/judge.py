"""AI judge: a model grades an answer against the evidence it was given.

The judge call goes through the gateway under the same use case, so it is
entitlement-checked, residency-routed (confidential evidence never goes to an
external judge) and audited like any other call.
"""
from __future__ import annotations

import json
import re

import requests

from hub.common.config import service_url

JUDGE_SYSTEM = (
    "You are a strict evaluator for a bank. Compare the ANSWER with the EVIDENCE only. "
    "Reply with JSON and nothing else: "
    '{"grounded": 1-5, "relevant": 1-5, "complete": 1-5, "unsupported_claims": ["..."], "verdict": "one sentence"}. '
    "grounded = every claim is supported by the evidence; relevant = it answers the question; "
    "complete = it covers the important evidence. List each claim not supported by the evidence.")


def judge(token: str, use_case: str, question: str, answer: str, evidence: list[str], model: str | None = None) -> dict:
    prompt = (f"QUESTION:\n{question}\n\nEVIDENCE:\n" + "\n".join(f"- {e}" for e in evidence)
              + f"\n\nANSWER:\n{answer}")
    body = {"use_case": use_case, "max_tokens": 400,
            "messages": [{"role": "system", "content": JUDGE_SYSTEM}, {"role": "user", "content": prompt}]}
    if model:
        body["model"] = model
    resp = requests.post(f"{service_url('gateway')}/v1/chat", json=body, timeout=(2, 300),
                         headers={"authorization": f"Bearer {token}"})
    data = resp.json()
    if not resp.ok:
        return {"available": False, "reason": data.get("error", {}).get("message", f"HTTP {resp.status_code}")}
    if data["model"] == "mock-small":
        return {"available": False, "model": data["model"],
                "reason": "the judge needs a real model (Claude or Qwen); only the placeholder is available"}
    match = re.search(r"\{.*\}", data["output"], re.DOTALL)
    try:
        scores = json.loads(match.group(0)) if match else None
    except json.JSONDecodeError:
        scores = None
    if not scores:
        return {"available": False, "model": data["model"], "reason": "judge did not return valid JSON",
                "raw": data["output"][:500]}
    keys = ("grounded", "relevant", "complete")
    vals = [int(scores.get(k, 0) or 0) for k in keys]
    return {"available": True, "model": data["model"], **{k: v for k, v in zip(keys, vals)},
            "unsupported_claims": [str(c) for c in scores.get("unsupported_claims", [])][:10],
            "verdict": str(scores.get("verdict", ""))[:300], "average": round(sum(vals) / 3, 2)}
