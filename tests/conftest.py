import os
import socket
import tempfile

import pytest
import requests


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


# Isolated, offline test environment: own ports, temp state, no real model keys.
os.environ["PLATFORM_SKIP_DOTENV"] = "1"          # tests never use your real keys or models
_VAR = tempfile.mkdtemp(prefix="fai-test-")
os.environ["PLATFORM_VAR_DIR"] = _VAR
os.environ.pop("ANTHROPIC_API_KEY", None)
os.environ["AI_FACTORY_URL"] = ""
os.environ["LMSTUDIO_URL"] = f"http://127.0.0.1:{_free_port()}/v1"   # nothing listens here either
os.environ["OLLAMA_URL"] = f"http://127.0.0.1:{_free_port()}"   # nothing listens: forces failover to mock
for name in ("idp", "gateway", "registry", "rag", "techops_mcp", "techops_agent", "clients_agent",
             "fincrime_mcp", "fincrime_agent", "hostmon_mcp", "hostmon_agent", "docker_mcp", "docker_agent",
             "k8s_mcp", "console"):
    os.environ[f"{name.upper()}_URL"] = f"http://127.0.0.1:{_free_port()}"
os.environ["DOCKER_HOST"] = f"unix://{_VAR}/docker.sock"       # a stand-in Docker engine (tests/fake_docker.py)
os.environ["KUBECTL"] = os.path.join(os.path.dirname(__file__), "fake_kubectl.py")   # a stand-in kubectl
os.environ.pop("KUBE_CONTEXT", None)
os.environ.pop("FAKE_K8S_METRICS", None)


@pytest.fixture(scope="session")
def platform():
    from hub.services import start_all
    from tests.fake_docker import start as start_fake_docker

    docker = start_fake_docker(os.environ["DOCKER_HOST"][len("unix://"):])
    group = start_all()
    yield {name: os.environ[f"{name.upper()}_URL"] for name in
           ("idp", "gateway", "registry", "rag", "techops_mcp", "techops_agent", "clients_agent",
            "fincrime_mcp", "fincrime_agent", "hostmon_mcp", "hostmon_agent", "docker_mcp", "docker_agent",
            "k8s_mcp", "console")}
    group.stop()
    docker.should_exit = True


@pytest.fixture(scope="session")
def login(platform):
    def _login(user: str) -> str:
        r = requests.post(f"{platform['idp']}/token", json={"username": user, "password": "dev-password"}, timeout=5)
        r.raise_for_status()
        return r.json()["access_token"]
    return _login


@pytest.fixture(scope="session")
def exchange(platform, login):
    from hub.common.config import load_platform_config

    agents = load_platform_config()["agents"]

    def _exchange(user: str, client_id: str, use_case: str):
        a = agents[client_id]
        return requests.post(f"{platform['idp']}/token/exchange", timeout=5, json={
            "subject_token": login(user), "client_id": client_id,
            "client_secret": a["client_secret"], "use_case": use_case})
    return _exchange
