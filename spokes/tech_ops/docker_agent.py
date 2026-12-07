"""Docker & Kubernetes monitor agent (A2A server), built with LangGraph and LangChain.

Two use cases, chosen from the question:
  container-usage  Docker containers and what each uses          (Docker MCP server)
  k8s-usage        Kubernetes cluster, nodes, pods and containers (Kubernetes MCP server)


The first framework-based agent on the platform, to show that the platform is
framework-neutral: LangGraph runs the reasoning loop, but
  - its chat model is the AI gateway (GatewayChatModel), and
  - its tools call the gateway's governed tool endpoint (Docker MCP server),
so every step is still entitlement-checked, residency-routed and audited.

Graph:   START -> choose_tools -> run_tools -> choose_tools ... -> answer -> END
         The model picks which read-only Docker tools to call (as JSON), up to
         MAX_STEPS rounds; then the answer node explains the findings.
If the model's choice can't be parsed (or it's the placeholder model), a
keyword plan is used, so the agent always gets the data it needs.
"""
from __future__ import annotations

import json
import re
from typing import Any, TypedDict

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.a2a import agent_card, denied, message_model, parse_message, rpc_error, task_result
from hub.common.config import load_platform_config, service_url
from hub.common.http import health, trace_id
from hub.common.security import bearer_token
from hub.sdk.client import PlatformClient, PlatformError

try:
    from langchain_core.language_models.chat_models import BaseChatModel
    from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
    from langchain_core.outputs import ChatGeneration, ChatResult
    from langchain_core.tools import tool
    from langgraph.graph import END, START, StateGraph
    LANGGRAPH_AVAILABLE = True
    IMPORT_ERROR = ""
except ImportError as exc:          # the platform still starts; the agent explains how to install
    LANGGRAPH_AVAILABLE = False
    IMPORT_ERROR = str(exc)

MAX_STEPS = 3
HIGH = 80.0
TOOL_NAMES = ("docker_info", "list_containers", "container_stats", "inspect_container")
K8S_TOOL_NAMES = ("k8s_cluster_summary", "k8s_nodes", "k8s_pods")
K8S_WORDS = re.compile(r"\b(k8s|kubernetes|kube|pods?|nodes?|namespaces?|deployments?|cluster|kubectl|"
                       r"daemonsets?|statefulsets?|replicas?)\b", re.IGNORECASE)

CHOOSE_SYSTEM = (
    "You decide which read-only Docker tools to call to answer the user's question. Tools:\n"
    "- docker_info: engine version, CPUs and memory available to Docker, container counts\n"
    "- list_containers(include_stopped: bool): names, images, states, ports\n"
    "- container_stats: CPU, memory, network and disk use of each running container\n"
    "- inspect_container(name: str): health, restart count, start time, restart policy of one container\n"
    'Reply with JSON only: {"calls": [{"tool": "...", "args": {}}], "done": false}. '
    'When the results already answer the question, reply {"calls": [], "done": true}.')
CHOOSE_K8S_SYSTEM = (
    "You decide which read-only Kubernetes tools to call to answer the user's question. Tools:\n"
    "- k8s_cluster_summary: context, version, node and namespace counts, pods by phase, workloads not ready\n"
    "- k8s_nodes: each node's status, capacity, CPU/memory reserved by pods and live usage\n"
    "- k8s_pods(namespace: str, sort_by: cpu|memory|restarts, limit: int): pods and their containers with state, "
    "restarts, requests/limits and live usage\n"
    'Reply with JSON only: {"calls": [{"tool": "...", "args": {}}], "done": false}. '
    'When the results already answer the question, reply {"calls": [], "done": true}.')
ANSWER_K8S_SYSTEM = (
    "You are a Kubernetes operations assistant. Using only the FINDINGS, describe the cluster's health and "
    "utilisation: each node's reserved and used CPU and memory, the pods and containers using the most, anything "
    "marked HIGH, not ready or restarting, and practical next steps. If live usage is not available, say so and "
    "use the reserved figures. Quote figures exactly as given; do not calculate new figures. Be concise.")
ANSWER_SYSTEM = (
    "You are a container operations assistant. Using only the FINDINGS, answer the question: list the running "
    "containers, how much CPU and memory each uses, call out anything marked HIGH or unhealthy, and suggest next "
    "steps. Quote figures exactly as given; do not calculate new figures. Be concise.")


# ---------------------------------------------------------------------------
# Deterministic findings: figures and flags are computed here, never by the model.
# ---------------------------------------------------------------------------
def _flag(pct) -> str:
    return "HIGH" if pct is not None and pct >= HIGH else "OK"


def findings_from(calls: list[dict]) -> list[str]:
    lines: list[str] = []
    for c in calls:
        r, tool_name = c.get("result"), c["tool"]
        if c.get("error"):
            lines.append(f"- {tool_name} failed: {c['error']}")
            continue
        if tool_name == "docker_info":
            lines.append(f"- docker engine: version {r['server_version']} on {r['os']}, {r['cpus']} CPUs and "
                         f"{r['memory_gb']} GB memory available to Docker; {r['containers_running']} running, "
                         f"{r['containers_stopped']} stopped, {r['images']} images")
        elif tool_name == "container_stats":
            lines.append(f"- all running containers: {r['running']} containers using {r['total_cpu_percent']}% CPU "
                         f"and {r['total_memory_mb']} MB memory in total (CPU is per core: 100% = one full core)")
            for u in r["containers"]:
                mem = (f"{u['memory_mb']} MB of {u['memory_limit_mb']} MB limit ({u['memory_percent']}%)"
                       if u.get("memory_percent") is not None else f"{u['memory_mb']} MB")
                lines.append(f"- usage {u['name']}: CPU {u['cpu_percent']}%, memory {mem}, network in "
                             f"{u['net_rx_mb']} MB / out {u['net_tx_mb']} MB, disk read {u['block_read_mb']} MB / "
                             f"write {u['block_write_mb']} MB, {u['pids']} processes "
                             f"[{'HIGH' if _flag(u['cpu_percent']) == 'HIGH' or _flag(u.get('memory_percent')) == 'HIGH' else 'OK'}]")
        elif tool_name == "list_containers":
            if not r["containers"]:
                lines.append("- containers: none running")
            for k in r["containers"]:
                ports = ", ".join(k["ports"]) or "no published ports"
                lines.append(f"- container {k['name']}: {k['state']} ({k['status']}), image {k['image']}, {ports}")
        elif tool_name == "k8s_cluster_summary":
            phases = ", ".join(f"{v} {k}" for k, v in sorted(r["pods_by_phase"].items())) or "none"
            lines.append(f"- cluster {r['context']}: Kubernetes {r['server_version'] or 'unknown version'}, "
                         f"{r['nodes_ready']} of {r['nodes']} nodes ready, {r['namespaces']} namespaces, "
                         f"{r['pods']} pods ({phases}), {r['container_restarts_total']} container restarts in total")
            for w in r["workloads_not_ready"]:
                lines.append(f"- not ready: {w['kind']} {w['namespace']}/{w['name']} has {w['ready']} of "
                             f"{w['desired']} replicas ready [HIGH]")
            if not r["metrics_available"]:
                lines.append("- live usage: not available because metrics-server is not installed; "
                             "figures show reserved capacity (requests and limits) only")
        elif tool_name == "k8s_nodes":
            for n in r["nodes"]:
                used = (f"; used CPU {n['cpu_used_percent']}% ({n['cpu_used_cores']} cores), memory "
                        f"{n['memory_used_percent']}% ({n['memory_used_gb']} GB)" if "cpu_used_percent" in n else "")
                hot = any(_flag(n.get(k)) == "HIGH" for k in ("cpu_used_percent", "memory_used_percent",
                                                               "cpu_requested_percent", "memory_requested_percent"))
                lines.append(f"- node {n['name']} ({', '.join(n['roles'])}): {'Ready' if n['ready'] else 'NOT READY'}, "
                             f"{n['cpu_allocatable_cores']} CPU cores and {n['memory_allocatable_gb']} GB allocatable, "
                             f"{n['pods']} of {n['pods_capacity']} pods; reserved CPU {n['cpu_requested_percent']}% "
                             f"(limits {n['cpu_limits_percent']}%), memory {n['memory_requested_percent']}% "
                             f"(limits {n['memory_limits_percent']}%){used} [{'HIGH' if hot or not n['ready'] else 'OK'}]")
        elif tool_name == "k8s_pods":
            if not r["pods"]:
                lines.append("- pods: none found")
            for pd in r["pods"]:
                use = (f", CPU {pd['cpu_used_m']}m, memory {pd['memory_used_mb']} MB" if pd["cpu_used_m"] is not None else "")
                parts = []
                for c in pd["containers"]:
                    cu = (f"using {c['cpu_used_m']}m CPU and {c['memory_used_mb']} MB, " if c["cpu_used_m"] is not None else "")
                    parts.append(f"{c['name']} ({c['state']}, {cu}requests {c['cpu_request_m']}m/{c['memory_request_mb']} MB, "
                                 f"limits {c['cpu_limit_m']}m/{c['memory_limit_mb']} MB)")
                bad = pd["restarts"] >= 5 or (pd["phase"] == "Running" and pd["ready"].split("/")[0] != pd["ready"].split("/")[1])
                lines.append(f"- pod {pd['namespace']}/{pd['name']} on {pd['node']}: {pd['phase']}, ready {pd['ready']}, "
                             f"{pd['restarts']} restarts{use}; containers: {'; '.join(parts)} [{'HIGH' if bad else 'OK'}]")
        elif tool_name == "inspect_container":
            lines.append(f"- details {r['name']}: state {r['state']}, health {r['health']}, "
                         f"{r['restart_count']} restarts, started {r['started_at']}, restart policy {r['restart_policy']}"
                         + (", killed for running out of memory" if r.get("oom_killed") else ""))
    return lines


def keyword_plan(question: str, done: set[str], use_case: str = "container-usage") -> list[dict]:
    """Fallback when the model's tool choice can't be used."""
    q = question.lower()
    if use_case == "k8s-usage":
        ns = re.search(r"\bnamespace\s+([a-z0-9][-a-z0-9]*)", q)
        sort_by = "memory" if "memory" in q else "restarts" if re.search(r"restart|crash|fail", q) else "cpu"
        plan = [{"tool": "k8s_cluster_summary", "args": {}}, {"tool": "k8s_nodes", "args": {}},
                {"tool": "k8s_pods", "args": {"namespace": ns.group(1) if ns else "", "sort_by": sort_by, "limit": 10}}]
        return [p for p in plan if json.dumps(p, sort_keys=True) not in done]
    plan = [{"tool": "docker_info", "args": {}}, {"tool": "container_stats", "args": {}},
            {"tool": "list_containers", "args": {"include_stopped": bool(re.search(r"stopped|exited|all", q))}}]
    filler = {"is", "are", "the", "my", "a", "an", "using", "uses", "container", "containers", "of", "for", "named",
              "healthy", "unhealthy", "running", "stopped", "up", "down", "ok", "fine", "doing", "working"}
    for m in re.finditer(r"\b(?:container|inspect|health|details|status)\s+(?:(?:of|for|named|the|container)\s+)*"
                         r"([A-Za-z0-9][A-Za-z0-9_.-]+)", question, re.IGNORECASE):
        if m.group(1).lower() not in filler:
            plan.append({"tool": "inspect_container", "args": {"name": m.group(1)}})
            break
    return [p for p in plan if json.dumps(p, sort_keys=True) not in done]


def parse_choice(text: str, allowed: tuple = TOOL_NAMES) -> tuple[list[dict], bool] | None:
    m = re.search(r"\{.*\}", text or "", re.DOTALL)
    if not m:
        return None
    try:
        obj = json.loads(m.group(0))
    except json.JSONDecodeError:
        return None
    calls = [c for c in obj.get("calls", []) if isinstance(c, dict) and c.get("tool") in allowed]
    for c in calls:
        c["args"] = c.get("args") if isinstance(c.get("args"), dict) else {}
    return calls, bool(obj.get("done"))


# ---------------------------------------------------------------------------
# LangChain / LangGraph wiring
# ---------------------------------------------------------------------------
if LANGGRAPH_AVAILABLE:
    class GatewayChatModel(BaseChatModel):
        """A LangChain chat model whose every call goes through the platform's AI gateway."""
        session: Any = None
        max_tokens: int = 700

        @property
        def _llm_type(self) -> str:
            return "federated-ai-gateway"

        def _generate(self, messages, stop=None, run_manager=None, **kwargs):
            system = "\n".join(str(m.content) for m in messages if isinstance(m, SystemMessage))
            prompt = "\n\n".join(str(m.content) for m in messages if not isinstance(m, SystemMessage))
            out = self.session.chat(prompt, system=system or None, max_tokens=self.max_tokens)
            msg = AIMessage(content=out["output"],
                            response_metadata={"model": out["model"], "fallbacks": out.get("fallbacks", [])})
            return ChatResult(generations=[ChatGeneration(message=msg)])

    def make_tools(session) -> dict:
        """LangChain tools; each one calls the gateway's governed tool endpoint, never Docker directly."""
        def call(name, args):
            return session.tool(f"docker.{name}", args)[1]["result"]

        @tool
        def docker_info() -> dict:
            """Docker engine summary: version, CPUs and memory available to Docker, container counts."""
            return call("docker_info", {})

        @tool
        def list_containers(include_stopped: bool = False) -> dict:
            """Containers with name, image, state, status and published ports."""
            return call("list_containers", {"include_stopped": include_stopped})

        @tool
        def container_stats() -> dict:
            """CPU, memory, network and disk use of each running container."""
            return call("container_stats", {})

        @tool
        def inspect_container(name: str) -> dict:
            """Health, restart count, start time and restart policy of one container."""
            return call("inspect_container", {"name": name})

        @tool
        def k8s_cluster_summary() -> dict:
            """Kubernetes context, version, node and namespace counts, pods by phase, workloads not ready."""
            return session.tool("k8s.k8s_cluster_summary", {})[1]["result"]

        @tool
        def k8s_nodes() -> dict:
            """Each Kubernetes node: status, capacity, CPU/memory reserved by pods and live usage."""
            return session.tool("k8s.k8s_nodes", {})[1]["result"]

        @tool
        def k8s_pods(namespace: str = "", sort_by: str = "cpu", limit: int = 15) -> dict:
            """Pods and their containers: state, restarts, requests/limits and live usage."""
            args = {"sort_by": sort_by, "limit": limit}
            if namespace:
                args["namespace"] = namespace
            return session.tool("k8s.k8s_pods", args)[1]["result"]

        return {t.name: t for t in (docker_info, list_containers, container_stats, inspect_container,
                                    k8s_cluster_summary, k8s_nodes, k8s_pods)}

    class AgentState(TypedDict, total=False):
        question: str
        calls: list
        pending: list
        steps: int
        done: bool
        planner: str
        answer: str
        model: str
        fallbacks: list
        evidence: list

    def build_graph(llm, tools: dict, use_case: str = "container-usage"):
        k8s = use_case == "k8s-usage"
        allowed = K8S_TOOL_NAMES if k8s else TOOL_NAMES
        def choose_tools(state: AgentState) -> dict:
            calls, steps = state.get("calls", []), state.get("steps", 0)
            done_keys = {json.dumps({"tool": c["tool"], "args": c["args"]}, sort_keys=True) for c in calls}
            if steps >= MAX_STEPS:
                return {"pending": [], "done": True}
            summary = "\n".join(findings_from(calls)) or "(no results yet)"
            reply = llm.invoke([SystemMessage(content=CHOOSE_K8S_SYSTEM if k8s else CHOOSE_SYSTEM),
                                HumanMessage(content=f"QUESTION: {state['question']}\nRESULTS SO FAR:\n{summary}")])
            parsed = parse_choice(str(reply.content), allowed)
            if parsed is None:                     # placeholder model or unparseable reply
                pending = keyword_plan(state["question"], done_keys, use_case) if steps == 0 else []
                return {"pending": pending, "done": not pending, "planner": "keyword fallback"}
            pending, done = parsed
            pending = [p for p in pending if json.dumps(p, sort_keys=True) not in done_keys]
            if steps == 0 and not pending:         # never answer without any data
                pending, done = keyword_plan(state["question"], done_keys, use_case), False
            return {"pending": pending, "done": done or not pending, "planner": "model"}

        def run_tools(state: AgentState) -> dict:
            calls = list(state.get("calls", []))
            for p in state.get("pending", []):
                entry = {"tool": p["tool"], "args": p["args"]}
                try:
                    entry["result"] = tools[p["tool"]].invoke(p["args"])
                except PlatformError as exc:
                    if exc.status in (401, 403):
                        raise                       # access decisions are never swallowed
                    entry["error"] = (exc.payload or {}).get("error", {}).get("message", str(exc))
                calls.append(entry)
            return {"calls": calls, "pending": [], "steps": state.get("steps", 0) + 1}

        def answer(state: AgentState) -> dict:
            lines = findings_from(state.get("calls", [])) or [
                f"- no data could be collected from {'Kubernetes' if k8s else 'Docker'}"]
            reply = llm.invoke([SystemMessage(content=ANSWER_K8S_SYSTEM if k8s else ANSWER_SYSTEM),
                                HumanMessage(content=f"Question: {state['question']}\nFINDINGS:\n" + "\n".join(lines))])
            meta = getattr(reply, "response_metadata", {}) or {}
            return {"answer": str(reply.content), "evidence": lines, "model": meta.get("model"),
                    "fallbacks": meta.get("fallbacks", [])}

        g = StateGraph(AgentState)
        g.add_node("choose_tools", choose_tools)
        g.add_node("run_tools", run_tools)
        g.add_node("answer", answer)
        g.add_edge(START, "choose_tools")
        g.add_conditional_edges("choose_tools", lambda s: "answer" if s.get("done") else "run_tools",
                                {"answer": "answer", "run_tools": "run_tools"})
        g.add_edge("run_tools", "choose_tools")
        g.add_edge("answer", END)
        return g.compile()


def create_app() -> Starlette:
    cfg = load_platform_config()
    agent = cfg["agents"]["docker-monitor-agent"]
    clients = {uc: PlatformClient(agent["client_id"], agent["client_secret"], uc) for uc in agent["use_cases"]}
    url = service_url("docker_agent")

    async def card(_request):
        return JSONResponse(agent_card(
            "Docker & Kubernetes monitor (LangGraph)",
            "Containers, Kubernetes nodes and pods, and what each one uses (read-only)", url, [
                {"id": "container-usage", "name": "Docker containers",
                 "description": "Built with LangGraph; every model and tool call goes through the gateway",
                 "tags": ["docker", "langgraph"],
                 "examples": ["Which containers are running and how much do they use?",
                              "Which container uses the most memory?",
                              "Show all containers, including stopped ones"]},
                {"id": "k8s-usage", "name": "Kubernetes cluster",
                 "description": "Nodes, pods and containers: reserved and live CPU and memory, restarts, readiness",
                 "tags": ["kubernetes", "langgraph"],
                 "examples": ["How is my Kubernetes cluster doing?",
                              "Which pods use the most memory?",
                              "Are any pods restarting or not ready?",
                              "Show pods in namespace kube-system"]}]))

    async def a2a(request):
        rpc = await request.json()
        if rpc.get("method") != "message/send":
            return JSONResponse(rpc_error(rpc.get("id"), -32601, "method not found"))
        if not LANGGRAPH_AVAILABLE:
            return JSONResponse(task_result(
                rpc["id"], "This agent needs LangGraph, which is not installed. Run "
                "`.venv/bin/pip install -r requirements.txt`, then restart `make run`. "
                f"({IMPORT_ERROR})", {"skill": "container-usage"}, state="failed"))
        text = parse_message(rpc)
        use_case = "k8s-usage" if K8S_WORDS.search(text) else "container-usage"
        user_token, tid, model = bearer_token(request), trace_id(request), message_model(rpc)

        def run():
            session = clients[use_case].act_for(user_token, tid, model)
            graph = build_graph(GatewayChatModel(session=session), make_tools(session), use_case)
            final = graph.invoke({"question": text, "calls": [], "steps": 0})
            return session, final

        try:
            session, final = await run_in_threadpool(run)
        except PlatformError as exc:
            return JSONResponse(denied(rpc["id"], exc))
        calls = final.get("calls", [])
        data = {"skill": use_case, "framework": "langgraph", "planner": final.get("planner"),
                "tool_calls": [{"tool": c["tool"], "args": c["args"], "ok": "error" not in c} for c in calls],
                "containers": next((c["result"]["containers"] for c in calls
                                    if c["tool"] == "container_stats" and "result" in c), []),
                "nodes": next((c["result"]["nodes"] for c in calls if c["tool"] == "k8s_nodes" and "result" in c), []),
                "pods": next((c["result"]["pods"] for c in calls if c["tool"] == "k8s_pods" and "result" in c), []),
                "evidence": final.get("evidence", []), "model": final.get("model"),
                "fallbacks": final.get("fallbacks", []), "trace_id": session.trace_id}
        return JSONResponse(task_result(rpc["id"], final.get("answer", ""), data))

    return Starlette(routes=[
        Route("/health", health),
        Route("/.well-known/agent.json", card),
        Route("/a2a", a2a, methods=["POST"]),
    ])
