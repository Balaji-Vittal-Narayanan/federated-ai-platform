"""Runs several Starlette apps in one process (local dev and tests)."""
from __future__ import annotations

import logging
import threading
import time

import requests
import uvicorn


class ServiceGroup:
    def __init__(self):
        self.servers: list[tuple[str, uvicorn.Server, threading.Thread, int]] = []

    def start(self, name: str, app, port: int, host: str = "127.0.0.1") -> None:
        config = uvicorn.Config(app, host=host, port=port, log_level="warning", lifespan="off")
        server = uvicorn.Server(config)
        thread = threading.Thread(target=server.run, name=name, daemon=True)
        thread.start()
        self.servers.append((name, server, thread, port))
        deadline = time.time() + 15
        while time.time() < deadline:
            try:
                if requests.get(f"http://{host}:{port}/health", timeout=1).ok:
                    logging.info("%s ready on :%s", name, port)
                    return
            except requests.RequestException:
                time.sleep(0.05)
        raise RuntimeError(f"{name} did not start on port {port}")

    def stop(self) -> None:
        for _, server, thread, _ in self.servers:
            server.should_exit = True
        for _, _, thread, _ in self.servers:
            thread.join(timeout=5)
        self.servers.clear()
