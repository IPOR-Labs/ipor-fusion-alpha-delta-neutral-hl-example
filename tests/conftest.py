import os
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import pytest
from ipor_fusion import (
    AccessManager,
    ERC20,
    IporFusionMarkets,
    PlasmaVault,
    PriceOracleMiddlewareManager,
    Roles,
    UniversalTokenSwapperSubstrates,
)
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory, FusionInstance
from ipor_fusion.types import Amount, MarketId, Period

from tests import hyperevm, price_feed, univ3
from tests.anvil import AnvilForkContainer, pinned_fork_block
from tests.constants import TEST_PRIVATE_KEY, TEST_WALLET
from tests.forked_context import ForkedWeb3Context

FORK_URL_ENV = "FORK_PROVIDER_URL"
FORK_CACHE_DIR_ENV = "FORK_CACHE_DIR"

SWAPPER_MARKET = MarketId(IporFusionMarkets.UNIVERSAL_TOKEN_SWAPPER_V2)
ERC20_MARKET = MarketId(IporFusionMarkets.ERC20_VAULT_BALANCE)
NO_DELAY = Period(0)

DEPOSIT_USDC = Amount(100_000 * 10**hyperevm.USDC_DECIMALS)


def _plain_substrate(address: str) -> bytes:
    # Untyped substrate format: the address left-padded to bytes32.
    return b"\x00" * 12 + bytes.fromhex(address.removeprefix("0x"))


def latest_timestamp(ctx: Web3Context) -> int:
    timestamp = ctx.web3.eth.get_block("latest").get("timestamp")
    if timestamp is None:
        raise RuntimeError("node returned a block without a timestamp")
    return int(timestamp)


def usdc_per_ubtc(ctx: Web3Context) -> Fraction:
    """UBTC mid price, composed over the two-hop route the swap takes.

    Denominated in USDC, matching the $1 USDC feed. Two hops because the
    direct pools are thin: 2.19 UBTC in USDC/UBTC 0.3% and nothing at 0.05%,
    against 32.3 UBTC in the routed WHYPE/UBTC pool (balances, 2026-08-19).
    """
    usdc_per_whype = univ3.spot_price(
        ctx,
        hyperevm.PROJECTX_FACTORY,
        base=hyperevm.WHYPE,
        quote=hyperevm.USDC,
        fee=hyperevm.FEE_USDC_WHYPE,
        base_decimals=hyperevm.WHYPE_DECIMALS,
        quote_decimals=hyperevm.USDC_DECIMALS,
    )
    whype_per_ubtc = univ3.spot_price(
        ctx,
        hyperevm.PROJECTX_FACTORY,
        base=hyperevm.UBTC,
        quote=hyperevm.WHYPE,
        fee=hyperevm.FEE_WHYPE_UBTC,
        base_decimals=hyperevm.UBTC_DECIMALS,
        quote_decimals=hyperevm.WHYPE_DECIMALS,
    )
    return usdc_per_whype * whype_per_ubtc


@pytest.fixture(scope="session")
def fork_url() -> str:
    # Deliberately os.environ only, no .env: the fork source is the one
    # required environment-supplied test input, and it must fail loudly.
    url = os.environ.get(FORK_URL_ENV)
    if not url:
        pytest.fail(
            f"{FORK_URL_ENV} is not set; export the HyperEVM RPC URL to fork,"
            f" e.g. {FORK_URL_ENV}=https://rpc.hyperliquid.xyz/evm"
        )
    return url


@pytest.fixture(scope="session")
def anvil(fork_url: str):
    """The fork: the latest block, or with FORK_CACHE_DIR set, a pinned block
    whose fetched state anvil keeps in that directory across runs."""
    cache_env = os.environ.get(FORK_CACHE_DIR_ENV)
    if not cache_env:
        with AnvilForkContainer(fork_url) as container:
            yield container
        return
    # Absolute: Docker reads a relative bind source as a volume name.
    cache_dir = Path(cache_env).expanduser().resolve()
    block = pinned_fork_block(
        cache_dir, lambda: Web3Context.from_url(fork_url).web3.eth.block_number
    )
    with AnvilForkContainer(
        fork_url, fork_block_number=block, cache_dir=cache_dir / "anvil"
    ) as container:
        yield container


@pytest.fixture(scope="session")
def alpha_ctx(anvil: AnvilForkContainer) -> Web3Context:
    """Signing context for the canonical test wallet (owner/atomist/alpha)."""
    return Web3Context.from_url(url=anvil.http_url, private_key=TEST_PRIVATE_KEY)


@dataclass(slots=True)
class Sandbox:
    instance: FusionInstance
    vault: PlasmaVault
    access_manager: AccessManager
    price_manager: PriceOracleMiddlewareManager
    usdc: ERC20
    ubtc: ERC20
    ubtc_feed_answer: int  # what the UBTC stub feed reports, in FEED_DECIMALS


@pytest.fixture(scope="session")
def sandbox(anvil: AnvilForkContainer, alpha_ctx: Web3Context) -> Sandbox:
    """A vault cloned via the real FusionFactory and fully provisioned for
    the spot leg: swapper market 1202 + ERC20 balance market 7 + price feeds."""
    factory = FusionFactory(alpha_ctx, hyperevm.FUSION_FACTORY)
    clone = factory.clone(
        asset_name="Delta-Neutral BTC Sandbox",
        asset_symbol="dnBTCs",
        underlying_token=hyperevm.USDC,
        redemption_delay_seconds=NO_DELAY,
        owner=TEST_WALLET,
    )
    instance = clone.call()  # CREATE2 preview; addresses match the send below
    clone.send()

    access_manager = AccessManager(alpha_ctx, instance.access_manager)
    for role in (
        Roles.ATOMIST_ROLE,
        Roles.FUSE_MANAGER_ROLE,
        Roles.ALPHA_ROLE,
        Roles.WHITELIST_ROLE,
        # Admin of this role is ATOMIST, so it must be granted after it.
        Roles.PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE,
    ):
        access_manager.grant_role(role, TEST_WALLET, NO_DELAY).send()

    vault = PlasmaVault(alpha_ctx, instance.plasma_vault)
    vault.add_fuses([hyperevm.SWAPPER_FUSE]).send()
    vault.add_balance_fuse(SWAPPER_MARKET, hyperevm.SWAPPER_BALANCE_FUSE).send()
    vault.add_balance_fuse(ERC20_MARKET, hyperevm.ERC20_BALANCE_FUSE).send()
    vault.grant_market_substrates(
        SWAPPER_MARKET,
        [
            UniversalTokenSwapperSubstrates.token(hyperevm.USDC),
            UniversalTokenSwapperSubstrates.token(hyperevm.UBTC),
            UniversalTokenSwapperSubstrates.target(hyperevm.USDC),
            UniversalTokenSwapperSubstrates.target(hyperevm.PROJECTX_ROUTER),
            UniversalTokenSwapperSubstrates.slippage(hyperevm.SLIPPAGE_WAD),
        ],
    ).send()
    vault.grant_market_substrates(
        ERC20_MARKET,
        [_plain_substrate(hyperevm.USDC), _plain_substrate(hyperevm.UBTC)],
    ).send()
    vault.update_dependency_balance_graphs([SWAPPER_MARKET], [[ERC20_MARKET]]).send()

    # Price feeds. USDC is pinned at $1 and UBTC derived from the pools the
    # swap trades against — that pair makes USDC the unit of account, which is
    # what the USDC-margined hedge measures in too.
    ubtc_feed_answer = int(usdc_per_ubtc(alpha_ctx) * price_feed.USD_ONE)
    now = latest_timestamp(alpha_ctx)
    price_feed.install_fixed_feed(anvil, price_feed.USDC_FEED, price_feed.USD_ONE, now)
    price_feed.install_fixed_feed(anvil, price_feed.UBTC_FEED, ubtc_feed_answer, now)

    price_manager = PriceOracleMiddlewareManager(alpha_ctx, instance.price_manager)
    price_manager.set_assets_price_sources(
        [hyperevm.USDC, hyperevm.UBTC],
        [price_feed.USDC_FEED, price_feed.UBTC_FEED],
    ).send()

    return Sandbox(
        instance=instance,
        vault=vault,
        access_manager=access_manager,
        price_manager=price_manager,
        usdc=ERC20(alpha_ctx, hyperevm.USDC),
        ubtc=ERC20(alpha_ctx, hyperevm.UBTC),
        ubtc_feed_answer=ubtc_feed_answer,
    )


@pytest.fixture(scope="session")
def funded_sandbox(anvil: AnvilForkContainer, sandbox: Sandbox) -> Sandbox:
    """The sandbox with USDC deposited: whale -> test wallet -> vault."""
    anvil.set_balance(hyperevm.WHALE, 10**19)  # gas for the impersonated whale
    whale_ctx = ForkedWeb3Context.from_url(
        url=anvil.http_url, impersonate=hyperevm.WHALE
    )
    ERC20(whale_ctx, hyperevm.USDC).transfer(TEST_WALLET, DEPOSIT_USDC).send()

    sandbox.usdc.approve(sandbox.instance.plasma_vault, DEPOSIT_USDC).send()
    sandbox.vault.deposit(DEPOSIT_USDC, TEST_WALLET).send()
    return sandbox


@pytest.fixture
def restore_chain(anvil: AnvilForkContainer):
    """Snapshot the chain, run the test, revert.

    A mutating test that requests this leaves the session-scoped sandbox
    untouched, so tests that rely on the pristine post-deposit state (e.g.
    test_deposit's exact totalAssets check) stay correct regardless of
    collection order. Request it alongside a session-scoped state fixture
    (funded_sandbox): pytest instantiates higher-scoped fixtures before
    function-scoped ones, so the snapshot is taken after that fixture's setup.
    A function-scoped state fixture would not get that ordering guarantee."""
    snapshot_id = anvil.snapshot()
    yield
    anvil.revert(snapshot_id)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Mark every test that forks HyperEVM -- one that requests `anvil`,
    directly or through another fixture -- as `fork`, so a machine without
    Docker runs the rest: `pytest -m "not fork"`. Nothing is skipped by this:
    a plain `pytest` still fails loudly without FORK_PROVIDER_URL, as
    `fork_url` intends."""
    for item in items:
        if "anvil" in getattr(item, "fixturenames", ()):
            item.add_marker(pytest.mark.fork)
