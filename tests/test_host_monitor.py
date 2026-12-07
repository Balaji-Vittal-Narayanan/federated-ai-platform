"""Host performance and local-LLM usage use cases (live figures from the machine running the tests)."""
import requests

from hub.common.a2a import send_message
from spokes.tech_ops import hostmon_server as hm
from spokes.tech_ops.host_agent import flag, llm_findings


def test_tools_return_live_figures():
    s = hm.system_summary()
    assert 0 <= s["cpu"]["percent"] <= 100 and s["memory"]["total_gb"] > 0
    top = hm.top_processes("memory", 5)
    assert top["processes"] and top["processes"][0]["memory_mb"] >= top["processes"][-1]["memory_mb"]
    # Data minimisation: names and figures only.
    assert set(top["processes"][0]) == {"pid", "name", "cpu_percent", "memory_mb", "memory_percent", "threads"}
    assert "volumes" in hm.disk_usage() and "interfaces" in hm.network_usage()


def test_llm_runtime_detection():
    assert hm._runtime_of("ollama") == "Ollama" and hm._runtime_of("ollama_llama_server") == "Ollama"
    assert hm._runtime_of("LM Studio Helper") == "LM Studio" and hm._runtime_of("lms") == "LM Studio"
    assert hm._runtime_of("llama-server") == "llama.cpp / MLX"
    assert hm._runtime_of("lmsd") is None and hm._runtime_of("Safari") is None


def test_llm_findings_report_models_and_share():
    usage = {"llm_memory_total_gb": 6.2, "llm_share_of_total_memory_percent": 38.8, "total_memory_gb": 16.0,
             "runtimes": [{"runtime": "Ollama", "running": True, "processes": 2, "cpu_percent": 12.5, "memory_gb": 6.2,
                           "share_of_total_memory_percent": 38.8}, {"runtime": "LM Studio", "running": False}],
             "ollama_loaded_models": [{"model": "qwen2.5:7b", "size_gb": 5.9, "in_gpu_memory_gb": 5.9}],
             "lmstudio_loaded_models": [{"model": "google/gemma-4-12b-qat", "quantization": "Q4_0", "max_context": 8192}]}
    lines = llm_findings(usage, {"cpu": {"percent": 20.0}, "memory": {"percent": 85.0, "available_gb": 2.4}})
    text = "\n".join(lines)
    assert "6.2 GB, 38.8% of 16.0 GB" in text and "qwen2.5:7b" in text and "gemma-4-12b-qat" in text
    assert "LM Studio: not running" in text and "[HIGH]" in text and flag(79.9) == "OK"


def test_host_agent_end_to_end(platform, login):
    reply = send_message(platform["hostmon_agent"], login("alice"), "Which processes use the most memory?")
    assert reply["data"]["skill"] == "host-health"
    assert reply["text"].startswith("Summary: - top by CPU")         # process findings come first for this question
    assert reply["data"]["top_memory"] and reply["data"]["evidence"]


def test_llm_agent_end_to_end(platform, login):
    reply = send_message(platform["hostmon_agent"], login("carol"), "How much memory are my local LLMs using?")
    assert reply["data"]["skill"] == "llm-usage" and "local LLMs use" in reply["text"]


def test_host_monitor_entitlement(platform, login):
    reply = send_message(platform["hostmon_agent"], login("bob"), "How is my Mac performing?")
    assert reply["error"]["data"]["reason"] == "user_not_entitled"


def test_console_trust_on_live_figures(platform):
    tok = requests.post(f"{platform['console']}/api/login", json={"username": "alice"}, timeout=10).json()["token"]
    reply = requests.post(f"{platform['console']}/api/ask", headers={"authorization": f"Bearer {tok}"}, timeout=60,
                          json={"agent": "host-monitor", "text": "How is my Mac performing right now?"}).json()
    assert reply["trust"]["level"] in ("high", "medium")             # every live figure traces to the tool output
