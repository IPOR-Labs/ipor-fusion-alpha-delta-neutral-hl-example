"""Smoke tests for the fork harness itself."""

from web3 import Web3

from tests.anvil import AnvilForkContainer
from tests.constants import HYPEREVM_CHAIN_ID
from tests.forked_context import ForkedWeb3Context

WHALE = Web3.to_checksum_address("0x2222222222222222222222222222222222222222")
SINK = Web3.to_checksum_address("0x1111111111111111111111111111111111111111")


def test_fork_is_hyperevm(anvil: AnvilForkContainer):
    assert anvil.get_web3().eth.chain_id == HYPEREVM_CHAIN_ID


def test_impersonated_send(anvil: AnvilForkContainer):
    anvil.set_balance(WHALE, 10 * 10**18)

    ctx = ForkedWeb3Context.from_url(url=anvil.http_url, impersonate=WHALE)
    receipt = ctx.send(to=SINK, data=b"")

    assert receipt["status"] == 1
    sent_tx = anvil.get_web3().eth.get_transaction(receipt["transactionHash"])
    assert sent_tx.get("from") == WHALE
