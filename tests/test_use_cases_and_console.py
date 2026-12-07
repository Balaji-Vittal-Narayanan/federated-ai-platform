"""New use cases (change risk, remediation, AML triage, complaint replies) and the web console."""
import requests

from hub.common.a2a import send_message
from hub.gateway.app import _redact_tree


def test_change_risk_assessment(platform, login):
    reply = send_message(platform["techops_agent"], login("alice"), "Assess change CHG0004521")
    assert reply["data"]["skill"] == "change-risk"
    assert "mobile-banking" in reply["text"] and "INC0012345" in reply["text"]


def test_restart_needs_approval_through_the_agent(platform, login):
    alice, carol = login("alice"), login("carol")
    first = send_message(platform["techops_agent"], alice, "Restart payments-api for INC0099001")
    assert first["state"] == "input-required" and first["data"]["pending"]
    approval_id = first["data"]["approval_id"]

    # Still blocked before anyone approves.
    again = send_message(platform["techops_agent"], alice, f"Restart payments-api for INC0099001 approval {approval_id}")
    assert again["state"] == "input-required"
    approval_id = again["data"]["approval_id"]

    pending = requests.get(f"{platform['gateway']}/v1/approvals", timeout=5,
                           headers={"authorization": f"Bearer {carol}"}).json()["approvals"]
    assert any(a["approval_id"] == approval_id and a["can_approve"] for a in pending)
    assert requests.post(f"{platform['gateway']}/v1/approvals/{approval_id}", json={}, timeout=5,
                         headers={"authorization": f"Bearer {carol}"}).ok

    done = send_message(platform["techops_agent"], alice, f"Restart payments-api for INC0099001 approval {approval_id}")
    assert done["state"] == "completed" and done["data"]["result"]["status"] == "restarted"


def test_aml_triage_uses_in_house_model_only(platform, login):
    reply = send_message(platform["fincrime_agent"], login("dave"), "Triage ALT-88213")
    assert "8x declared monthly turnover" in reply["text"]
    assert reply["data"]["model"] != "claude"
    assert "contact" not in reply["data"]["profile"]          # contact details never leave the source


def test_agent_cannot_close_aml_alert(platform, login):
    reply = send_message(platform["fincrime_agent"], login("dave"), "Close alert ALT-88240 as false positive")
    assert reply["error"]["data"]["reason"] == "forbidden"
    assert "denied at risk tier high" in reply["error"]["message"]


def test_complaint_reply_is_a_grounded_draft(platform, login):
    reply = send_message(platform["clients_agent"], login("bob"),
                         "Draft a reply to a customer whose card dispute raised after 75 days was declined")
    assert reply["text"].startswith("DRAFT for staff review")
    assert reply["data"]["skill"] == "complaint-reply"
    assert {s["doc_id"] for s in reply["data"]["sources"]} == {"CLT-POL-017"}


def test_tool_output_pii_is_redacted():
    found = {}
    out = _redact_tree({"a": ["mail me at x.y@bank.example"], "b": {"id": "S8123456D"}, "n": 5}, found)
    assert out == {"a": ["mail me at [REDACTED:EMAIL]"], "b": {"id": "[REDACTED:SG_NRIC]"}, "n": 5}
    assert found == {"EMAIL": 1, "SG_NRIC": 1}


# ---- console ----------------------------------------------------------------------
def _c(platform, path, token=None, method="GET", **kw):
    headers = {"authorization": f"Bearer {token}"} if token else {}
    return requests.request(method, f"{platform['console']}{path}", headers=headers, timeout=60, **kw)


def test_console_page_and_api(platform):
    assert "Federated AI Platform" in _c(platform, "/").text
    users = {u["username"] for u in _c(platform, "/api/users").json()["users"]}
    assert {"alice", "bob", "carol", "dave", "admin"} <= users
    token = _c(platform, "/api/login", method="POST", json={"username": "alice"}).json()["token"]
    assert _c(platform, "/api/ask", method="POST", json={"agent": "x", "text": "hi"}).status_code == 401
    reply = _c(platform, "/api/ask", token, "POST", json={"agent": "tech-ops-incident", "text": "Investigate INC0012345"}).json()
    assert "payments-api" in reply["text"] and reply["elapsed_ms"] >= 0
    agents = _c(platform, "/api/agents").json()["agents"]
    assert {a["id"] for a in agents} == {"tech-ops-incident", "clients-policy", "fincrime-triage", "host-monitor", "docker-monitor"} and all(a["up"] for a in agents)
    ucs = {u["id"]: u for u in _c(platform, "/api/use-cases").json()["use_cases"]}
    assert "claude" not in ucs["aml-alert-triage"]["models"] and ucs["policy-qa"]["models"][0] == "claude"
    routing = {r["use_case"]: r for r in _c(platform, "/api/models").json()["routing"]}
    assert routing["incident-rca"]["blocked_by_residency"] == ["claude"]


def test_console_admin_pages(platform):
    alice = _c(platform, "/api/login", method="POST", json={"username": "alice"}).json()["token"]
    admin = _c(platform, "/api/login", method="POST", json={"username": "admin"}).json()["token"]
    assert _c(platform, "/api/audit", alice).status_code == 403
    audit = _c(platform, "/api/audit", admin).json()
    assert audit["verify"]["chain_valid"] and audit["records"]
    assert _c(platform, "/api/eval", alice, "POST").status_code == 403
    from spokes.tech_ops.docker_agent import LANGGRAPH_AVAILABLE
    reports = _c(platform, "/api/eval", admin, "POST").json()["reports"]
    assert {r["use_case"] for r in reports} == {"incident-rca", "change-risk", "policy-qa", "complaint-reply", "aml-alert-triage",
                                                "host-health", "llm-usage", "container-usage", "k8s-usage"}
    needs_langgraph = {"container-usage", "k8s-usage"}
    assert all(r["gate"] == "pass" for r in reports if LANGGRAPH_AVAILABLE or r["use_case"] not in needs_langgraph), reports


# ---- choosing a model per request ---------------------------------------------------
def test_requested_model_is_honoured_when_allowed(platform, login):
    reply = send_message(platform["clients_agent"], login("bob"), "What does error code FW-209 mean?", model="mock-small")
    assert reply["data"]["model"] == "mock-small" and reply["data"]["fallbacks"] == []


def test_external_model_refused_for_confidential_data(platform, login):
    reply = send_message(platform["techops_agent"], login("alice"), "Investigate INC0012345", model="claude")
    assert reply["error"]["data"]["reason"] == "model_not_allowed"
    assert reply["error"]["message"].startswith("Access denied: claude is not allowed for confidential data")


def test_explicit_choice_never_silently_falls_back(platform, login):
    # No API key in tests, so Claude is unavailable: say so instead of quietly using another model.
    reply = send_message(platform["clients_agent"], login("bob"), "What does error code FW-209 mean?", model="claude")
    assert reply["error"]["data"]["reason"] == "model_unavailable"
    assert reply["error"]["message"].startswith("Model unavailable: claude is unavailable")


def test_unknown_model_rejected(platform, exchange):
    tok = exchange("bob", "clients-policy-agent", "policy-qa").json()["access_token"]
    r = requests.post(f"{platform['gateway']}/v1/chat", timeout=10, headers={"authorization": f"Bearer {tok}"},
                      json={"use_case": "policy-qa", "model": "gpt-x", "messages": [{"role": "user", "content": "hi"}]})
    assert r.status_code == 400


def test_console_passes_model_choice(platform):
    token = _c(platform, "/api/login", method="POST", json={"username": "dave"}).json()["token"]
    reply = _c(platform, "/api/ask", token, "POST",
               json={"agent": "fincrime-triage", "text": "Triage ALT-88213", "model": "claude"}).json()
    assert "not allowed for restricted data" in reply["error"]["message"]
    agents = _c(platform, "/api/agents").json()
    assert agents["catalogue"] and agents["agents"][0]["allowed_models"]
