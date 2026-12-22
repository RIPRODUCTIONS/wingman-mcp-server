"""The running app for tests: loaded as the Dockerfile lays it out, with a facilitator that never leaves the process."""

import importlib
import importlib.util
import os
import sys
import tempfile
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient
from x402.schemas import SettleResponse, SupportedKind, SupportedResponse, VerifyResponse

ROOT = Path(__file__).resolve().parent.parent
PAY_TO = "0x0000000000000000000000000000000000000001"


class StubFacilitator:
    """Says yes to every payment on the networks it supports, and counts what it is asked."""

    def __init__(self, networks=("eip155:84532",)):
        self.networks = networks
        self.reachable = True
        self.settles = True
        self.supported_calls = 0
        self.verified = []
        self.settled = []

    def get_supported(self):
        self.supported_calls += 1
        if not self.reachable:
            raise ConnectionError("facilitator is down")
        kinds = [SupportedKind(x402_version=2, scheme="exact", network=n) for n in self.networks]
        return SupportedResponse(kinds=kinds)

    async def verify(self, payload, requirements):
        self.verified.append(requirements)
        return VerifyResponse(is_valid=True, payer=payload.payload["authorization"]["from"])

    async def settle(self, payload, requirements):
        if not self.settles:
            return SettleResponse(
                success=False, error_reason="insufficient_funds", transaction="", network=requirements.network
            )
        self.settled.append(requirements)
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
