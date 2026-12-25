"""The address the owner sets is the address that is paid."""

import os
import stat
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
from app_under_test import PAY_TO, load_server  # noqa: E402

CHECKSUMMED = "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913"


class Wallet(unittest.TestCase):
    def setUp(self):
        load_server()
        self.wallet = sys.modules["mcp_server.wallet"]
        self.config = sys.modules["mcp_server.config"]
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.file = Path(folder.name) / "wallet.json"
        patch = mock.patch.object(self.config, "WALLET_KEY_FILE", str(self.file))
        patch.start()
        self.addCleanup(patch.stop)

    def load(self, **env):
        clean = {k: v for k, v in os.environ.items() if not k.startswith("WALLET_")}
        with mock.patch.dict(os.environ, {**clean, **env}, clear=True):
            return self.wallet.load_address()

    def test_an_address_on_its_own_is_the_one_paid(self):
        self.assertEqual(self.load(WALLET_ADDRESS=PAY_TO), PAY_TO)
        self.assertFalse(self.file.exists(), "a second wallet was made")

    def test_a_set_address_beats_a_wallet_made_earlier(self):
        made = self.load()
        self.assertEqual(self.load(), made)
        self.assertEqual(self.load(WALLET_ADDRESS=f" {CHECKSUMMED} "), CHECKSUMMED)

    def test_an_address_in_one_letter_case_is_accepted(self):
        for address in (CHECKSUMMED.lower(), "0x" + CHECKSUMMED[2:].upper()):
            with self.subTest(address):
                self.assertEqual(self.load(WALLET_ADDRESS=address), address)

    def test_a_mistyped_address_stops_the_server(self):
        for bad in ("0x123", "not-an-address", CHECKSUMMED[2:], CHECKSUMMED[:-1] + "4", CHECKSUMMED.replace("fCD6", "FCD6")):
            with self.subTest(bad), self.assertRaisesRegex(ValueError, "WALLET_ADDRESS"):
                self.load(WALLET_ADDRESS=bad)
        self.assertFalse(self.file.exists())

    def test_a_key_without_its_address_stops_the_server(self):
        with self.assertRaisesRegex(ValueError, "WALLET_ADDRESS"):
            self.load(WALLET_PRIVATE_KEY="0x01")

    def test_workers_starting_together_are_all_paid_at_the_wallet_that_was_kept(self):
        """Each worker made its own and the last to write won: the others were paid at a lost key."""
        together = threading.Barrier(4)
        real = self.wallet.Account.create

        def create():
            together.wait(5)  # every worker has looked for the file and found none
            return real()

        paid_at = []
        with mock.patch.object(self.wallet.Account, "create", create):
            workers = [threading.Thread(target=lambda: paid_at.append(self.wallet.load_address())) for _ in range(4)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()
        self.assertEqual(paid_at, [self.load()] * 4)

    def test_the_key_file_is_never_readable_by_others(self):
        modes = []
        real = self.wallet.json.dump

        def dump(payload, f, **kwargs):
            modes.append(stat.S_IMODE(os.fstat(f.fileno()).st_mode))
            return real(payload, f, **kwargs)

        with mock.patch.object(self.wallet.json, "dump", dump):
            self.load()
        self.assertEqual(modes, [0o600])


if __name__ == "__main__":
    unittest.main()
