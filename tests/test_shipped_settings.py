"""What a copy does that is started with the files as shipped: testnet, payments off, one setting to switch them on."""

import importlib
import io
import re
import unittest

from dotenv import dotenv_values

import config
from app_under_test import ROOT, StubFacilitator, start
from test_payment_gate import load_config

COMPOSE = (ROOT / "docker-compose.yml").read_text()


def compose_environment(**env):
    """The settings docker-compose.yml gives the server when `env` is all the host has set."""
    lines = re.findall(r"^      - ([A-Z_]+)=(.*)$", COMPOSE, re.M)
    return {name: filled(value, **env) for name, value in lines}


def filled(value, **env):
    """${NAME:-other} and ${NAME-other} as compose reads them: the second keeps a NAME that is set but empty."""
    return re.sub(r"\$\{(\w+)(:?)-([^}]*)\}",
                  lambda m: m[3] if env.get(m[1]) is None or (m[2] and not env[m[1]]) else env[m[1]], value)


def ports(**env):
    block = re.search(r"^    ports:\n((?:      .*\n)+)", COMPOSE, re.M)[1]
    return [filled(port, **env) for port in re.findall(r'^      - "?([^"\n]+)"?$', block, re.M)]


class ShippedSettings(unittest.TestCase):
    def tearDown(self):
        importlib.reload(config)

    def test_the_compose_file_starts_on_the_testnet_with_payments_off(self):
        shipped = compose_environment()
        self.assertNotIn("${", "".join(shipped.values()))  # control: every setting was read
        cfg = load_config(**shipped)
        self.assertEqual((cfg.NETWORK, cfg.REQUIRE_PAYMENT), ("base-sepolia", False))

    def test_the_example_settings_start_on_the_testnet_with_payments_off(self):
        shipped = dotenv_values(stream=io.StringIO((ROOT / ".env.example").read_text()))
        cfg = load_config(**shipped)
        self.assertEqual((cfg.NETWORK, cfg.REQUIRE_PAYMENT), ("base-sepolia", False))

    def test_only_this_machine_can_reach_a_shipped_copy_until_it_is_opened(self):
        self.assertEqual(ports(), ["127.0.0.1:8402:8402"])
        self.assertEqual(ports(BIND_ADDRESS=""), ["127.0.0.1:8402:8402"])
        self.assertEqual(ports(BIND_ADDRESS="0.0.0.0"), ["0.0.0.0:8402:8402"])
        example = dotenv_values(stream=io.StringIO((ROOT / ".env.example").read_text()))
        self.assertEqual(ports(**example), ["127.0.0.1:8402:8402"])

    def test_an_empty_or_mistyped_value_does_not_switch_payments_off(self):
        for value in ("", "flase"):
            with self.subTest(value):
                self.assertTrue(load_config(**compose_environment(REQUIRE_PAYMENT=value)).REQUIRE_PAYMENT)

    def test_the_limits_of_a_shipped_copy_are_the_ones_in_the_docs(self):
        example = dotenv_values(stream=io.StringIO((ROOT / ".env.example").read_text()))
        for settings in (compose_environment(), example):
            cfg = load_config(**settings)
            self.assertEqual((cfg.MAX_CALLS, cfg.MAX_CALLS_PER_CALLER, cfg.MAX_CHAT_CHARACTERS), (8, 4, 32_000))
            self.assertEqual(cfg.CHAT_MODELS, ("llama3.1:8b",))
        cfg = load_config(**compose_environment(MAX_CALLS="3", CHAT_MODELS="a:1, b", DEFAULT_LLM_MODEL="b"))
        self.assertEqual((cfg.MAX_CALLS, cfg.DEFAULT_LLM_MODEL, cfg.CHAT_MODELS), (3, "b", ("b", "a:1")))

    def test_a_limit_that_is_no_number_refuses_to_start(self):
        for value in ("0", "-1", "many", "1.5"):
            with self.subTest(value), self.assertRaisesRegex(RuntimeError, "MAX_CALLS="):
                load_config(MAX_CALLS=value)

    def test_one_setting_switches_payments_on(self):
        for network in ("base-sepolia", "base"):
            with self.subTest(network):
                cfg = load_config(**compose_environment(REQUIRE_PAYMENT="true", NETWORK=network))
                self.assertEqual((cfg.NETWORK, cfg.REQUIRE_PAYMENT), (network, True))

    def test_a_copy_on_the_main_network_never_becomes_free(self):
        with self.assertRaisesRegex(RuntimeError, "Set REQUIRE_PAYMENT=true"):
            load_config(**compose_environment(NETWORK="base"))

    def test_a_shipped_copy_answers_without_a_payment_and_one_with_payments_on_does_not(self):
        for settings, status in ((compose_environment(), 400), (compose_environment(REQUIRE_PAYMENT="true"), 402)):
            wanted = {name: settings[name] for name in ("NETWORK", "REQUIRE_PAYMENT")}
            with self.subTest(wanted):
                _, client = start(self, StubFacilitator(), **wanted)
                # Never reaches the network: the gate answers first, or the address is refused.
                response = client.post("/api/scrape", json={"url": "ftp://example.com/"})
                self.assertEqual(response.status_code, status)

    def test_the_log_says_at_every_start_whether_payments_are_on(self):
        for value, level, words in (("false", "WARNING", "off, anyone who can reach this server"), ("true", "INFO", "on, every")):
            with self.subTest(value), self.assertLogs("mcp_server", "INFO") as logs:
                start(self, StubFacilitator(), REQUIRE_PAYMENT=value)
            said = [(record.levelname, record.getMessage()) for record in logs.records if "Payments:" in record.getMessage()]
            self.assertEqual([name for name, _ in said], [level])
            self.assertIn(words, said[0][1])


if __name__ == "__main__":
    unittest.main()
