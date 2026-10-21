"""Sandbox-vault fixture: clone, roles, spot-leg provisioning, funding."""

from ipor_fusion import Web3Context
from web3.constants import ADDRESS_ZERO

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.provisioning import VaultStack, verify
from tests import price_feed
from tests.conftest import (
    BIG_BLOCK_GAS_CEILING,
    DEPOSIT_USDC,
    SANDBOX_PRICE_SOURCES,
    SMALL_BLOCK_GAS_LIMIT,
    Sandbox,
    assert_fits_small_block,
)
from tests.constants import TEST_WALLET

WAD = 10**18


def test_only_the_clone_needs_a_big_block(sandbox: Sandbox):
    # The fork's 30M blocks take anything. On mainnet the clone (~9M, measured
    # 2026-09-28) deploys the whole vault stack and fits only a big block;
    # everything after it must fit a small one.
    gas_used = dict(sandbox.provisioning_gas)
    # clone, 5 role grants, 3 fuses, 2 substrate grants, graph, price sources:
    # a step sent without its gas recorded would escape the checks below.
    assert len(gas_used) == 13
    clone_gas = gas_used.pop("clone")
    # gasUsed never exceeds the limit, so this proves the clone misses a small block.
    assert SMALL_BLOCK_GAS_LIMIT < clone_gas < BIG_BLOCK_GAS_CEILING
    for gas in gas_used.values():
        assert_fits_small_block(gas)


def test_verify_passes_on_the_sandbox(alpha_ctx: Web3Context, sandbox: Sandbox):
    assert (
        verify(
            alpha_ctx, VaultStack.from_instance(sandbox.instance), SANDBOX_PRICE_SOURCES
        )
        == []
    )


def test_verify_names_a_missing_price_source(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    sandbox.price_manager.remove_assets_price_sources([hyperevm.UBTC]).send(alpha_ctx)
    problems = verify(
        alpha_ctx, VaultStack.from_instance(sandbox.instance), SANDBOX_PRICE_SOURCES
    )
    assert (
        f"UBTC price source is {ADDRESS_ZERO}, expected {price_feed.UBTC_FEED}"
        in problems
    )


def test_usdc_priced_at_one_dollar(alpha_ctx: Web3Context, sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.USDC).call(alpha_ctx)
    # The manager normalizes every feed to WAD, whatever the feed's decimals.
    assert price.decimals == 18
    assert price.amount == WAD


def test_ubtc_priced_from_the_stub_feed(alpha_ctx: Web3Context, sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.UBTC).call(alpha_ctx)
    assert price.decimals == 18
    assert price.amount == sandbox.ubtc_feed_answer * 10 ** (
        18 - price_feed.FEED_DECIMALS
    )
    # The equality above only proves the round trip is consistent: a decimals
    # slip on both sides would cancel out. Bound the value independently.
    assert 10_000 * WAD < price.amount < 1_000_000 * WAD


def test_deposit(alpha_ctx: Web3Context, funded_sandbox: Sandbox):
    vault_address = funded_sandbox.instance.plasma_vault
    assert funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx) == DEPOSIT_USDC
    assert funded_sandbox.vault.total_assets().call(alpha_ctx) == DEPOSIT_USDC
    assert funded_sandbox.vault.balance_of(TEST_WALLET).call(alpha_ctx) > 0


def test_vault_stack_reads_back_from_two_addresses(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    # What `vault-admin verify` builds, long after the clone receipt is gone.
    read = VaultStack.read(
        alpha_ctx, sandbox.instance.plasma_vault, sandbox.instance.price_manager
    )
    assert read == VaultStack.from_instance(sandbox.instance)
