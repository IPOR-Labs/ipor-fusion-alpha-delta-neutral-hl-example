import os
import warnings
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
    UniversalTokenSwapperAbi,
    UniversalTokenSwapperFuse,
    UniversalTokenSwapperSubstrates,
)
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.fusion_factory import FusionFactory, FusionInstance
from ipor_fusion.types import Amount, MarketId, Period
from web3.exceptions import ContractLogicError

import hyperevm
from dex import encode_path, exact_input_calldata, read_executor
from spot_leg import (
    DEADLINE_BUFFER_SECONDS,
    OnChainCapOnlyGuard,
    SpotLeg,
    SpotLegConfig,
)
from tests import price_feed, univ3
from tests.anvil import AnvilForkContainer, pinned_fork_block
from tests.constants import TEST_PRIVATE_KEY, TEST_WALLET, WHALE
from tests.forked_context import ForkedWeb3Context

FORK_URL_ENV = "FORK_PROVIDER_URL"
FORK_CACHE_DIR_ENV = "FORK_CACHE_DIR"

SWAPPER_MARKET = MarketId(IporFusionMarkets.UNIVERSAL_TOKEN_SWAPPER_V2)
ERC20_MARKET = MarketId(IporFusionMarkets.ERC20_VAULT_BALANCE)
NO_DELAY = Period(0)

DEPOSIT_USDC = Amount(100_000 * 10**hyperevm.USDC_DECIMALS)

INCREASE_PATH = encode_path(
    [hyperevm.USDC, hyperevm.WHYPE, hyperevm.UBTC],
    [hyperevm.FEE_USDC_WHYPE, hyperevm.FEE_WHYPE_UBTC],
)
DECREASE_PATH = encode_path(
    [hyperevm.UBTC, hyperevm.WHYPE, hyperevm.USDC],
    [hyperevm.FEE_WHYPE_UBTC, hyperevm.FEE_USDC_WHYPE],
)

# The sandbox's own spot dust floor, kept small so the fork tests still
# exercise real swaps; production uses config.SPOT_MIN_TRADE_USD, a constant
# there rather than an env value, so that a floor sized against real route
# fees cannot be mistyped into a deployment. Named for the sandbox because
# three other constants in this repo are also a min_trade_usd.
SANDBOX_MIN_TRADE_USD = 1.0

# HyperEVM small blocks cap near 2M; margin to react.
SMALL_BLOCK_GAS_CEILING = 1_600_000


def assert_fits_small_block(gas_used: int | None) -> None:
    """A sent batch (gas_used not None) must stay under the small-block ceiling."""
    if gas_used is not None:
        assert gas_used < SMALL_BLOCK_GAS_CEILING, (
            f"batch used {gas_used} gas, near the ~2M small-block cap"
        )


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
            # UBTC as a target too: the fuse validates every *targets[i]*
            # entry against Target substrates specifically (not Token), and
            # a decrease (UBTC -> USDC) batch's first call is
            # UBTC.approve(router, amount) -- so UBTC must be granted here,
            # not just as a swap Token.
            UniversalTokenSwapperSubstrates.target(hyperevm.UBTC),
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
    anvil.set_balance(WHALE, 10**19)  # gas for the impersonated whale
    whale_ctx = ForkedWeb3Context.from_url(url=anvil.http_url, impersonate=WHALE)
    ERC20(whale_ctx, hyperevm.USDC).transfer(TEST_WALLET, DEPOSIT_USDC).send()

    sandbox.usdc.approve(sandbox.instance.plasma_vault, DEPOSIT_USDC).send()
    sandbox.vault.deposit(DEPOSIT_USDC, TEST_WALLET).send()
    return sandbox


@pytest.fixture(scope="session")
def warm_swap_route(alpha_ctx: Web3Context, funded_sandbox: Sandbox) -> None:
    """Make anvil fetch the swap route's state once, outside any snapshot.

    anvil keeps forked state fetched before `evm_snapshot`, but discards what
    it first fetched inside one on `evm_revert`; warming here spares every
    `restore_chain` test re-fetching the pools' storage from the forked RPC,
    ~35 sequential round trips. Swapping the whole deposit crosses at least
    the ticks any smaller increase does. Estimating sends nothing, so the
    sandbox stays pristine. The decrease direction cannot be warmed: the vault
    holds no UBTC outside a test.

    Best-effort: a route that cannot take the whole deposit only slows the
    tests down, and the swapping tests then fail on their own."""
    swap_calldata = exact_input_calldata(
        path=INCREASE_PATH,
        recipient=read_executor(alpha_ctx, hyperevm.SWAPPER_FUSE),
        deadline=latest_timestamp(alpha_ctx) + DEADLINE_BUFFER_SECONDS,
        amount_in=DEPOSIT_USDC,
        amount_out_minimum=0,
    )
    fuse = UniversalTokenSwapperFuse(
        hyperevm.SWAPPER_FUSE, abi=UniversalTokenSwapperAbi.MIN_AMOUNT_OUT
    )
    action = fuse.swap(
        token_in=hyperevm.USDC,
        token_out=hyperevm.UBTC,
        amount_in=DEPOSIT_USDC,
        targets=[hyperevm.USDC, hyperevm.PROJECTX_ROUTER],
        data=[
            funded_sandbox.usdc.approve(
                hyperevm.PROJECTX_ROUTER, DEPOSIT_USDC
            ).calldata,
            swap_calldata,
        ],
        min_amount_out=Amount(0),
    )
    try:
        funded_sandbox.vault.execute([action]).estimate_gas()
    except ContractLogicError as e:
        warnings.warn(f"swap route not warmed, the estimate reverted: {e}")


@pytest.fixture
def spot_leg(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, warm_swap_route: None
) -> SpotLeg:
    """SpotLeg wired over the funded sandbox vault. Config sourced from
    hyperevm.py, the same module config.py builds the production one from."""
    config = SpotLegConfig(
        usdc=hyperevm.USDC,
        ubtc=hyperevm.UBTC,
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        swapper_fuse=hyperevm.SWAPPER_FUSE,
        router=hyperevm.PROJECTX_ROUTER,
        increase_path=INCREASE_PATH,
        decrease_path=DECREASE_PATH,
        min_trade_usd=SANDBOX_MIN_TRADE_USD,
    )
    return SpotLeg(
        vault=funded_sandbox.vault,
        ctx=alpha_ctx,
        price_manager=funded_sandbox.price_manager,
        guard=OnChainCapOnlyGuard(),
        config=config,
    )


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
