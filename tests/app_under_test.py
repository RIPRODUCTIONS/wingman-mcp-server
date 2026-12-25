"""The running app for tests: loaded as the Dockerfile lays it out, with a facilitator that never leaves the process."""

import importlib
import importlib.util
import os
import socket
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock

import uvicorn
from fastapi.testclient import TestClient
from x402.schemas import SettleResponse, SupportedKind, SupportedResponse, VerifyResponse

ROOT = Path(__file__).resolve().parent.parent
NOWHERE = "http://127.0.0.1:9"  # a closed port: a developer's own ComfyUI or Ollama must never get a test's job
PAY_TO = "0x0000000000000000000000000000000000000001"


class StubFacilitator:
    """Says yes to every payment on the networks it supports, once each, and counts what it is asked."""

    def __init__(self, networks=("eip155:84532",)):
        self.networks = networks
        self.reachable = True
        self.verify_answer = None  # a VerifyResponse, or an exception to raise, in place of "valid"
        self.settle_answer = None  # a SettleResponse, or an exception to raise, in place of "settled"
        self.supported_calls = 0
        self.verified = []
        self.settled = []
        self.used = set()  # nonces the chain has taken: they outlive any one server process
        self.used_reason = "nonce_already_used"

    def get_supported(self):
        self.supported_calls += 1
        if not self.reachable:
            raise ConnectionError("facilitator is down")
        kinds = [SupportedKind(x402_version=2, scheme="exact", network=n) for n in self.networks]
        return SupportedResponse(kinds=kinds)

    async def verify(self, payload, requirements):
        self.verified.append(requirements)
        if isinstance(self.verify_answer, Exception):
            raise self.verify_answer
        if self.verify_answer:
            return self.verify_answer
        if payload.payload["authorization"]["nonce"] in self.used:
            return VerifyResponse(is_valid=False, invalid_reason=self.used_reason)
        return VerifyResponse(is_valid=True, payer=payload.payload["authorization"]["from"])

    async def settle(self, payload, requirements):
        if isinstance(self.settle_answer, Exception):
            raise self.settle_answer
        if self.settle_answer:
            return self.settle_answer
        self.settled.append(requirements)
        self.used.add(payload.payload["authorization"]["nonce"])
        return SettleResponse(success=True, transaction="0xabc", network=requirements.network)


def load_server():
    # The repo root is the mcp_server package (it uses relative imports), as in the Dockerfile.
    for name in [n for n in sys.modules if n == "mcp_server" or n.startswith("mcp_server.")]:
        del sys.modules[name]
    spec = importlib.util.spec_from_file_location(
        "mcp_server", ROOT / "__init__.py", submodule_search_locations=[str(ROOT)]
    )
    package = importlib.util.module_from_spec(spec)
    sys.modules["mcp_server"] = package
    spec.loader.exec_module(package)
    return importlib.import_module("mcp_server.server")


def start(test_case, facilitator, **settings):
    """Start the app for one test, or for a class if given the class. Returns (server module, client)."""
    cleanup = test_case.addClassCleanup if isinstance(test_case, type) else test_case.addCleanup
    scratch = tempfile.TemporaryDirectory()
    cleanup(scratch.cleanup)
    env = {k: v for k, v in os.environ.items() if k not in ("REQUIRE_PAYMENT", "NETWORK", "FACILITATOR_URL")}
    env.update(
        DB_PATH=str(Path(scratch.name) / "requests.db"),
        WALLET_ADDRESS=PAY_TO,
        WALLET_PRIVATE_KEY="0x01",
        COMFYUI_URL=NOWHERE,
        OLLAMA_URL=NOWHERE,
        LITELLM_URL=NOWHERE,
        **settings,
    )
    patcher = mock.patch.dict(os.environ, env, clear=True)
    patcher.start()
    cleanup(patcher.stop)
    with mock.patch("dotenv.load_dotenv"):
        server = load_server()
    stub = mock.patch.object(sys.modules["mcp_server.payments"], "HTTPFacilitatorClient", lambda _config: facilitator)
    stub.start()
    cleanup(stub.stop)
    client = TestClient(server.app)
    client.__enter__()
    cleanup(client.__exit__, None, None, None)
    return server, client


def serve(test_case, server):
    """Run an app that start() has loaded under uvicorn, on a real port of this machine. Returns the port."""
    listener = socket.create_server(("127.0.0.1", 0))
    running = uvicorn.Server(uvicorn.Config(server.app, lifespan="off", log_config=None))
    thread = threading.Thread(target=running.run, args=([listener],), daemon=True)
    thread.start()

    def stop():
        running.should_exit = running.force_exit = True
        thread.join(10)
        listener.close()

    test_case.addCleanup(stop)
    deadline = time.monotonic() + 10
    while not running.started:
        if time.monotonic() > deadline:
            raise RuntimeError("uvicorn did not start")
        time.sleep(0.01)
    return listener.getsockname()[1]
