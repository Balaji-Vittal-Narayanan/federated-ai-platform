"""Tech-ops agent (A2A server) with three skills.

- Incident RCA:      "Investigate INC0012345"
- Change risk:       "Assess change CHG0004521"
- Remediation:       "Restart payments-api for INC0012345"  (waits for a human approver)

Each multi-step flow is a durable workflow, so a retry replays recorded
results instead of calling the model or tools again.
"""
from __future__ import annotations

import re

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.a2a import agent_card, denied, message_model, parse_message, rpc_error, task_result
from hub.common.config import load_platform_config, service_url, var_dir
from hub.common.http import health, trace_id
from hub.common.security import bearer_token
from hub.sdk.client import PlatformClient, PlatformError
from hub.workflow.durable import Journal, Workflow

RCA_SYSTEM = ("You are an SRE assistant. Using only the findings provided, state which service is the likely "
              "root cause, the evidence, and what the engineer should check next. Be concise.")
CHANGE_SYSTEM = ("You are a change advisory assistant. Using only the findings, rate the change risk as Low, "
                 "Medium or High, give the reasons, and list the checks to complete before approval. Be concise.")

HELP = ("I can investigate an incident (\"Investigate INC0012345\"), assess a change "
        "(\"Assess change CHG0004521\"), or restart a service with approval "
        "(\"Restart payments-api for INC0012345\").")


def create_app() -> Starlette:
    cfg = load_platform_config()
    agent = cfg["agents"]["tech-ops-incident-agent"]
    clients = {uc: PlatformClient(agent["client_id"], agent["client_secret"], uc) for uc in agent["use_cases"]}
    journal = Journal(var_dir() / "tech_ops_workflows.db")
    url = service_url("techops_agent")

    async def card(_request):
        return JSONResponse(agent_card(
            "Tech-ops assistant", "Incident root cause, change risk, and service restarts with human approval",
            url, [
                {"id": "incident-rca", "name": "Incident root-cause analysis",
                 "description": "Give an incident number", "tags": ["sre", "rca"],
                 "examples": ["Investigate INC0012345", "What went wrong in INC0012399?"]},
                {"id": "change-risk", "name": "Change risk assessment",
                 "description": "Give a change request number", "tags": ["change", "cab"],
                 "examples": ["Assess change CHG0004521", "Assess change CHG0004533"]},
                {"id": "remediation", "name": "Restart a service (needs approval)",
                 "description": "A tech-ops approver must approve before it runs", "tags": ["remediation", "approval"],
                 "examples": ["Restart payments-api for INC0012345"]},
            ]))

    def rca(session, incident_id):
        with Workflow(journal, f"rca:{incident_id}:{session.trace_id}") as wf:
            inc = wf.step("get_incident", lambda: session.tool(
                "techops.get_incident", {"incident_id": incident_id})[1]["result"])
            found = wf.step("find_anomalies", lambda: session.tool(
                "techops.find_service_anomalies",
                {"app_id": inc["app_id"], "opened_at": inc["opened_at"]})[1]["result"])
            lines = [f"- {f['service']}: {f['signal']}: {f['summary']}" for f in found["findings"]]
            prompt = (f"Incident {incident_id} ({inc['short_description']}) on app {inc['app_id']}.\n"
                      "FINDINGS:\n" + "\n".join(lines or ["- no anomalies found"]))
            answer = wf.step("explain", lambda: session.chat(prompt, system=RCA_SYSTEM))
        return answer, {"skill": "incident-rca", "incident": inc, "findings": found["findings"],
                        "evidence": [f"Incident {incident_id}: {inc['short_description']} on {inc['app_id']}"] + lines}

    def change_risk(session, change_id):
        with Workflow(journal, f"chg:{change_id}:{session.trace_id}") as wf:
            chg = wf.step("get_change", lambda: session.tool(
                "techops.get_change", {"change_id": change_id})[1]["result"])
            deps = wf.step("deps", lambda: session.tool(
                "techops.get_dependencies", {"app_id": chg["app_id"]})[1]["result"]["downstream"])
            incs = wf.step("incidents", lambda: session.tool(
                "techops.get_recent_incidents", {"app_id": chg["app_id"]})[1]["result"]["incidents"])
            inc_text = "; ".join(f"{i['incident_id']} {i['priority']} {i['summary']} on {i['opened_at']}"
                                 for i in incs) or "none in the last 30 days"
            lines = [f"- change: {chg['title']} ({chg['change_type']} change, window {chg['window']})",
                     f"- dependencies: {len(deps)} downstream services ({', '.join(deps) or 'none'})",
                     f"- recent incidents: {inc_text}",
                     f"- rollback: {chg['rollback']}"]
            prompt = f"Change {change_id} on app {chg['app_id']}.\nFINDINGS:\n" + "\n".join(lines)
            answer = wf.step("assess", lambda: session.chat(prompt, system=CHANGE_SYSTEM))
        return answer, {"skill": "change-risk", "change": chg, "downstream": deps, "recent_incidents": incs,
                        "evidence": [f"Change {change_id} on {chg['app_id']}"] + lines}

    def restart(session, incident_id, service, approval_id):
        args = {"service": service, "idempotency_key": f"{incident_id}-restart-{service}"}
        status, body = session.tool("techops.restart_service", args, approval_id)
        if status == 202:
            return None, {"skill": "remediation", "approval_id": body["approval_id"], "action": args,
                          "pending": True}
        return {"output": f"{service} was restarted for {incident_id} after approval.",
                "model": None}, {"skill": "remediation", "result": body["result"], "approval_id": approval_id}

    async def a2a(request):
        rpc = await request.json()
        if rpc.get("method") != "message/send":
            return JSONResponse(rpc_error(rpc.get("id"), -32601, "method not found"))
        text = parse_message(rpc)
        inc = re.search(r"INC\d+", text, re.IGNORECASE)
        chg = re.search(r"CHG\d+", text, re.IGNORECASE)
        rst = re.search(r"\brestart\s+([a-z0-9][a-z0-9\-]*)", text, re.IGNORECASE)
        appr = re.search(r"\bapproval\s+([0-9a-f]{12})\b", text, re.IGNORECASE)
        if rst and inc:
            use_case = "incident-rca"
        elif chg:
            use_case = "change-risk"
        elif inc:
            use_case = "incident-rca"
        else:
            return JSONResponse(task_result(rpc["id"], HELP, state="input-required"))
        user_token, tid, model = bearer_token(request), trace_id(request), message_model(rpc)

        def run():
            session = clients[use_case].act_for(user_token, tid, model)
            if rst and inc:
                answer, data = restart(session, inc.group(0).upper(), rst.group(1).lower(),
                                       appr.group(1) if appr else None)
            elif chg:
                answer, data = change_risk(session, chg.group(0).upper())
            else:
                answer, data = rca(session, inc.group(0).upper())
            return session, answer, data

        try:
            session, answer, data = await run_in_threadpool(run)
        except PlatformError as exc:
            return JSONResponse(denied(rpc["id"], exc))
        data["trace_id"] = session.trace_id
        if answer is None:
            return JSONResponse(task_result(
                rpc["id"],
                f"Approval needed before restarting {data['action']['service']}. Approval id {data['approval_id']}. "
                "A tech-ops approver must approve it; then send this request again with the approval id.",
                data, state="input-required"))
        data.update({"model": answer.get("model"), "fallbacks": answer.get("fallbacks", [])})
        return JSONResponse(task_result(rpc["id"], answer["output"], data))

    return Starlette(routes=[
        Route("/health", health),
        Route("/.well-known/agent.json", card),
        Route("/a2a", a2a, methods=["POST"]),
    ])
