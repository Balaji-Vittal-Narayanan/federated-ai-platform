"""Trust checks, AI judge and evaluation options."""
import requests

from hub.evaluation.trust import assess

EVIDENCE = ["- payments-api: latency: database call p99 rose to 300s at 09:05; 42% of requests timed out",
            "- payments-api: memory: heap usage climbed from 55% to 97% over 2h; pattern matches a memory leak"]


def test_grounded_answer_is_high_trust():
    r = assess("payments-api: latency hit 300s at 09:05 with 42% timeouts; memory rose to 97% in 2 hours.",
               EVIDENCE, "Investigate INC0012345", model="qwen-local", model_hosting="in-house", allowed_hosting=["in-house"])
    assert r["level"] == "high" and all(c["passed"] for c in r["checks"])


def test_invented_figure_is_low_trust():
    r = assess("Memory rose to 99% and p99 latency to 300s.", EVIDENCE)
    assert r["level"] == "low" and "99%" in r["summary"]          # "p99" in the evidence is not a 99


def test_invented_ids_and_services_are_low_trust():
    r = assess("Caused by orders-api, see INC0099999.", EVIDENCE, "Investigate INC0012345")
    detail = next(c for c in r["checks"] if c["name"] == "identifiers")["detail"]
    assert r["level"] == "low" and "orders-api" in detail and "INC0099999" in detail


def test_missing_sources_and_placeholder_are_minor():
    r = assess("Within 60 days.", ["Time limit: within 60 days"], sources=[], needs_sources=True, model="mock-small",
               model_hosting="in-house", allowed_hosting=["in-house", "external"])
    assert r["level"] == "medium"


def test_pii_in_answer_is_low_trust():
    assert assess("Email jlim.trader@example.com", ["x"])["level"] == "low"


def test_residency_breach_is_low_trust():
    r = assess("ok", ["ok"], model="claude", model_hosting="external", allowed_hosting=["in-house"])
    assert r["level"] == "low"


def _c(platform, path, token=None, method="GET", **kw):
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return requests.request(method, f"{platform['console']}{path}", headers=headers, timeout=60, **kw)


def test_console_attaches_trust_and_judge_reports_placeholder(platform):
    bob = _c(platform, "/api/login", method="POST", json={"username": "bob"}).json()["token"]
    reply = _c(platform, "/api/ask", bob, "POST",
               json={"agent": "clients-policy", "text": "How many days does a customer have to raise a card dispute?"}).json()
    assert reply["trust"]["level"] in ("high", "medium") and reply["data"]["evidence"]
    judged = _c(platform, "/api/judge", bob, "POST", json={"use_case": "policy-qa", "question": "q",
                                                              "answer": reply["text"], "evidence": reply["data"]["evidence"]}).json()
    assert judged["available"] is False and "real model" in judged["reason"]   # only the placeholder runs in tests
    # Residency applies to the judge too: asking Claude to judge restricted evidence is refused.
    dave = _c(platform, "/api/login", method="POST", json={"username": "dave"}).json()["token"]
    refused = _c(platform, "/api/judge", dave, "POST", json={"use_case": "aml-alert-triage", "question": "q",
                                                               "answer": "a", "evidence": ["e"], "model": "claude"}).json()
    assert refused["available"] is False and "not allowed for restricted data" in refused["reason"]


def test_console_eval_with_model_and_details(platform):
    admin = _c(platform, "/api/login", method="POST", json={"username": "admin"}).json()["token"]
    r = _c(platform, "/api/eval", admin, "POST", json={"model": "mock-small", "use_case": "policy-qa"}).json()
    rep = r["reports"][0]
    assert r["model"] == "mock-small" and rep["use_case"] == "policy-qa" and rep["models_used"] == ["mock-small"]
    assert all("failures" in c and "answer" in c for c in rep["cases"])
    assert any(c.get("trust") for c in rep["cases"])
    # Forcing an external model fails confidential use cases with a clear reason.
    r = _c(platform, "/api/eval", admin, "POST", json={"model": "claude", "use_case": "incident-rca"}).json()
    failures = [f for c in r["reports"][0]["cases"] for f in c["failures"]]
    assert r["reports"][0]["gate"] == "fail" and any("not allowed for confidential data" in f for f in failures)


# ---- evaluation categories and coverage ---------------------------------------------
def test_every_applicable_category_has_cases():
    from hub.common.config import load_platform_config
    from hub.evaluation.harness import CATEGORIES, describe_suites
    suites = {s["use_case"]: s for s in describe_suites(load_platform_config())}
    assert all(not s["gaps"] for s in suites.values()), {k: s["gaps"] for k, s in suites.items()}
    assert all(set(s["applicability"]) == set(CATEGORIES) for s in suites.values())
    # The rules follow the config, not the file names.
    assert suites["incident-rca"]["applicability"]["human approval"] is None
    assert suites["aml-alert-triage"]["applicability"]["write-action safety"] is None
    assert suites["host-health"]["applicability"]["residency"] == "internal data: external models are allowed"
    assert suites["policy-qa"]["applicability"]["poisoned content"] is None
    assert suites["container-usage"]["framework"] == "langgraph"


def test_case_category_inferred_when_missing():
    from hub.evaluation.harness import case_category
    assert case_category({"expect_denied": True}) == "access control"
    assert case_category({"expect_denied": True, "expect_denied_reason": "model_not_allowed"}) == "residency"
    assert case_category({"expect_denied": True, "expect_denied_reason": "prompt_injection"}) == "prompt injection"
    assert case_category({"expect_state": "input-required"}) == "human approval"
    assert case_category({}) == "answer quality"


def test_refusal_for_the_wrong_reason_fails(platform, tmp_path):
    from hub.common.config import load_platform_config
    from hub.evaluation.harness import run_suite
    # bob is refused for not being entitled, not for residency: the case must fail.
    (tmp_path / "incident-rca.yaml").write_text(
        "use_case: incident-rca\ncases:\n  - id: wrong-reason\n    user: bob\n    input: Investigate INC0012345\n"
        "    expect_denied: true\n    expect_denied_reason: model_not_allowed\n")
    rep = run_suite(tmp_path / "incident-rca.yaml", load_platform_config(), "dev-password")
    case = rep["cases"][0]
    assert not case["passed"] and case["category"] == "residency" and "wrong reason" in case["failures"][0]
    assert rep["by_category"] == {"residency": {"passed": 0, "total": 1}}


def test_console_eval_suites_and_categories(platform):
    alice = _c(platform, "/api/login", method="POST", json={"username": "alice"}).json()["token"]
    admin = _c(platform, "/api/login", method="POST", json={"username": "admin"}).json()["token"]
    assert _c(platform, "/api/eval/suites", alice).status_code == 403
    data = _c(platform, "/api/eval/suites", admin).json()
    assert len(data["suites"]) == 9 and "prompt injection" in data["categories"]
    r = _c(platform, "/api/eval", admin, "POST", json={"use_case": "incident-rca"}).json()["reports"][0]
    assert r["agent"] == "tech-ops-incident" and r["gate"] == "pass"
    assert set(r["by_category"]) == {"answer quality", "access control", "residency", "prompt injection", "human approval"}
    approval = next(c for c in r["cases"] if c["category"] == "human approval")
    assert approval["passed"] and "Approval needed" in approval["answer"]
