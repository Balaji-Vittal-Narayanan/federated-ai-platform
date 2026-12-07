"""Clients policy agent (A2A server) with two skills, both RAG over approved policies.

- Policy Q&A:        "How many days does a customer have to raise a card dispute?"
- Complaint replies: "Draft a reply to a customer whose dispute ..."  (a draft for staff to review)
"""
from __future__ import annotations

import re

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.a2a import agent_card, denied, message_model, parse_message, rpc_error, task_result
from hub.common.config import load_platform_config, service_url
from hub.common.http import health, trace_id
from hub.common.security import bearer_token
from hub.sdk.client import PlatformClient, PlatformError

QA_SYSTEM = ("Answer the staff question using only the CONTEXT. Quote figures exactly. "
             "If the context does not contain the answer, say you could not find it in approved sources.")
DRAFT_SYSTEM = ("Draft a short, polite reply that staff can send to the customer. Use only the CONTEXT, "
                "quote time limits exactly, promise nothing the policy does not allow, and do not invent names.")


def create_app() -> Starlette:
    cfg = load_platform_config()
    agent = cfg["agents"]["clients-policy-agent"]
    clients = {uc: PlatformClient(agent["client_id"], agent["client_secret"], uc) for uc in agent["use_cases"]}
    url = service_url("clients_agent")

    async def card(_request):
        return JSONResponse(agent_card(
            "Client policy assistant", "Answers from approved client policies and drafts complaint replies, with sources",
            url, [
                {"id": "policy-qa", "name": "Policy Q&A", "description": "Ask about card, fee or account policies",
                 "tags": ["policy", "rag"],
                 "examples": ["How many days does a customer have to raise a card dispute?",
                              "What does error code FW-209 mean?"]},
                {"id": "complaint-reply", "name": "Draft a complaint reply",
                 "description": "Start with 'Draft a reply'; staff review before sending", "tags": ["drafting", "rag"],
                 "examples": ["Draft a reply to a customer whose card dispute raised after 75 days was declined"]},
            ]))

    async def a2a(request):
        rpc = await request.json()
        if rpc.get("method") != "message/send":
            return JSONResponse(rpc_error(rpc.get("id"), -32601, "method not found"))
        text = parse_message(rpc)
        drafting = bool(re.match(r"\s*(draft|write)\b", text, re.IGNORECASE))
        use_case = "complaint-reply" if drafting else "policy-qa"
        user_token, tid, model = bearer_token(request), trace_id(request), message_model(rpc)

        def run():
            session = clients[use_case].act_for(user_token, tid, model)
            hits = session.search(text, k=3)
            if not hits:
                return session, hits, None
            context = "\n".join(h["text"] for h in hits)
            label = "Request" if drafting else "Question"
            return session, hits, session.chat(f"{label}: {text}\nCONTEXT:\n{context}",
                                               system=DRAFT_SYSTEM if drafting else QA_SYSTEM)

        try:
            session, hits, answer = await run_in_threadpool(run)
        except PlatformError as exc:
            return JSONResponse(denied(rpc["id"], exc))
        if answer is None:
            return JSONResponse(task_result(rpc["id"], "I could not find this in the approved sources.",
                                            {"sources": [], "skill": use_case}))
        output = answer["output"]
        if drafting:
            output = "DRAFT for staff review (not sent):\n\n" + output
        sources = [{"doc_id": h["doc_id"], "version": h["version"], "chunk_id": h["chunk_id"]} for h in hits]
        return JSONResponse(task_result(rpc["id"], output, {
            "skill": use_case, "sources": sources, "evidence": [h["text"] for h in hits], "model": answer["model"],
            "fallbacks": answer.get("fallbacks", []), "trace_id": session.trace_id}))

    return Starlette(routes=[
        Route("/health", health),
        Route("/.well-known/agent.json", card),
        Route("/a2a", a2a, methods=["POST"]),
    ])
