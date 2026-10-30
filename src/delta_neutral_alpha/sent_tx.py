"""A mined HyperEVM transaction, as the legs report it.

One value object for the pair, so that a report holds both the hash and the
gas or neither: one without the other would be a transaction of unknown
cost, or a cost with no transaction.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from web3.types import TxReceipt

from delta_neutral_alpha.validation import require_plain_int

_TX_HASH = re.compile(r"0x[0-9a-f]{64}")


@dataclass(frozen=True)
class SentTx:
    """A transaction's hash and the gas it used, checked at construction."""

    tx_hash: str  # 0x and 64 lowercase hex digits, as web3 renders it
    gas_used: int

    def __post_init__(self) -> None:
        if not isinstance(self.tx_hash, str) or not _TX_HASH.fullmatch(self.tx_hash):
            raise ValueError(
                f"SentTx.tx_hash must be 0x and 64 lowercase hex digits; "
                f"got {self.tx_hash!r}"
            )
        require_plain_int("SentTx.gas_used", self.gas_used)
        if self.gas_used <= 0:
            # A mined transaction uses at least its intrinsic gas.
            raise ValueError(f"SentTx.gas_used must be > 0; got {self.gas_used}")

    @classmethod
    def from_receipt(cls, receipt: TxReceipt) -> SentTx:
        return cls(
            tx_hash=receipt["transactionHash"].to_0x_hex(),
            gas_used=receipt["gasUsed"],
        )
