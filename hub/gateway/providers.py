"""Model providers behind one interface. Adding a provider never changes callers."""
from __future__ import annotations

import os
import re

import requests


class ProviderError(Exception):
    pass


_THINK = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)


def visible_answer(name: str, content: str | None, finish_reason: str | None = None, reasoning: str | None = None) -> str:
    """Strip hidden reasoning; refuse to pass an empty answer off as a success."""
    text = _THINK.sub("", content or "").strip()
    if text:
        return text
    hint = ""
    if reasoning or finish_reason == "length":
        hint = ("; it used its whole token budget on hidden reasoning. Raise the model's reasoning_tokens in "
                "config/platform.yaml, or turn off thinking for this model")
    raise ProviderError(f"{name}: returned an empty answer (finish_reason={finish_reason}){hint}")


def _usage(inp: int, out: int) -> dict:
    return {"input_tokens": int(inp), "output_tokens": int(out)}


class MockProvider:
    """Deterministic and offline. Summarises the lines after a FINDINGS:/CONTEXT: marker."""

    def complete(self, messages: list[dict], max_tokens: int) -> dict:
        prompt = messages[-1]["content"]
        for marker in ("FINDINGS:", "CONTEXT:"):
            if marker in prompt:
                lines = [ln.strip() for ln in prompt.split(marker, 1)[1].splitlines() if ln.strip()]
                body = " ".join(lines[:3])
                text = f"Summary: {body}"
                break
        else:
            text = f"Echo: {prompt[:200]}"
        words = sum(len(m["content"].split()) for m in messages)
        return {"text": text, "usage": _usage(words, len(text.split()))}


class OllamaProvider:
    def __init__(self, base_url: str, model: str):
        self.base_url, self.model = base_url.rstrip("/"), model

    def complete(self, messages, max_tokens):
        try:
            resp = requests.post(f"{self.base_url}/api/chat", timeout=(2, 180), json={
                "model": self.model, "messages": messages, "stream": False,
                "options": {"num_predict": max_tokens}})
            resp.raise_for_status()
        except requests.ConnectionError as exc:
            raise ProviderError(f"ollama: not reachable at {self.base_url} (is `ollama serve` running?)") from exc
        except requests.HTTPError as exc:
            raise ProviderError(f"ollama: {exc.response.status_code} from server (is model {self.model} pulled?)") from exc
        except requests.RequestException as exc:
            raise ProviderError(f"ollama: {exc}") from exc
        data = resp.json()
        text = visible_answer("ollama", data["message"].get("content"), data.get("done_reason"),
                              data["message"].get("thinking"))
        return {"text": text,
                "usage": _usage(data.get("prompt_eval_count", 0), data.get("eval_count", 0))}


class OpenAICompatibleProvider:
    """vLLM, NVIDIA NIM, an internal AI Factory endpoint, or Azure OpenAI-style gateways."""

    def __init__(self, base_url: str, model: str, api_key_env: str | None, name: str = "openai-compatible",
                 reasoning_tokens: int = 0):
        self.base_url, self.model, self.api_key_env, self.name = base_url.rstrip("/"), model, api_key_env, name
        self.reasoning_tokens = int(reasoning_tokens or 0)    # extra room for models that think before answering

    def _headers(self) -> dict:
        if self.api_key_env and os.environ.get(self.api_key_env):
            return {"Authorization": f"Bearer {os.environ[self.api_key_env]}"}
        return {}

    def loaded_models(self) -> list[str]:
        resp = requests.get(f"{self.base_url}/models", headers=self._headers(), timeout=3)
        resp.raise_for_status()
        return [m.get("id") for m in resp.json().get("data", []) if m.get("id")]

    def resolve_model(self) -> str:
        """'auto' means: use the first model the server says is loaded (LM Studio, vLLM)."""
        if self.model and self.model != "auto":
            return self.model
        loaded = [m for m in self.loaded_models() if "embed" not in m.lower()]
        if not loaded:
            raise ProviderError(f"{self.name}: server is running but no chat model is loaded")
        return loaded[0]

    def complete(self, messages, max_tokens):
        if not self.base_url:
            raise ProviderError(f"{self.name}: base_url not configured")
        try:
            model = self.resolve_model()
            resp = requests.post(f"{self.base_url}/chat/completions", headers=self._headers(), timeout=(2, 180),
                                 json={"model": model, "messages": messages,
                                       "max_tokens": max_tokens + self.reasoning_tokens})
            resp.raise_for_status()
        except requests.ConnectionError as exc:
            raise ProviderError(f"{self.name}: not reachable at {self.base_url} (is the server running?)") from exc
        except requests.RequestException as exc:
            raise ProviderError(f"{self.name}: {exc}") from exc
        data = resp.json()
        usage = data.get("usage", {})
        choice = data["choices"][0]
        msg = choice.get("message", {})
        text = visible_answer(self.name, msg.get("content"), choice.get("finish_reason"),
                              msg.get("reasoning_content") or msg.get("reasoning"))
        return {"text": text,
                "usage": _usage(usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0))}


class AnthropicProvider:
    def __init__(self, model: str):
        self.model = model

    def complete(self, messages, max_tokens):
        key = os.environ.get("ANTHROPIC_API_KEY")
        if not key:
            raise ProviderError("anthropic: ANTHROPIC_API_KEY not set")
        system = "\n".join(m["content"] for m in messages if m["role"] == "system")
        chat = [m for m in messages if m["role"] != "system"]
        body = {"model": self.model, "max_tokens": max_tokens, "messages": chat}
        if system:
            body["system"] = system
        try:
            resp = requests.post("https://api.anthropic.com/v1/messages", timeout=(5, 180), json=body,
                                 headers={"x-api-key": key, "anthropic-version": "2023-06-01"})
            resp.raise_for_status()
        except requests.RequestException as exc:
            raise ProviderError(f"anthropic: {exc}") from exc
        data = resp.json()
        text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
        usage = data.get("usage", {})
        return {"text": text, "usage": _usage(usage.get("input_tokens", 0), usage.get("output_tokens", 0))}


def build_provider(spec: dict, name: str = "openai-compatible"):
    kind = spec["provider"]
    if kind == "mock":
        return MockProvider()
    if kind == "ollama":
        return OllamaProvider(spec["base_url"], spec["model"])
    if kind == "openai-compatible":
        return OpenAICompatibleProvider(spec.get("base_url", ""), spec["model"], spec.get("api_key_env"), name,
                                        int(spec.get("reasoning_tokens") or 0))
    if kind == "anthropic":
        return AnthropicProvider(spec["model"])
    raise ValueError(f"unknown provider {kind}")


class Router:
    """Tries allowed models in order; fails over on provider errors."""

    def __init__(self, cfg: dict):
        self.providers = {mid: build_provider(spec, mid) for mid, spec in cfg["models"].items()}

    def complete(self, model_ids: list[str], messages: list[dict], max_tokens: int) -> dict:
        attempts = []
        for mid in model_ids:
            try:
                result = self.providers[mid].complete(messages, max_tokens)
                return {**result, "model": mid, "attempts": attempts + [{"model": mid, "ok": True}]}
            except ProviderError as exc:
                attempts.append({"model": mid, "ok": False, "error": str(exc)[:200]})
        raise ProviderError(f"all models failed: {attempts}")
