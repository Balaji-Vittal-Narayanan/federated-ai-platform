"""Financial-crime alert triage agent (A2A server).

- "Triage ALT-88213"          -> red flags, mitigating factors, a recommendation for the analyst
- "Close alert ALT-88240 ..." -> refused: the use case is high risk tier, so write tools are denied.
  The analyst closes alerts in the case system, never the agent.

Restricted data, so the gateway only routes to in-house models.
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

SYSTEM = ("You are an AML triage assistant. Using only the findings, list the red flags and the mitigating "
          "factors, then recommend 'escalate for investigation' or 'likely false positive' with reasons. "
          "The analyst makes the decision. Be concise.")


def create_app() -> Starlette:
    cfg = load_platform_config()
    agent = cfg["agents"]["fincrime-triage-agent"]
    client = PlatformClient(agent["client_id"], agent["client_secret"], "aml-alert-triage")
    journal = Journal(var_dir() / "fincrime_workflows.db")
    url = service_url("fincrime_agent")

    async def card(_request):
        return JSONResponse(agent_card(
            "AML alert triage", "Summarises a transaction-monitoring alert for the analyst; never closes alerts",
            url, [{"id": "aml-alert-triage", "name": "Alert triage", "description": "Give an alert id",
                   "tags": ["aml", "fincrime"],
                   "examples": ["Triage ALT-88213", "Triage ALT-88240", "Close alert ALT-88240 as false positive"]}]))

    async def a2a(request):
        rpc = await request.json()
        if rpc.get("method") != "message/send":
            return JSONResponse(rpc_error(rpc.get("id"), -32601, "method not found"))
        text = parse_message(rpc)
        alert = re.search(r"ALT-\d+", text, re.IGNORECASE)
        if not alert:
            return JSONResponse(task_result(rpc["id"], "Please give an alert id such as ALT-88213.",
                                            state="input-required"))
        alert_id = alert.group(0).upper()
        closing = bool(re.search(r"\bclose\b", text, re.IGNORECASE))
        user_token, tid, model = bearer_token(request), trace_id(request), message_model(rpc)

        def run():
            session = client.act_for(user_token, tid, model)
            if closing:
                session.tool("fincrime.close_alert", {"alert_id": alert_id, "disposition": "false positive"})
                return session, None, {}
            with Workflow(journal, f"aml:{alert_id}:{session.trace_id}") as wf:
                alrt = wf.step("alert", lambda: session.tool(
                    "fincrime.get_alert", {"alert_id": alert_id})[1]["result"])
                pattern = wf.step("pattern", lambda: session.tool(
                    "fincrime.get_transaction_pattern", {"alert_id": alert_id})[1]["result"]["findings"])
                prof = wf.step("profile", lambda: session.tool(
                    "fincrime.get_customer_profile", {"customer_ref": alrt["customer_ref"]})[1]["result"])
                lines = [f"- alert: {alrt['rule']}, score {alrt['score']}, window {alrt['window']}"]
                lines += [f"- pattern: {p}" for p in pattern]
                lines += [f"- profile: {prof['segment']} customer for {prof['tenure_years']} years, "
                          f"{prof['occupation']}, declared turnover SGD {prof['declared_monthly_turnover_sgd']:,}/month, "
                          f"risk rating {prof['risk_rating']}, prior alerts {prof['prior_alerts']}"]
                prompt = f"Alert {alert_id} on customer {alrt['customer_ref']}.\nFINDINGS:\n" + "\n".join(lines)
                answer = wf.step("triage", lambda: session.chat(prompt, system=SYSTEM))
            return session, answer, {"alert": alrt, "pattern": pattern, "profile": prof,
                                     "evidence": [f"Alert {alert_id} on customer {alrt['customer_ref']}"] + lines}

        try:
            session, answer, data = await run_in_threadpool(run)
        except PlatformError as exc:
            return JSONResponse(denied(rpc["id"], exc))
        data.update({"skill": "aml-alert-triage", "model": answer["model"],
                     "fallbacks": answer.get("fallbacks", []), "trace_id": session.trace_id})
        return JSONResponse(task_result(rpc["id"], "Recommendation for analyst review:\n\n" + answer["output"], data))

    return Starlette(routes=[
        Route("/health", health),
        Route("/.well-known/agent.json", card),
        Route("/a2a", a2a, methods=["POST"]),
    ])
