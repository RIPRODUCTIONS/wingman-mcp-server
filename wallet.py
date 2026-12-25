"""
Wallet management for the x402 MCP server.

Generates a new Ethereum keypair on first run and persists it to
WALLET_KEY_FILE (default: mcp_server/data/wallet.json).

The private key is stored with mode 0o600. Never committed — add
data/wallet.json to .gitignore.

Usage:
    from mcp_server.wallet import get_or_create_wallet
    address, private_key = get_or_create_wallet()
"""
import json
import os
import stat
import time
from pathlib import Path

from eth_account import Account
from eth_utils import is_address, is_checksum_address

from . import config


def get_or_create_wallet() -> tuple[str, str]:
    """
    Return (address, private_key_hex).

    Priority:
      1. WALLET_ADDRESS env var. WALLET_PRIVATE_KEY is optional: the server only
         receives, so without it the returned key is empty.
      2. Persisted wallet.json
      3. Generate fresh keypair and persist
    """
    env_addr = os.environ.get("WALLET_ADDRESS", "").strip()
    env_key  = os.environ.get("WALLET_PRIVATE_KEY", "")
    if env_addr:
        # Never fall through to another wallet: payments would go where the owner is not looking.
        # An address in one letter case carries no checksum; a mixed one must match its own.
        digits = env_addr[2:]
        plain = digits in (digits.lower(), digits.upper())
        if not (env_addr.startswith("0x") and is_address(env_addr) and (plain or is_checksum_address(env_addr))):
            raise ValueError("WALLET_ADDRESS is not a wallet address: expected 0x and 40 hex digits, checksum intact")
        return env_addr, env_key
    if env_key:
        raise ValueError("WALLET_PRIVATE_KEY is set without WALLET_ADDRESS: set the address to be paid at")

    key_file = Path(config.WALLET_KEY_FILE)
    key_file.parent.mkdir(parents=True, exist_ok=True)

    if key_file.exists():
        return _read(key_file)

    # Generate new wallet
    Account.enable_unaudited_hdwallet_features()
    acct = Account.create()
    private_key = acct.key.hex()
    address     = acct.address

    payload = {
        "address":     address,
        "private_key": private_key,
        "network":     config.NETWORK,
        "warning":     "Keep private_key secret. Never commit this file.",
    }
    try:
        # Owner-only from the first byte. O_EXCL: of several workers starting at once one makes the
        # wallet and the others use it, so nobody is paid at an address whose key was overwritten.
        fd = os.open(key_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, stat.S_IRUSR | stat.S_IWUSR)
    except FileExistsError:
        return _read(key_file)
    with os.fdopen(fd, "w") as f:
        json.dump(payload, f, indent=2)

    return address, private_key


def _read(key_file: Path) -> tuple[str, str]:
    """The saved wallet. Waits up to a second, in case another worker is writing it right now."""
    for attempt in range(20):
        try:
            data = json.loads(key_file.read_text())
            break
        except json.JSONDecodeError:
            if attempt == 19:
                raise
            time.sleep(0.05)
    return data["address"], data["private_key"]


def load_address() -> str:
    """Return just the wallet address (no key material exposed)."""
    address, _ = get_or_create_wallet()
    return address
