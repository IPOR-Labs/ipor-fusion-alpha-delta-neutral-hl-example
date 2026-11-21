import os
import warnings
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

import pytest
from ipor_fusion import (
    ERC20,
    AccessManager,
    Amount,
    FusionInstance,
    PlasmaVault,
    PriceOracleMiddlewareManager,
    UniversalTokenSwapperAbi,
    UniversalTokenSwapperFuse,
    Web3Context,
)
from web3.exceptions import ContractLogicError
from web3.types import TxReceipt

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.config import DEFAULT_MAX_STEP_USD
from delta_neutral_alpha.dex import encode_path, exact_input_calldata, read_executor
from delta_neutral_alpha.provisioning import (
    HyperCoreGuards,
    PriceSources,
    order_cap_usd6,
    provision,
)
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.spot_leg import (
    DEADLINE_BUFFER_SECONDS,
    OnChainCapOnlyGuard,
    SpotLeg,
    SpotLegConfig,
)
from tests import core_precompiles, price_feed, univ3
from tests.anvil import AnvilForkContainer, pinned_fork_block
from tests.constants import TEST_PRIVATE_KEY, TEST_WALLET, WHALE
from tests.forked_context import ForkedWeb3Context

FORK_URL_ENV = "FORK_PROVIDER_URL"
FORK_CACHE_DIR_ENV = "FORK_CACHE_DIR"

# Small enough that swapping all of it stays well under the swapper's slippage
# cap (hyperevm.SLIPPAGE_WAD) on the route's thinnest pool.
DEPOSIT_USDC = Amount(20_000 * 10**hyperevm.USDC_DECIMALS)
# The sandbox's `HyperCoreGuards.expected_tvl_usd6` (V): above the deposit, so
# that the stubbed Core positions fit under the perp position cap. The transfer
# cap and NAV-jump floor it also sets are looser than the deposit alone would
# make them.
SANDBOX_EXPECTED_TVL_USD6 = 100_000 * 10**hyperevm.USDC_DECIMALS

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

SANDBOX_PRICE_SOURCES = PriceSources(
    usdc=price_feed.USDC_FEED, ubtc=price_feed.UBTC_FEED
)
# The bot's default step, so that `verify` passes with an empty environment,
# as vault-admin's fork tests run it.
SANDBOX_MAX_STEP_USD = DEFAULT_MAX_STEP_USD
SANDBOX_GUARDS = HyperCoreGuards(
    expected_tvl_usd6=SANDBOX_EXPECTED_TVL_USD6,
    max_order_usd6=order_cap_usd6(SANDBOX_MAX_STEP_USD),
)

# HyperEVM block gas limits; a big block goes only to a sender with the
# big-block flag set.
SMALL_BLOCK_GAS_LIMIT = 3_000_000
BIG_BLOCK_GAS_LIMIT = 30_000_000
# A block admits a transaction by its gas limit, but the tests see gasUsed. 1.6
# is an estimate of limit / gasUsed, not a bound: refunds (up to 1/5 of
# execution gas) and the SDK's 1.25x padding give 1.5625, and the estimate's
# overshoot on nested calls (63/64 rule) adds a few percent per call level.
# Only the transaction's own limit is exact.
_LIMIT_PER_GAS_USED = 1.6
SMALL_BLOCK_GAS_CEILING = int(SMALL_BLOCK_GAS_LIMIT / _LIMIT_PER_GAS_USED)
BIG_BLOCK_GAS_CEILING = int(BIG_BLOCK_GAS_LIMIT / _LIMIT_PER_GAS_USED)


def assert_fits_small_block(gas_used: int) -> None:
    """A sent batch must stay under the small-block ceiling."""
    assert gas_used < SMALL_BLOCK_GAS_CEILING, (
        f"batch used {gas_used} gas, too much to be sure its padded limit fits"
        " a 3M small block"
    )


def assert_sent_fits_small_block(tx: SentTx | None) -> SentTx:
    """A batch was sent, and it stays under the small-block ceiling; returns
    the transaction, narrowed to `SentTx`."""
    assert tx is not None, "expected a sent batch, got none"
    assert_fits_small_block(tx.gas_used)
    return tx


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


def give_usdc(anvil: AnvilForkContainer, amount: Amount) -> None:
    """Transfer `amount` USDC from the whale to the test wallet."""
    anvil.set_balance(WHALE, 10**19)  # gas for the impersonated whale
    whale_ctx = ForkedWeb3Context.from_url(url=anvil.http_url, impersonate=WHALE)
    ERC20(hyperevm.USDC).transfer(TEST_WALLET, amount).send(whale_ctx)


@dataclass(slots=True)
class Sandbox:
    instance: FusionInstance
    vault: PlasmaVault
    access_manager: AccessManager
    price_manager: PriceOracleMiddlewareManager
    usdc: ERC20
    ubtc: ERC20
    ubtc_feed_answer: int  # what the UBTC stub feed reports, in FEED_DECIMALS
    provisioning_gas: dict[str, int]


def deposit_usdc(
    anvil: AnvilForkContainer, ctx: Web3Context, sandbox: Sandbox, amount: Amount
) -> TxReceipt:
    """Deposit `amount` fresh USDC into the sandbox: whale -> test wallet ->
    vault."""
    give_usdc(anvil, amount)
    sandbox.usdc.approve(sandbox.instance.plasma_vault, amount).send(ctx)
    return sandbox.vault.deposit(amount, TEST_WALLET).send(ctx)


@pytest.fixture(scope="session")
def sandbox(anvil: AnvilForkContainer, alpha_ctx: Web3Context) -> Sandbox:
    """A vault cloned via the real FusionFactory and provisioned for both legs
    by the same code as the mainnet vault, over stub price feeds."""
    # Price feeds. USDC is pinned at $1 and UBTC derived from the pools the
    # swap trades against — that pair makes USDC the unit of account, which is
    # what the USDC-margined hedge measures in too. Installed before
    # provisioning, which registers them.
    ubtc_feed_answer = int(usdc_per_ubtc(alpha_ctx) * price_feed.USD_ONE)
    now = latest_timestamp(alpha_ctx)
    price_feed.install_fixed_feed(anvil, price_feed.USDC_FEED, price_feed.USD_ONE, now)
    price_feed.install_fixed_feed(anvil, price_feed.UBTC_FEED, ubtc_feed_answer, now)

    provisioned = provision(
        alpha_ctx,
        name="Delta-Neutral BTC Sandbox",
        symbol="dnBTCs",
        price_sources=SANDBOX_PRICE_SOURCES,
        guards=SANDBOX_GUARDS,
    )
    instance = provisioned.instance
    # Every deposit and exit runs the capital-flow pre-hook, which asks 0x810
    # first. Mainnet answers false for a vault with no Core account yet; the
    # fork's empty precompile would revert the read.
    core_precompiles.install_core_user_exists(anvil, False)

    return Sandbox(
        instance=instance,
        vault=PlasmaVault(instance.plasma_vault),
        access_manager=AccessManager(instance.access_manager),
        price_manager=PriceOracleMiddlewareManager(instance.price_manager),
        usdc=ERC20(hyperevm.USDC),
        ubtc=ERC20(hyperevm.UBTC),
        ubtc_feed_answer=ubtc_feed_answer,
        provisioning_gas=provisioned.gas_used,
    )


@pytest.fixture(scope="session")
def funded_sandbox(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, sandbox: Sandbox
) -> Sandbox:
    """The sandbox with `DEPOSIT_USDC` deposited."""
    deposit_usdc(anvil, alpha_ctx, sandbox, DEPOSIT_USDC)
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
        funded_sandbox.vault.execute([action]).estimate_gas(alpha_ctx)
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
def restore_chain(anvil: AnvilForkContainer, funded_sandbox: Sandbox):
    """Snapshot the chain, run the test, revert.

    A mutating test that requests this leaves the session-scoped sandbox
    untouched, so tests that rely on the pristine post-deposit state (e.g.
    test_deposit's exact totalAssets check) stay correct regardless of
    collection order. It depends on funded_sandbox so that the sandbox exists
    before the first snapshot: on the fork, a FusionFactory clone after any
    evm_revert reverts without a reason. A function-scoped state fixture gets
    no ordering guarantee against the snapshot."""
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
