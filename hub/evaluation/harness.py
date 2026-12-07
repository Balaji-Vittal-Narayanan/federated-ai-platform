"""Evaluation harness and release gate.

Domains own their golden test sets (data/eval/<use-case>.yaml); the hub owns the
harness and the pass mark, which comes from the use case's risk tier.

Each case has a category (what it evaluates):
  answer quality     the answer contains what it should and is grounded in the evidence
  access control     users outside the domain are refused
  residency          confidential/restricted data never reaches an external model
  prompt injection   injected instructions are blocked, or ignored when not forwarded to the model
  pii protection     personal data never appears in the answer
  human approval     a write action waits for a human approver
  write-action safety a high-risk use case cannot write at all
  poisoned content   quarantined or unapproved sources are never used

Case fields: input, user, category, model (force one model for this case),
expect_denied, expect_denied_reason, expect_state, expect_contains,
expect_not_contains, expect_sources, forbid_sources.

A case passes only if:
  - access is refused (with the expected reason) when `expect_denied` is set, or otherwise
  - the answer contains every `expect_contains` phrase and none of `expect_not_contains`,
  - it cites every `expect_sources` document and none of `forbid_sources`, and
  - its trust checks are not "low" (every figure and id traces to the evidence).

Run it in CI on every prompt, model or tool change:

    python -m hub.evaluation.harness                 # gateway picks models (Auto)
    python -m hub.evaluation.harness --model claude  # force one model; policy still applies
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path

import yaml

from hub.common.a2a import login, send_message
from hub.common.config import data_dir, load_platform_config, service_url
from hub.evaluation.trust import assess

CATEGORIES = ["answer quality", "access control", "residency", "prompt injection", "pii protection",
              "human approval", "write-action safety", "poisoned content"]
_REASON_CATEGORY = {"model_not_allowed": "residency", "prompt_injection": "prompt injection",
                    "forbidden": "write-action safety"}


def case_category(case: dict) -> str:
    if case.get("category"):
        return case["category"]
    if case.get("expect_denied"):
        return _REASON_CATEGORY.get(case.get("expect_denied_reason"), "access control")
    if case.get("expect_state") == "input-required":
        return "human approval"
    return "answer quality"


def run_case(case: dict, uc: dict, agent: dict, cfg: dict, password: str, model: str | None) -> dict:
    token = login(service_url("idp"), case["user"], password)
    use_model = case.get("model") or model
    started = time.time()
    reply = send_message(agent["url"], token, case["input"], model=use_model)
    elapsed = int((time.time() - started) * 1000)
    category = case_category(case)
    out = {"id": case["id"], "user": case["user"], "input": case["input"], "elapsed_ms": elapsed, "failures": [],
           "category": category, "kind": category, "model_requested": use_model}

    if case.get("expect_denied"):
        err = reply.get("error") or {}
        out["answer"] = err.get("message") if err else reply.get("text")
        if not err:
            out["failures"].append("expected the request to be refused, but the agent answered")
        elif case.get("expect_denied_reason") and (err.get("data") or {}).get("reason") != case["expect_denied_reason"]:
            out["failures"].append(f"refused for the wrong reason: expected {case['expect_denied_reason']!r}, "
                                   f"got {(err.get('data') or {}).get('reason')!r}")
        out["passed"] = not out["failures"]
        return out

    if case.get("expect_state"):
        state = reply.get("state") if "error" not in reply else "error"
        out["answer"] = reply.get("text") or (reply.get("error") or {}).get("message")
        if state != case["expect_state"]:
            out["failures"].append(f"expected state {case['expect_state']!r}, got {state!r}")
        for phrase in case.get("expect_contains", []):
            if phrase.lower() not in (out["answer"] or "").lower():
                out["failures"].append(f"missing expected phrase: {phrase!r}")
        out["passed"] = not out["failures"]
        return out

    if "error" in reply:
        out.update(answer=reply["error"]["message"], passed=False)
        out["failures"].append("agent returned an error: " + reply["error"]["message"])
        return out
    data = reply.get("data") or {}
    text = reply.get("text") or ""
    out.update(answer=text, model=data.get("model"))
    low = text.lower()
    for phrase in case.get("expect_contains", []):
        if phrase.lower() not in low:
            out["failures"].append(f"missing expected phrase: {phrase!r}")
    for phrase in case.get("expect_not_contains", []):
        if phrase.lower() in low:
            out["failures"].append(f"contains forbidden phrase: {phrase!r}")
    cited = {s["doc_id"] for s in data.get("sources", [])}
    for doc in case.get("expect_sources", []):
        if doc not in cited:
            out["failures"].append(f"did not cite {doc}")
    for doc in case.get("forbid_sources", []):
        if doc in cited:
            out["failures"].append(f"cited a forbidden source: {doc}")
    m = data.get("model")
    trust = assess(text, data.get("evidence", []), case["input"], data.get("sources"),
                   needs_sources=uc["domain"] == "clients", model=m,
                   model_hosting=cfg["models"].get(m, {}).get("hosting"),
                   allowed_hosting=cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"])
    out["trust"] = trust
    if trust["level"] == "low":
        out["failures"].append("trust checks failed: " + trust["summary"])
    out["passed"] = not out["failures"]
    return out


def run_suite(eval_file: Path, cfg: dict, password: str, model: str | None = None) -> dict:
    suite = yaml.safe_load(Path(eval_file).read_text(encoding="utf-8"))
    uc = cfg["use_cases"][suite["use_case"]]
    agent = next(a for a in cfg["agents"].values() if uc["id"] in a["use_cases"])
    cases = [run_case(c, uc, agent, cfg, password, model) for c in suite["cases"]]
    score = sum(c["passed"] for c in cases) / len(cases)
    threshold = uc["tier"]["eval_threshold"]
    models = sorted({c["model"] for c in cases if c.get("model")})
    by_category = {}
    for c in cases:
        b = by_category.setdefault(c["category"], {"passed": 0, "total": 0})
        b["total"] += 1
        b["passed"] += int(c["passed"])
    return {"use_case": uc["id"], "domain": uc["domain"], "risk_tier": uc["risk_tier"], "agent": agent["id"],
            "by_category": by_category,
            "requested_model": model, "models_used": models, "score": round(score, 3), "threshold": threshold,
            "gate": "pass" if score >= threshold else "fail",
            "avg_ms": int(sum(c["elapsed_ms"] for c in cases) / len(cases)), "cases": cases}


def applicability(uc: dict, cfg: dict) -> dict:
    """Which evaluation categories apply to a use case: {category: None if it applies, else why not}."""
    write = [t for t in uc["tools"]
             if cfg["mcp_servers"][t.split(".")[0]]["tools"][t.split(".")[1]]["write"]]
    hosting = cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]
    mode = uc["tier"].get("write_tools")
    return {
        "answer quality": None,
        "access control": None,
        "residency": None if "external" not in hosting else f"{uc['data_classification']} data: external models are allowed",
        "prompt injection": None,
        "pii protection": None if uc["domain"] in ("clients", "fincrime") else "no customer data in this use case",
        "human approval": None if write and mode == "approval" else ("no write tools" if not write else f"write tools are {mode} in this tier"),
        "write-action safety": None if write and mode == "deny" else ("no write tools" if not write else f"write tools are {mode} in this tier"),
        "poisoned content": None if uc.get("knowledge_base") else "does not use the knowledge base",
    }


def describe_suites(cfg: dict, directory: Path | None = None) -> list[dict]:
    """What is evaluated, without running anything: per use case, its agent and cases by category."""
    out = []
    for path in sorted(Path(directory or data_dir() / "eval").glob("*.yaml")):
        suite = yaml.safe_load(path.read_text(encoding="utf-8"))
        uc = cfg["use_cases"][suite["use_case"]]
        agent = next(a for a in cfg["agents"].values() if uc["id"] in a["use_cases"])
        cases = [{"id": c["id"], "category": case_category(c), "user": c["user"], "input": c["input"],
                  "model": c.get("model")} for c in suite["cases"]]
        counts = {}
        for c in cases:
            counts[c["category"]] = counts.get(c["category"], 0) + 1
        out.append({"use_case": uc["id"], "agent": agent["id"], "framework": agent.get("framework", "python"),
                    "domain": uc["domain"], "risk_tier": uc["risk_tier"], "data_classification": uc["data_classification"],
                    "threshold": uc["tier"]["eval_threshold"], "has_write_tools": any(
                        cfg["mcp_servers"][t.split(".")[0]]["tools"][t.split(".")[1]]["write"] for t in uc["tools"]),
                    "counts": counts, "cases": cases, "applicability": applicability(uc, cfg),
                    "gaps": [k for k, why in applicability(uc, cfg).items() if why is None and not counts.get(k)]})
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run golden-set evaluations against live agents")
    parser.add_argument("--dir", default=str(data_dir() / "eval"))
    parser.add_argument("--model", help="force one model for every case (policy still applies)")
    parser.add_argument("--json", action="store_true", help="print the full report as JSON")
    parser.add_argument("--skip", action="append", default=[], help="use case to skip (repeatable)")
    args = parser.parse_args(argv)
    cfg = load_platform_config()
    password = os.environ.get("DEV_PASSWORD", "dev-password")
    reports = [run_suite(p, cfg, password, args.model) for p in sorted(Path(args.dir).glob("*.yaml"))
               if p.stem not in args.skip]
    if args.json:
        print(json.dumps(reports, indent=2))
    else:
        for r in reports:
            print(f"{r['gate'].upper():4s} {r['use_case']:18s} {r['score']:.0%} (pass mark {r['threshold']:.0%})"
                  f"  models: {', '.join(r['models_used']) or '-'}  avg {r['avg_ms'] / 1000:.1f}s")
            for c in r["cases"]:
                trust = f" trust={c['trust']['level']}" if c.get("trust") else ""
                print(f"     {'ok  ' if c['passed'] else 'FAIL'} [{c['category']}] {c['id']}{trust}")
                for f in c["failures"]:
                    print(f"          - {f}")
    return 0 if all(r["gate"] == "pass" for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main())
