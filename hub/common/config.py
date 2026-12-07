"""Loads hub + domain configuration and resolves service URLs."""
from __future__ import annotations

import os
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    """Read KEY=value lines from .env so `make run` picks up your settings. Real env vars win."""
    path = ROOT / ".env"
    if os.environ.get("PLATFORM_SKIP_DOTENV") or not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


_load_dotenv()

DEFAULT_PORTS = {
    "idp": 8100,
    "gateway": 8101,
    "registry": 8102,
    "rag": 8103,
    "techops_mcp": 8104,
    "techops_agent": 8105,
    "clients_agent": 8106,
    "console": 8107,
    "fincrime_mcp": 8108,
    "fincrime_agent": 8109,
    "hostmon_mcp": 8110,
    "hostmon_agent": 8111,
    "docker_mcp": 8112,
    "docker_agent": 8113,
    "k8s_mcp": 8114,
}

_VAR = re.compile(r"\$\{([A-Z0-9_]+)(?::-([^}]*))?\}")


def config_dir() -> Path:
    return Path(os.environ.get("PLATFORM_CONFIG_DIR", ROOT / "config"))


def data_dir() -> Path:
    return Path(os.environ.get("PLATFORM_DATA_DIR", ROOT / "data"))


def var_dir() -> Path:
    path = Path(os.environ.get("PLATFORM_VAR_DIR", ROOT / "var"))
    path.mkdir(parents=True, exist_ok=True)
    return path


def service_url(name: str) -> str:
    return os.environ.get(f"{name.upper()}_URL", f"http://127.0.0.1:{DEFAULT_PORTS[name]}")


def _expand(value):
    if isinstance(value, str):
        # Like a shell's ${VAR:-default}: an empty value counts as unset (Docker's env_file passes empty lines through).
        return _VAR.sub(lambda m: os.environ.get(m.group(1)) or (m.group(2) or ""), value)
    if isinstance(value, list):
        return [_expand(v) for v in value]
    if isinstance(value, dict):
        return {k: _expand(v) for k, v in value.items()}
    return value


def _read(path: Path) -> dict:
    with open(path, encoding="utf-8") as fh:
        return _expand(yaml.safe_load(fh) or {})


def load_platform_config() -> dict:
    """Hub config plus every domain (spoke) file, flattened for lookups."""
    cfg = _read(config_dir() / "platform.yaml")
    cfg["domains"], cfg["use_cases"], cfg["agents"] = {}, {}, {}
    for path in sorted((config_dir() / "domains").glob("*.yaml")):
        dom = _read(path)
        name = dom["domain"]
        cfg["domains"][name] = dom
        for uc_id, uc in (dom.get("use_cases") or {}).items():
            if uc_id in cfg["use_cases"]:
                raise ValueError(f"use case {uc_id} registered by two domains")
            tier = cfg["risk_tiers"][uc["risk_tier"]]
            cfg["use_cases"][uc_id] = {**uc, "id": uc_id, "domain": name, "tier": tier}
        for agent_id, agent in (dom.get("agents") or {}).items():
            cfg["agents"][agent["client_id"]] = {**agent, "id": agent_id, "domain": name}
    return cfg


def load_users() -> dict:
    return _read(config_dir() / "users.yaml")
