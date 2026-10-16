"""Sandbox-vault fixture: clone, roles, spot-leg provisioning, funding."""

from ipor_fusion import Roles, UniversalTokenSwapperSubstrates

import hyperevm
from provisioning import ERC20_MARKET, SWAPPER_MARKET, plain_substrate
from tests import price_feed
from tests.conftest import (
    BIG_BLOCK_GAS_CEILING,
    DEPOSIT_USDC,
    SMALL_BLOCK_GAS_CEILING,
    Sandbox,
    assert_fits_small_block,
)
from tests.constants import TEST_WALLET

WAD = 10**18


def test_roles_granted(sandbox: Sandbox):
    for role in (
        Roles.ATOMIST_ROLE,
        Roles.ALPHA_ROLE,
        Roles.WHITELIST_ROLE,
        Roles.PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE,
    ):
        assert sandbox.access_manager.has_role(role, TEST_WALLET).call().is_member


def test_only_the_clone_needs_a_big_block(sandbox: Sandbox):
    # The fork's 30M blocks take anything. On mainnet the clone (~9M, measured
    # 2026-09-28) deploys the whole vault stack and fits only a big block;
    # everything after it must fit a small one.
    gas_used = dict(sandbox.provisioning_gas)
    # clone, 5 role grants, 3 fuses, 2 substrate grants, graph, price sources:
    # a step sent without its gas recorded would escape the checks below.
    assert len(gas_used) == 13
    clone_gas = gas_used.pop("clone")
    assert SMALL_BLOCK_GAS_CEILING <= clone_gas < BIG_BLOCK_GAS_CEILING
    for gas in gas_used.values():
        assert_fits_small_block(gas)


def test_swapper_fuse_added(sandbox: Sandbox):
    assert hyperevm.SWAPPER_FUSE in sandbox.vault.get_fuses().call()


def test_swapper_substrates(sandbox: Sandbox):
    granted = set(sandbox.vault.get_market_substrates(SWAPPER_MARKET).call())
    assert granted == {
        UniversalTokenSwapperSubstrates.token(hyperevm.USDC),
        UniversalTokenSwapperSubstrates.token(hyperevm.UBTC),
        UniversalTokenSwapperSubstrates.target(hyperevm.USDC),
        UniversalTokenSwapperSubstrates.target(hyperevm.UBTC),
        UniversalTokenSwapperSubstrates.target(hyperevm.PROJECTX_ROUTER),
        UniversalTokenSwapperSubstrates.slippage(hyperevm.SLIPPAGE_WAD),
    }


def test_erc20_market_substrates(sandbox: Sandbox):
    granted = set(sandbox.vault.get_market_substrates(ERC20_MARKET).call())
    assert granted == {
        plain_substrate(hyperevm.USDC),
        plain_substrate(hyperevm.UBTC),
    }


def test_dependency_graph_wired(sandbox: Sandbox):
    assert sandbox.vault.get_dependency_balance_graph(SWAPPER_MARKET).call() == [
        ERC20_MARKET
    ]


def test_vault_prices_through_its_own_price_manager(sandbox: Sandbox):
    # The swapper fuse reads PlasmaVaultLib.getPriceOracleMiddleware() for its
    # USD value cap. If that were the global middleware rather than this
    # vault's manager, our feeds would be registered where nothing reads them.
    assert (
        sandbox.vault.get_price_oracle_middleware_address().call()
        == sandbox.instance.price_manager
    )


def test_price_sources_registered(sandbox: Sandbox):
    price_manager = sandbox.price_manager
    assert set(price_manager.get_configured_assets().call()) == {
        hyperevm.USDC,
        hyperevm.UBTC,
    }
    assert (
        price_manager.get_source_of_asset_price(hyperevm.USDC).call()
        == price_feed.USDC_FEED
    )
    assert (
        price_manager.get_source_of_asset_price(hyperevm.UBTC).call()
        == price_feed.UBTC_FEED
    )


def test_usdc_priced_at_one_dollar(sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.USDC).call()
    # The manager normalizes every feed to WAD, whatever the feed's decimals.
    assert price.decimals == 18
    assert price.amount == WAD


def test_ubtc_priced_from_the_stub_feed(sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.UBTC).call()
    assert price.decimals == 18
    assert price.amount == sandbox.ubtc_feed_answer * 10 ** (
        18 - price_feed.FEED_DECIMALS
    )
    # The equality above only proves the round trip is consistent: a decimals
    # slip on both sides would cancel out. Bound the value independently.
    assert 10_000 * WAD < price.amount < 1_000_000 * WAD


def test_deposit(funded_sandbox: Sandbox):
    vault_address = funded_sandbox.instance.plasma_vault
    assert funded_sandbox.usdc.balance_of(vault_address).call() == DEPOSIT_USDC
    assert funded_sandbox.vault.total_assets().call() == DEPOSIT_USDC
    assert funded_sandbox.vault.balance_of(TEST_WALLET).call() > 0
