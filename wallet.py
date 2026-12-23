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
        with open(key_file) as f:
            data = json.load(f)
        return data["address"], data["private_key"]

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
    with open(key_file, "w") as f:
        json.dump(payload, f, indent=2)

    # Restrict permissions: owner read/write only
    os.chmod(key_file, stat.S_IRUSR | stat.S_IWUSR)

    return address, private_key


def load_address() -> str:
    """Return just the wallet address (no key material exposed)."""
    address, _ = get_or_create_wallet()
    return address
