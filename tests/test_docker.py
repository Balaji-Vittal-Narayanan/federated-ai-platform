"""Docker tool server (against a stand-in engine) and the LangGraph Docker agent."""
import os

import pytest

from hub.common.a2a import send_message
from spokes.tech_ops import docker_server as ds
from spokes.tech_ops.docker_agent import LANGGRAPH_AVAILABLE, findings_from, keyword_plan, parse_choice


@pytest.fixture(scope="module")
def docker(platform):
    return ds.DockerClient(os.environ["DOCKER_HOST"])


def test_engine_and_containers(docker):
    info = ds.docker_info(docker)
    assert info["cpus"] == 8 and info["memory_gb"] == 8.0 and info["containers_running"] == 2
    names = [c["name"] for c in ds.list_containers(docker)["containers"]]
    assert names == ["postgres-db", "redis-cache"]
    assert "old-job" in [c["name"] for c in ds.list_containers(docker, include_stopped=True)["containers"]]


def test_per_container_usage(docker):
    stats = ds.container_stats(docker)
    pg = stats["containers"][0]
    assert pg["name"] == "postgres-db" and pg["cpu_percent"] == 72.0          # 9M/100M x 8 cores x 100
    assert pg["memory_mb"] == 900.0 and pg["memory_percent"] == 87.9          # page cache excluded
    assert pg["net_rx_mb"] == 5.0 and pg["block_read_mb"] == 3.0 and pg["pids"] == 12
    assert stats["total_cpu_percent"] == 80.0 and stats["total_memory_mb"] == 940.0


def test_inspect_never_leaks_environment(docker):
    out = ds.inspect_container(docker, "postgres-db")
    assert out["health"] == "healthy" and out["restart_count"] == 2
    assert "secret" not in str(out) and "Env" not in out
    with pytest.raises(ValueError):
        ds.inspect_container(docker, "../../info")


def test_clear_message_when_docker_is_off():
    with pytest.raises(ds.DockerUnavailable, match="Is Docker running|no Docker socket"):
        ds.docker_info(ds.DockerClient("unix:///nonexistent/docker.sock"))


def test_findings_flag_heavy_containers(docker):
    lines = findings_from([{"tool": "container_stats", "args": {}, "result": ds.container_stats(docker)}])
    assert any(l.startswith("- usage postgres-db") and l.endswith("[HIGH]") for l in lines)
    assert any(l.startswith("- usage redis-cache") and l.endswith("[OK]") for l in lines)


def test_planning_helpers():
    assert parse_choice('Sure: {"calls": [{"tool": "container_stats"}, {"tool": "rm_rf"}], "done": false}') == (
        [{"tool": "container_stats", "args": {}}], False)
    assert parse_choice("no json here") is None
    plan = keyword_plan("Show health of container postgres-db", set())
    assert {"tool": "inspect_container", "args": {"name": "postgres-db"}} in plan


@pytest.mark.skipif(LANGGRAPH_AVAILABLE, reason="only when LangGraph is missing")
def test_agent_explains_missing_langgraph(platform, login):
    reply = send_message(platform["docker_agent"], login("alice"), "Which containers are running?")
    assert reply["state"] == "failed" and "pip install -r requirements.txt" in reply["text"]


@pytest.mark.skipif(not LANGGRAPH_AVAILABLE, reason="needs LangGraph")
def test_langgraph_agent_end_to_end(platform, login):
    reply = send_message(platform["docker_agent"], login("alice"), "Which containers are running and how much do they use?")
    d = reply["data"]
    assert reply["state"] == "completed" and d["framework"] == "langgraph"
    assert d["planner"] == "keyword fallback"                  # the placeholder model can't plan, so keywords do
    assert {c["tool"] for c in d["tool_calls"]} >= {"docker_info", "container_stats"}
    assert d["containers"][0]["name"] == "postgres-db" and "docker engine" in reply["text"]


@pytest.mark.skipif(not LANGGRAPH_AVAILABLE, reason="needs LangGraph")
def test_langgraph_agent_respects_entitlement(platform, login):
    reply = send_message(platform["docker_agent"], login("bob"), "Which containers are running?")
    assert reply["error"]["data"]["reason"] == "user_not_entitled"


@pytest.mark.skipif(not LANGGRAPH_AVAILABLE, reason="needs LangGraph")
def test_langgraph_loop_follows_the_model(platform):
    """A scripted model: asks for stats, then inspects the heavy container, then stops."""
    from spokes.tech_ops.docker_agent import GatewayChatModel, build_graph, make_tools

    class Script:
        def __init__(self):
            self.replies = ['{"calls": [{"tool": "container_stats", "args": {}}], "done": false}',
                            '{"calls": [{"tool": "inspect_container", "args": {"name": "postgres-db"}}], "done": false}',
                            '{"calls": [], "done": true}',
                            "postgres-db is the heaviest container."]
            self.tools = []

        def chat(self, prompt, system=None, max_tokens=512):
            return {"output": self.replies.pop(0), "model": "scripted", "fallbacks": []}

        def tool(self, name, args):
            self.tools.append(name)
            fn = getattr(ds, name.split(".", 1)[1])
            return 200, {"result": fn(ds.DockerClient(os.environ["DOCKER_HOST"]), **args)}

    s = Script()
    final = build_graph(GatewayChatModel(session=s), make_tools(s)).invoke({"question": "q", "calls": [], "steps": 0})
    assert s.tools == ["docker.container_stats", "docker.inspect_container"]
    assert final["answer"] == "postgres-db is the heaviest container." and final["planner"] == "model"
    assert any("details postgres-db" in l for l in final["evidence"])
