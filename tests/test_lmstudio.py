"""LM Studio support, tested against a stand-in server that speaks the same API."""
import os
from urllib.parse import urlparse

import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from hub.common.a2a import send_message
from hub.common.http import health
from hub.common.runner import ServiceGroup


def fake_lmstudio():
    async def models(_r):
        return JSONResponse({"data": [{"id": "text-embedding-nomic"}, {"id": "llama-3.2-3b-instruct"}]})

    async def chat(request):
        body = await request.json()
        prompt = body["messages"][-1]["content"]
        if "THINKS-TOO-LONG" in prompt:      # a thinking model that runs out of budget before answering
            return JSONResponse({"choices": [{"finish_reason": "length",
                                              "message": {"content": "", "reasoning_content": "Let me think..."}}]})
        content = f"[{body['model']} max_tokens={body['max_tokens']}] Customers have 60 days."
        if "SHOWS-THINKING" in prompt:
            content = "<think>internal notes</think>" + content
        return JSONResponse({"choices": [{"finish_reason": "stop", "message": {"content": content}}],
                             "usage": {"prompt_tokens": 10, "completion_tokens": 5}})
    return Starlette(routes=[Route("/health", health), Route("/v1/models", models),
                             Route("/v1/chat/completions", chat, methods=["POST"])])


@pytest.fixture(scope="module")
def lmstudio(platform):
    group = ServiceGroup()
    group.start("lmstudio", fake_lmstudio(), urlparse(os.environ["LMSTUDIO_URL"]).port)
    yield
    group.stop()


def test_doctor_detects_loaded_model(lmstudio):
    from hub.common.config import load_platform_config
    from hub.doctor import check
    ok, msg = check("lmstudio", load_platform_config()["models"]["lmstudio"])
    assert ok and "llama-3.2-3b-instruct" in msg          # embedding models are skipped


def test_lmstudio_answers_when_chosen(platform, login, lmstudio):
    reply = send_message(platform["clients_agent"], login("bob"), "How many days to raise a card dispute?", model="lmstudio")
    assert reply["data"]["model"] == "lmstudio" and reply["text"].startswith("[llama-3.2-3b-instruct")
    assert "max_tokens=" in reply["text"] and "max_tokens=512" not in reply["text"]   # extra room for reasoning


def test_lmstudio_allowed_for_confidential_data(platform, login, lmstudio):
    reply = send_message(platform["techops_agent"], login("alice"), "Investigate INC0012345", model="lmstudio")
    assert reply["data"]["model"] == "lmstudio"          # in-house, so residency allows it


def test_doctor_explains_when_lmstudio_is_off():
    from hub.doctor import check
    ok, msg = check("lmstudio", {"provider": "openai-compatible", "base_url": "http://127.0.0.1:9/v1", "model": "auto",
                                 "setup_hint": "Open LM Studio and start the server.", "hosting": "in-house"})
    assert not ok and "start the server" in msg


def test_empty_answer_from_thinking_model_is_an_error(platform, login, lmstudio):
    reply = send_message(platform["clients_agent"], login("bob"), "THINKS-TOO-LONG dispute days?", model="lmstudio")
    assert reply["error"]["data"]["reason"] == "model_unavailable"
    assert "empty answer" in reply["error"]["message"] and "hidden reasoning" in reply["error"]["message"]


def test_hidden_reasoning_is_stripped(platform, login, lmstudio):
    reply = send_message(platform["clients_agent"], login("bob"), "SHOWS-THINKING dispute days?", model="lmstudio")
    assert "<think>" not in reply["text"] and "internal notes" not in reply["text"]


def test_empty_answer_is_low_trust():
    from hub.evaluation.trust import assess
    r = assess("", ["- Ollama: not running"])
    assert r["level"] == "low" and "no answer text" in r["summary"]
