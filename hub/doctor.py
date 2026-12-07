"""Check which models the gateway can reach, and say how to fix the ones it can't.

    python -m hub.doctor     (or: make doctor)
"""
from __future__ import annotations

import os
import sys

import requests

from hub.common.config import load_platform_config


def check(model_id: str, spec: dict) -> tuple[bool, str]:
    kind = spec["provider"]
    if kind == "mock":
        return True, "always available (placeholder: summarises evidence, no reasoning)"
    if kind == "ollama":
        base = spec["base_url"].rstrip("/")
        try:
            tags = requests.get(f"{base}/api/tags", timeout=3).json().get("models", [])
        except requests.RequestException:
            return False, f"Ollama not reachable at {base}. Start it with `ollama serve` (or open the Ollama app)."
        names = {t.get("name") for t in tags} | {t.get("model") for t in tags}
        if spec["model"] not in names:
            have = ", ".join(sorted(n for n in names if n)) or "none"
            return False, f"Ollama is running but model {spec['model']} is not pulled. Run `ollama pull {spec['model']}` (installed: {have})."
        return True, f"Ollama at {base}, model {spec['model']}"
    if kind == "openai-compatible":
        from hub.gateway.providers import OpenAICompatibleProvider
        hint = spec.get("setup_hint", "")
        if not spec.get("base_url"):
            return False, "not configured (set AI_FACTORY_URL in .env to use an in-house endpoint)"
        prov = OpenAICompatibleProvider(spec["base_url"], spec["model"], spec.get("api_key_env"), model_id)
        try:
            loaded = prov.loaded_models()
        except requests.RequestException as exc:
            return False, f"not reachable at {spec['base_url']} ({exc.__class__.__name__}). {hint}".strip()
        chat = [m for m in loaded if "embed" not in m.lower()]
        if spec["model"] in ("", "auto"):
            if not chat:
                return False, f"server is running at {spec['base_url']} but no chat model is loaded. {hint}".strip()
            return True, f"{spec['base_url']}, using loaded model {chat[0]}" + (f" (also loaded: {', '.join(chat[1:])})" if chat[1:] else "")
        if loaded and spec["model"] not in loaded:
            return False, f"model {spec['model']} is not loaded; loaded: {', '.join(loaded) or 'none'}"
        return True, f"{spec['base_url']}, model {spec['model']}"
    if kind == "anthropic":
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            return False, "not configured (set ANTHROPIC_API_KEY in .env, then restart `make run`)"
        try:
            resp = requests.get("https://api.anthropic.com/v1/models?limit=100", timeout=5,
                                headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
        except requests.RequestException as exc:
            return False, f"cannot reach api.anthropic.com ({exc.__class__.__name__}); check network or proxy"
        if resp.status_code == 401:
            return False, "API key rejected (401). Create a new key in the Anthropic Console."
        if not resp.ok:
            return False, f"Anthropic API returned {resp.status_code}"
        ids = [m.get("id") for m in resp.json().get("data", [])]
        if ids and spec["model"] not in ids:
            return False, f"model {spec['model']} not available to this key; set ANTHROPIC_MODEL to one of: {', '.join(ids[:6])}"
        return True, f"API key valid, model {spec['model']}"
    return False, f"unknown provider {kind}"


def main() -> int:
    cfg = load_platform_config()
    status = {}
    print("Models")
    for mid, spec in cfg["models"].items():
        ok, msg = check(mid, spec)
        status[mid] = ok
        print(f"  {'OK  ' if ok else 'MISS'} {mid:12s} [{spec['hosting']}] {msg}")
    print("\nWhich model each use case will use")
    real = True
    for uc in cfg["use_cases"].values():
        allowed = [m for m in uc["models"]
                   if cfg["models"][m]["hosting"] in cfg["data_classifications"][uc["data_classification"]]["allowed_hosting"]]
        chosen = next((m for m in allowed if status[m]), None)
        print(f"  {uc['id']:14s} ({uc['data_classification']}): {chosen}   allowed: {', '.join(allowed)}")
        real = real and chosen not in (None, "mock-small")
    if not real:
        print("\nAt least one use case will fall back to mock-small. Fix the MISS lines above, then restart `make run`.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
