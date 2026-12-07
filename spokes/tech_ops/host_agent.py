"""Host monitor agent (A2A server): this computer's performance and local-LLM usage.

- Host health: "How is my Mac performing?", "Which processes use the most memory?"
- LLM usage:   "How much memory are my local LLMs using?"

Read-only. Figures are turned into findings here, including totals and
HIGH/OK flags, so the model only explains them and never has to calculate.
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

HOST_SYSTEM = ("You are a performance analyst for this computer. Using only the FINDINGS, summarise CPU, memory, "
               "disk and network utilisation, name the processes using the most CPU and memory, call out anything "
               "marked HIGH, and suggest practical next steps. Quote figures exactly as given; do not calculate "
               "new figures. Be concise.")
LLM_SYSTEM = ("You are a performance analyst for local AI models. Using only the FINDINGS, report how much CPU and "
              "memory each local LLM runtime and loaded model uses, their share of total memory, and whether the "
              "machine has headroom for a larger model. Quote figures exactly as given; do not calculate new "
              "figures. Be concise.")
HIGH = 80.0


def flag(pct) -> str:
    return "HIGH" if pct is not None and pct >= HIGH else "OK"


def host_findings(summary, disk, net, top_cpu, top_mem, processes_first: bool) -> list[str]:
    c, m = summary["cpu"], summary["memory"]
    base = [
        f"- CPU: {c['percent']}% used across {c['cores_logical']} cores, busiest core {c['busiest_core_percent']}%"
        + (f", load average {c['load_average_1_5_15m'][0]} (1 min)" if c.get("load_average_1_5_15m") else "")
        + f" [{flag(c['percent'])}]",
        f"- memory: {m['percent']}% used ({m['used_gb']} of {m['total_gb']} GB), {m['available_gb']} GB available, "
        f"swap {m['swap_used_gb']} GB [{flag(m['percent'])}]",
    ]
    for v in disk["volumes"][:3]:
        base.append(f"- disk {v['mount']}: {v['percent']}% used ({v['used_gb']} of {v['total_gb']} GB), "
                    f"{v['free_gb']} GB free [{flag(v['percent'])}]")
    if disk.get("io"):
        base.append(f"- disk activity: reading {disk['io']['read_mb_s']} MB/s, writing {disk['io']['write_mb_s']} MB/s")
    for n in net["interfaces"][:2]:
        base.append(f"- network {n['interface']}: sending {n['sent_kb_s']} KB/s, receiving {n['recv_kb_s']} KB/s "
                    f"(since boot {n['total_sent_gb']} GB sent, {n['total_recv_gb']} GB received)")
    procs = [f"- top by CPU: " + "; ".join(f"{p['name']} (pid {p['pid']}) {p['cpu_percent']}% CPU, {p['memory_mb']} MB"
                                           for p in top_cpu["processes"][:5]),
             f"- top by memory: " + "; ".join(f"{p['name']} (pid {p['pid']}) {p['memory_mb']} MB "
                                              f"({p['memory_percent']}% of RAM)" for p in top_mem["processes"][:5]),
             f"- processes running: {top_mem['process_count']} (CPU figures are per core: 100% = one full core)"]
    return procs + base if processes_first else base + procs


def llm_findings(llm, summary) -> list[str]:
    lines = [f"- local LLMs use {llm['llm_memory_total_gb']} GB, {llm['llm_share_of_total_memory_percent']}% of "
             f"{llm['total_memory_gb']} GB total memory; {summary['memory']['available_gb']} GB still available"]
    for r in llm["runtimes"]:
        if r["running"]:
            lines.append(f"- {r['runtime']}: running, {r['processes']} processes "
                         f"({', '.join(r.get('process_names', []))}), {r['cpu_percent']}% CPU, "
                         f"{r['memory_gb']} GB memory ({r['share_of_total_memory_percent']}% of total)")
        else:
            lines.append(f"- {r['runtime']}: not running")
    for m in llm["ollama_loaded_models"]:
        lines.append(f"- Ollama model loaded: {m['model']}, {m['size_gb']} GB, {m['in_gpu_memory_gb']} GB in GPU memory")
    for m in llm["lmstudio_loaded_models"]:
        lines.append(f"- LM Studio model loaded: {m['model']}" + (f", {m['quantization']}" if m.get("quantization") else "")
                     + (f", context {m['max_context']}" if m.get("max_context") else ""))
    if not llm["ollama_loaded_models"] and not llm["lmstudio_loaded_models"]:
        lines.append("- no model currently loaded in Ollama or LM Studio")
    lines.append(f"- whole machine: CPU {summary['cpu']['percent']}%, memory {summary['memory']['percent']}% used "
                 f"[{flag(summary['memory']['percent'])}]")
    return lines


def create_app() -> Starlette:
    cfg = load_platform_config()
    agent = cfg["agents"]["host-monitor-agent"]
    clients = {uc: PlatformClient(agent["client_id"], agent["client_secret"], uc) for uc in agent["use_cases"]}
    url = service_url("hostmon_agent")

    async def card(_request):
        return JSONResponse(agent_card(
            "Host monitor", "Live performance of this computer and of its local AI models (read-only)",
            url, [
                {"id": "host-health", "name": "Machine performance",
                 "description": "CPU, memory, disk, network and the heaviest processes", "tags": ["performance"],
                 "examples": ["How is my Mac performing right now?", "Which processes use the most memory?",
                              "Is my disk or network busy?"]},
                {"id": "llm-usage", "name": "Local LLM usage",
                 "description": "CPU and memory used by Ollama, LM Studio and their loaded models", "tags": ["llm"],
                 "examples": ["How much memory are my local LLMs using?",
                              "Do I have room to load a bigger model?"]},
            ]))

    async def a2a(request):
        rpc = await request.json()
        if rpc.get("method") != "message/send":
            return JSONResponse(rpc_error(rpc.get("id"), -32601, "method not found"))
        text = parse_message(rpc)
        llm = bool(re.search(r"\b(llms?|models?|ollama|lm ?studio|gemma|qwen|ai)\b", text, re.IGNORECASE))
        use_case = "llm-usage" if llm else "host-health"
        processes_first = bool(re.search(r"process|app|consum|using the most|heaviest", text, re.IGNORECASE))
        user_token, tid, model = bearer_token(request), trace_id(request), message_model(rpc)

        def run():
            s = clients[use_case].act_for(user_token, tid, model)
            summary = s.tool("hostmon.get_system_summary", {})[1]["result"]
            if use_case == "llm-usage":
                usage = s.tool("hostmon.get_llm_usage", {})[1]["result"]
                lines = llm_findings(usage, summary)
                data = {"llm": usage, "system": summary}
                system = LLM_SYSTEM
            else:
                disk = s.tool("hostmon.get_disk_usage", {})[1]["result"]
                net = s.tool("hostmon.get_network_usage", {})[1]["result"]
                top_cpu = s.tool("hostmon.get_top_processes", {"sort_by": "cpu", "limit": 8})[1]["result"]
                top_mem = s.tool("hostmon.get_top_processes", {"sort_by": "memory", "limit": 8})[1]["result"]
                lines = host_findings(summary, disk, net, top_cpu, top_mem, processes_first)
                data = {"system": summary, "disk": disk, "network": net, "top_cpu": top_cpu["processes"],
                        "top_memory": top_mem["processes"]}
                system = HOST_SYSTEM
            answer = s.chat(f"Question: {text}\nFINDINGS:\n" + "\n".join(lines), system=system, max_tokens=700)
            data.update({"skill": use_case, "evidence": lines})
            return s, answer, data

        try:
            session, answer, data = await run_in_threadpool(run)
        except PlatformError as exc:
            return JSONResponse(denied(rpc["id"], exc))
        data.update({"model": answer["model"], "fallbacks": answer.get("fallbacks", []), "trace_id": session.trace_id})
        return JSONResponse(task_result(rpc["id"], answer["output"], data))

    return Starlette(routes=[
        Route("/health", health),
        Route("/.well-known/agent.json", card),
        Route("/a2a", a2a, methods=["POST"]),
    ])
