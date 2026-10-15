"""Fixed-price Chainlink-style feed, installed with ``anvil_setCode``.

A real aggregator is frozen at the fork block anyway — no publisher pushes
updates to a local node — so a feed the test controls is strictly more useful,
and it needs no Solidity toolchain: the runtime bytecode is assembled here.

The stub answers EVERY call with the same 160 bytes. That covers both methods
the oracle uses, because ``decimals()`` decodes only the first returned word:
that word is ``roundId``, so ``roundId`` carries the decimals (Solidity range-
checks it as ``uint8``, hence values up to 255 only), while
``latestRoundData()`` decodes all five. No selector dispatch needed.

Test-only — never import outside ``tests/``.
"""

from __future__ import annotations

from eth_abi.abi import encode
from eth_typing import ChecksumAddress
from web3 import Web3

from tests.anvil import AnvilForkContainer

# Unused addresses; the stub bytecode is written straight to them.
USDC_FEED = Web3.to_checksum_address("0x00000000000000000000000000000000000FEED1")
UBTC_FEED = Web3.to_checksum_address("0x00000000000000000000000000000000000FEED2")

FEED_DECIMALS = 8  # Chainlink's USD convention
USD_ONE = 10**FEED_DECIMALS

_RETURN_TYPES = ["uint80", "int256", "uint256", "uint256", "uint80"]
_PAYLOAD_SIZE = 32 * len(_RETURN_TYPES)

# Return the trailing payload verbatim, whatever the calldata. Assembled from
# the constants rather than written as a hex literal, so the operands cannot
# drift from the payload they describe.
_PROLOGUE_LENGTH = 12  # asserted below; it is also the payload's code offset
_PROLOGUE = bytes(
    [
        0x60, _PAYLOAD_SIZE,     # PUSH1  length
        0x60, _PROLOGUE_LENGTH,  # PUSH1  code offset of the payload
        0x60, 0x00,              # PUSH1  memory destination
        0x39,                    # CODECOPY  payload -> memory[0:160]
        0x60, _PAYLOAD_SIZE,     # PUSH1  size
        0x60, 0x00,              # PUSH1   memory offset
        0xF3,                    # RETURN   memory[0:160]
    ]
)  # fmt: skip

assert len(_PROLOGUE) == _PROLOGUE_LENGTH, "payload code offset is wrong"


def fixed_feed_code(
    answer: int, updated_at: int, decimals: int = FEED_DECIMALS
) -> bytes:
    """Runtime bytecode of a feed that always reports ``answer``.

    ``updated_at`` is cosmetic: no Fusion contract reads a feed's timestamps
    (every caller destructures ``latestRoundData()`` as ``(, price, , , )``),
    so a stale stub is indistinguishable from a live one on-chain.
    """
    if not 0 <= decimals <= 0xFF:
        raise ValueError(f"decimals must fit in uint8, got {decimals}")
    payload = encode(
        _RETURN_TYPES, [decimals, answer, updated_at, updated_at, decimals]
    )
    return _PROLOGUE + payload


def install_fixed_feed(
    anvil: AnvilForkContainer,
    address: ChecksumAddress,
    answer: int,
    updated_at: int,
    decimals: int = FEED_DECIMALS,
) -> None:
    anvil.set_code(address, fixed_feed_code(answer, updated_at, decimals))
