"""The payment gate fails closed.

Every /api/* call is meant to pay via x402. These tests fail if the gate can be
left open by leaving a variable out, by mistyping its value, or by pointing a
mainnet server at free mode.

Each "off" case has an "on" case beside it: a config that answered False to
everything would pass the "off" cases alone.
"""

import importlib
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import config

ROOT = Path(__file__).resolve().parent.parent


def load_config(**env):
    """Evaluate config.py with exactly this REQUIRE_PAYMENT / NETWORK and no .env file."""
    clean = {k: v for k, v in os.environ.items() if k not in ("REQUIRE_PAYMENT", "NETWORK")}
    clean.update(env)
    with mock.patch.dict(os.environ, clean, clear=True), mock.patch("dotenv.load_dotenv"):
        return importlib.reload(config)


class Gate(unittest.TestCase):
    def tearDown(self):
        importlib.reload(config)  # leave the module as the real environment defines it

    def test_unset_means_payment_required(self):
        self.assertTrue(load_config().REQUIRE_PAYMENT)

    def test_unset_on_mainnet_means_payment_required(self):
        self.assertTrue(load_config(NETWORK="base").REQUIRE_PAYMENT)

    def test_a_typo_or_unknown_value_cannot_open_the_gate(self):
        for value in ("true", "TRUE", "1", "yes", "on", "enabled", "ture", "", " ", "False!"):
            with self.subTest(value=value):
                self.assertTrue(load_config(REQUIRE_PAYMENT=value).REQUIRE_PAYMENT)

    def test_only_an_explicit_false_turns_it_off_and_only_on_the_testnet(self):
        for value in ("false", "False", "FALSE", "0", "no", "off", " false "):
            with self.subTest(value=value):
                cfg = load_config(REQUIRE_PAYMENT=value, NETWORK="base-sepolia")
                self.assertFalse(cfg.REQUIRE_PAYMENT)

    def test_free_mode_on_the_testnet_is_the_default_network_too(self):
        self.assertFalse(load_config(REQUIRE_PAYMENT="false").REQUIRE_PAYMENT)

    def test_mainnet_with_the_gate_off_refuses_to_start(self):
        for value in ("false", "0", "no", "off"):
            with self.subTest(value=value), self.assertRaises(RuntimeError):
                load_config(REQUIRE_PAYMENT=value, NETWORK="base")

    def test_an_unknown_network_with_the_gate_off_refuses_to_start(self):
        with self.assertRaises(RuntimeError):
            load_config(REQUIRE_PAYMENT="false", NETWORK="mainnet")

    def test_mainnet_with_the_gate_on_starts(self):
        cfg = load_config(REQUIRE_PAYMENT="true", NETWORK="base")
        self.assertTrue(cfg.REQUIRE_PAYMENT)
        self.assertEqual(cfg.NETWORK, "base")


class UnpaidRequests(unittest.TestCase):
    """The running app: an unpaid call to a paid route is answered 402 unless free mode was asked for."""

    @classmethod
    def setUpClass(cls):
        from fastapi.testclient import TestClient

        cls.scratch = tempfile.TemporaryDirectory()
        cls.addClassCleanup(cls.scratch.cleanup)
        env = {k: v for k, v in os.environ.items() if k not in ("REQUIRE_PAYMENT", "NETWORK")}
        env.update(
            DB_PATH=str(Path(cls.scratch.name) / "requests.db"),
            WALLET_ADDRESS="0x0000000000000000000000000000000000000001",
            WALLET_PRIVATE_KEY="0x01",
        )
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        cls.addClassCleanup(patcher.stop)
        with mock.patch("dotenv.load_dotenv"):
            cls.server = cls._load_server()
        cls.client = TestClient(cls.server.app)
        cls.client.__enter__()
        cls.addClassCleanup(cls.client.__exit__, None, None, None)

    @staticmethod
    def _load_server():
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

    def post_scrape(self):
        # Never reaches the network: either the gate answers first, or the URL is refused as non-http.
        return self.client.post("/api/scrape", json={"url": "ftp://example.com/"})

    def test_unpaid_call_with_nothing_configured_is_answered_402(self):
        response = self.post_scrape()
        self.assertEqual(response.status_code, 402)
        self.assertEqual(response.json()["accepts"][0]["maxAmountRequired"], "30000")  # $0.03 in USDC units

    def test_health_is_free_and_reports_the_gate(self):
        response = self.client.get("/health")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["require_payment"])

    def test_free_mode_is_still_available_on_the_testnet(self):
        """Control: the 402 above comes from the gate, not from the route always refusing."""
        with mock.patch.object(self.server.config, "REQUIRE_PAYMENT", False):
            response = self.post_scrape()
        self.assertEqual(response.status_code, 400)  # the handler ran and refused the ftp:// URL


if __name__ == "__main__":
    unittest.main()
