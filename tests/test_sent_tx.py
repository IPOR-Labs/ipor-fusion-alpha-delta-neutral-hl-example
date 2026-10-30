"""The sent-transaction value object -- pure, no chain."""

from typing import cast

import pytest
from hexbytes import HexBytes
from web3.types import TxReceipt

from delta_neutral_alpha.sent_tx import SentTx

TX_HASH = "0x" + "ab" * 32


def test_from_receipt_reads_the_hash_and_the_gas() -> None:
    receipt = cast(
        TxReceipt, {"transactionHash": HexBytes("ab" * 32), "gasUsed": 400_000}
    )
    assert SentTx.from_receipt(receipt) == SentTx(tx_hash=TX_HASH, gas_used=400_000)


@pytest.mark.parametrize(
    "tx_hash",
    ["", "0x", "0x01", "ab" * 32, "0x" + "AB" * 32, "0x" + "ab" * 33, None],
    ids=["empty", "bare 0x", "short", "no 0x", "uppercase", "long", "None"],
)
def test_rejects_a_malformed_hash(tx_hash: object) -> None:
    with pytest.raises(ValueError, match="tx_hash"):
        SentTx(tx_hash=tx_hash, gas_used=400_000)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    "gas_used",
    [400_000.0, True, 0, -1],
    ids=["float", "bool", "zero", "negative"],
)
def test_rejects_a_bad_gas(gas_used: object) -> None:
    with pytest.raises(ValueError, match="gas_used"):
        SentTx(tx_hash=TX_HASH, gas_used=gas_used)  # type: ignore[arg-type]
