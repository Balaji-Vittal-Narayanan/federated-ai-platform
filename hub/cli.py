"""Talk to the platform from a terminal.

    python -m hub.cli agents
    python -m hub.cli ask --user alice --agent tech-ops-incident "Investigate INC0012345"
    python -m hub.cli ask --user bob --agent tech-ops-incident "Investigate INC0012345" --expect-denied
    python -m hub.cli ask ... --json        # raw A2A response
"""
from __future__ import annotations

import argparse
import json
import os
import sys

import requests

from hub.common.a2a import login, send_message
from hub.common.config import load_platform_config, service_url

MOCK_NOTE = ("Note: answered by the built-in mock model, which only summarises the evidence. "
             "Run `make doctor` to see why a real model was not used.")


def _print_agents() -> None:
    agents = requests.get(f"{service_url('registry')}/v1/agents", timeout=10).json()["agents"]
    for a in agents:
        state = "up" if a["reachable"] else "DOWN"
        skills = ", ".join(s["name"] for s in (a.get("card") or {}).get("skills", []))
        print(f"  {a['id']:20s} {state:5s} domain={a['domain']:9s} skills: {skills}")


def _print_reply(reply: dict, expect_denied: bool) -> int:
    if "error" in reply:
        msg = reply["error"]["message"]
        if expect_denied:
            print(f"  Denied, as expected: {msg}")
            return 0
        print(f"  ERROR: {msg}")
        return 1
    if expect_denied:
        print("  UNEXPECTED: the request was allowed but should have been denied.")
        return 1
    data = reply.get("data") or {}
    print(f"  Answer: {reply['text']}")
    if data.get("sources"):
        print("  Sources: " + ", ".join(sorted({f"{s['doc_id']} v{s['version']}" for s in data["sources"]})))
    print(f"  Model: {data.get('model')}   Trace: {data.get('trace_id')}")
    for fb in data.get("fallbacks", []):
        print(f"  Skipped {fb['model']}: {fb.get('error', '')[:110]}")
    if data.get("model") == "mock-small":
        print(f"  {MOCK_NOTE}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("agents")
    sub.add_parser("tools")
    ask = sub.add_parser("ask")
    ask.add_argument("--user", required=True)
    ask.add_argument("--agent", required=True, help="agent id from `agents`")
    ask.add_argument("--expect-denied", action="store_true", help="succeed only if access is refused")
    ask.add_argument("--json", action="store_true", help="print the raw A2A response")
    ask.add_argument("--model", help="ask for a specific model, e.g. claude or qwen-local (policy still applies)")
    ask.add_argument("text")
    args = parser.parse_args()

    if args.cmd == "agents":
        _print_agents()
        return 0
    if args.cmd == "tools":
        print(json.dumps(requests.get(f"{service_url('registry')}/v1/tools", timeout=10).json(), indent=2))
        return 0

    agents = list(load_platform_config()["agents"].values())   # URLs as seen from this machine
    agent = next((a for a in agents if a["id"] == args.agent), None)
    if agent is None:
        print(f"unknown agent {args.agent}; try: {[a['id'] for a in agents]}")
        return 2
    token = login(service_url("idp"), args.user, os.environ.get("DEV_PASSWORD", "dev-password"))
    reply = send_message(agent["url"], token, args.text, model=args.model)
    if args.json:
        print(json.dumps(reply, indent=2))
        return 0
    return _print_reply(reply, args.expect_denied)


if __name__ == "__main__":
    sys.exit(main())
