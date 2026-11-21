"""`CoreVenueVault` against the Hyper Core precompile stubs.

The fork has no Core: every precompile is an empty account there, and a read of
one returns no data. Each test installs the stubs it reads, and asserts the
decoded value equals what the stub returned, so the fork's empty answer can
never pass for a value. A stub answers every input alike (`core_precompiles`),
so which market and account are read is checked on the calldata instead.

Orders go through the sandbox vault and the real order fuse. CoreWriter is
real code on the fork, so a sent order is checked on the action it logs.

The closing tests run strategy ticks (the hedge, the refresh, the margin stage)
over the real spot leg and this venue.
"""

import json
import math
from collections.abc import Callable
from dataclasses import replace
from decimal import ROUND_DOWN, Decimal
from fractions import Fraction
from types import SimpleNamespace
from typing import Any

import pytest
from eth_abi.abi import decode, encode
from eth_typing import ChecksumAddress
from eth_utils.abi import function_signature_to_4byte_selector
from hyperliquid.utils.constants import MAINNET_API_URL
from ipor_fusion import (
    Amount,
    Call,
    Decimals,
    HyperCoreEventDecodeError,
    Multicall3,
    Roles,
    TransactionError,
    Web3Context,
)
from ipor_fusion.fuses.hypercore import HyperCoreOrderFuse, TimeInForce
from ipor_fusion.hypercore import (
    HYPERCORE_MARKET,
    USDC_TOKEN_INDEX,
    HyperCoreAccountMarginSummary,
    HyperCoreActionClass,
    HyperCoreAsset,
    HyperCoreClientOrderId,
    HyperCorePerpAssetInfo,
    HyperCorePosition,
    HyperCoreReader,
    HyperCoreSpotBalance,
    MarginTableId,
)
from web3 import Web3
from web3.exceptions import TimeExhausted
from web3.types import RPCEndpoint, TxReceipt

from delta_neutral_alpha import core_venue_vault, hl_info, hyperevm
from delta_neutral_alpha.alpha_bot import (
    MARGIN_LEVERAGE,
    AlphaBot,
    FullTick,
    MarginMoveTick,
    MarginStep,
    SkippedTick,
    tick_fields,
)
from delta_neutral_alpha.config import PERP_MIN_TRADE_USD, load_config
from delta_neutral_alpha.core_scales import usd_from_raw
from delta_neutral_alpha.core_venue import (
    CoreVenue,
    CoreVenueError,
    CoreVenueUncertainError,
    VenuePerpPosition,
)
from delta_neutral_alpha.core_venue_vault import (
    CoreSpotUsdc,
    CoreVenueVault,
    SentTransfer,
)
from delta_neutral_alpha.perp_leg import PerpLeg
from delta_neutral_alpha.provisioning import USD6
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.spot_leg import SpotLeg
from delta_neutral_alpha.vault_admin import mined_nonce
from tests import core_precompiles, price_feed
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    DEPOSIT_USDC,
    SANDBOX_GUARDS,
    SANDBOX_MAX_STEP_USD,
    Sandbox,
    assert_sent_fits_small_block,
    latest_timestamp,
)
from tests.constants import TEST_WALLET
from tests.forked_context import ForkedWeb3Context
from tests.core_stubs import (
    BTC_SZ_DECIMALS,
    STUB_CLOID,
    STUB_TX,
    FakeFundingInfo,
    funding_entry,
    funding_record,
)
from tests.test_config import env
from tests.test_sandbox import (
    CORE_ACCOUNT_USDC,
    CORE_PERP_ACCOUNT_VALUE_USDC,
    CORE_SPOT_USDC,
    CORE_SPOT_USDC_DECIMAL,
    USDC_CORE_DEPOSIT_WALLET,
    USDC_TOKEN_INFO,
    install_core_account,
    install_core_spot,
)

VAULT = Web3.to_checksum_address("0x" + "5a" * 20)
# Another account, for the reads that take an address.
OTHER = Web3.to_checksum_address("0x" + "6b" * 20)

BTC_INFO = HyperCorePerpAssetInfo(
    coin="BTC",
    margin_table_id=MarginTableId(56),
    sz_decimals=Decimals(BTC_SZ_DECIMALS),
    max_leverage=40,
    only_isolated=False,
)
# 0.77193 BTC short, entered at $100 000; mark $100 012.5 (1 decimal for BTC).
SHORT = HyperCorePosition(
    szi=-77_193,
    entry_ntl=77_193_000_000,
    isolated_raw_usd=0,
    leverage=20,
    is_isolated=False,
)
MARK_RAW = 1_000_125
# Core prices a perp with 6 - szDecimals decimals.
MARK_DECIMALS = 6 - BTC_SZ_DECIMALS
SUMMARY = HyperCoreAccountMarginSummary(
    account_value=-150_250_000,
    margin_used=3_859_650_000,
    ntl_pos=77_202_649_125,
    raw_usd=1_000_000,
)


class FakeInfo(FakeFundingInfo):
    """The `Info` surface the venue uses: the funding ledger, and the coin ->
    asset map the SDK loads at construction."""

    def __init__(
        self, pages: list[Any] | None = None, assets: dict[str, int] | None = None
    ) -> None:
        super().__init__(pages)
        self._assets = {"BTC": 0} if assets is None else assets

    def name_to_asset(self, name: str) -> int:
        return self._assets[name]


def _venue(
    ctx: Web3Context,
    info: FakeInfo | None = None,
    coins: tuple[str, ...] = ("BTC",),
    *,
    vault: ChecksumAddress = VAULT,
) -> CoreVenueVault:
    # The fake stands in for `Info` structurally.
    return CoreVenueVault(ctx, vault, info or FakeInfo(), coins)  # pyright: ignore[reportArgumentType]


@pytest.fixture
def eth_calls(monkeypatch: pytest.MonkeyPatch) -> list[Call[Any]]:
    """Every `Call` run against the node from here on, in order."""
    calls: list[Call[Any]] = []
    real_call = Call.call

    def recording(self: Call[Any], ctx: Web3Context, **kwargs: Any) -> Any:
        calls.append(self)
        return real_call(self, ctx, **kwargs)

    monkeypatch.setattr(Call, "call", recording)
    return calls


@pytest.fixture
def btc_stubs(anvil: AnvilForkContainer, restore_chain: None) -> AnvilForkContainer:
    """Core as it answers for a vault short BTC."""
    core_precompiles.install_perp_asset_info(anvil, BTC_INFO)
    core_precompiles.install_position(anvil, SHORT)
    core_precompiles.install_account_margin_summary(anvil, SUMMARY)
    core_precompiles.install_mark_px(anvil, MARK_RAW)
    return anvil


# construction


def test_resolves_the_coin_and_its_sz_decimals(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    venue = _venue(alpha_ctx)
    assert venue.sz_decimals("BTC") == BTC_SZ_DECIMALS
    assert venue.account_address == VAULT


def test_refuses_a_coin_core_names_differently(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # Reads would quietly be of another market.
    core_precompiles.install_perp_asset_info(btc_stubs, replace(BTC_INFO, coin="ETH"))
    with pytest.raises(CoreVenueError, match="names it 'ETH'"):
        _venue(alpha_ctx)


def test_refuses_a_coin_the_info_api_does_not_know(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    with pytest.raises(CoreVenueError, match="unknown perp coin 'DOGE'"):
        _venue(alpha_ctx, coins=("BTC", "DOGE"))


def test_refuses_an_sz_decimals_out_of_range(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    core_precompiles.install_perp_asset_info(
        btc_stubs, replace(BTC_INFO, sz_decimals=Decimals(7))
    )
    with pytest.raises(CoreVenueError, match="sz_decimals"):
        _venue(alpha_ctx)


def test_refuses_a_coin_on_a_hip3_dex(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # Its margin summary would be read on the native dex.
    info = FakeInfo(assets={"BTC": 110_000})
    with pytest.raises(CoreVenueError, match="perp dex 1"):
        _venue(alpha_ctx, info)


def test_construction_refuses_an_unanswered_perp_asset_info(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    btc_stubs.set_code(core_precompiles.PERP_ASSET_INFO_PRECOMPILE, b"")
    with pytest.raises(CoreVenueError, match="read failed"):
        _venue(alpha_ctx)


def test_a_coin_not_resolved_at_construction_raises(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    venue = _venue(alpha_ctx)
    with pytest.raises(CoreVenueError, match="not resolved at construction"):
        venue.mark_px("ETH")


def test_from_vault_refuses_another_chain():
    ctx = SimpleNamespace(chain_id=1)
    with pytest.raises(ValueError, match="not HyperEVM mainnet"):
        CoreVenueVault.from_vault(ctx, VAULT, ("BTC",))  # pyright: ignore[reportArgumentType]


def test_from_vault_builds_the_mainnet_info(monkeypatch: pytest.MonkeyPatch):
    built: list[tuple[Any, ...]] = []

    def info(*args: Any, **kwargs: Any) -> FakeInfo:
        built.append((args, kwargs))
        return FakeInfo()

    monkeypatch.setattr(core_venue_vault, "Info", info)
    ctx = SimpleNamespace(chain_id=hyperevm.CHAIN_ID)
    # No coins: nothing is read on-chain.
    venue = CoreVenueVault.from_vault(ctx, VAULT, ())  # pyright: ignore[reportArgumentType]
    assert venue.account_address == VAULT
    assert built == [
        ((MAINNET_API_URL,), {"skip_ws": True, "timeout": hl_info.HTTP_TIMEOUT_S})
    ]


def test_a_batch_short_of_answers_raises(monkeypatch: pytest.MonkeyPatch):
    # Decoding would pair the answers with the wrong reads, or index past them.
    class ShortMulticall:
        def __init__(self, ctx: object) -> None:
            pass

        def aggregate3(self, calls: object) -> SimpleNamespace:
            return SimpleNamespace(call=lambda ctx: [(True, b"\x00" * 32)])

    monkeypatch.setattr(core_venue_vault, "Multicall3", ShortMulticall)
    ctx = SimpleNamespace(chain_id=hyperevm.CHAIN_ID)
    # No coins: construction reads nothing on-chain.
    venue = CoreVenueVault(ctx, VAULT, FakeInfo(), ())  # pyright: ignore[reportArgumentType]
    with pytest.raises(CoreVenueError, match="1 answers to 2 reads"):
        venue.core_usdc()


def test_from_vault_wraps_a_failing_metadata_load(monkeypatch: pytest.MonkeyPatch):
    def info(*args: Any, **kwargs: Any) -> FakeInfo:
        raise OSError("connection reset")

    monkeypatch.setattr(core_venue_vault, "Info", info)
    ctx = SimpleNamespace(chain_id=hyperevm.CHAIN_ID)
    with pytest.raises(CoreVenueError, match="read failed"):
        CoreVenueVault.from_vault(ctx, VAULT, ())  # pyright: ignore[reportArgumentType]


# reads


def test_account_value_is_signed_usd(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    assert _venue(alpha_ctx).account_value(VAULT) == Decimal("-150.25")


@pytest.mark.parametrize("read", ["account_value", "venue_position"])
def test_a_malformed_address_is_a_caller_bug(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer, read: str
):
    venue = _venue(alpha_ctx)
    with pytest.raises(ValueError) as caught:
        if read == "account_value":
            venue.account_value("0xnope")
        else:
            venue.venue_position("0xnope", "BTC")
    assert not isinstance(caught.value, CoreVenueError)


def test_the_reads_name_the_account_and_market(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    eth_calls: list[Call[Any]],
):
    # The stubs ignore their input, so the calldata is the only witness. An
    # asset index other than 0 tells a hardcoded index from the resolved one.
    venue = _venue(alpha_ctx, FakeInfo(assets={"BTC": 3}))
    reader = HyperCoreReader()
    eth_calls.clear()
    venue.account_value(OTHER)
    venue.mark_px("BTC")
    venue.venue_position(OTHER, "BTC")
    summary = reader.account_margin_summary(0, OTHER).calldata
    assert eth_calls[0].calldata == summary
    assert eth_calls[1].calldata == reader.mark_px(3).calldata
    batch = eth_calls[2].calldata
    for data in (
        reader.position(OTHER, 3).calldata,
        summary,
        reader.mark_px(3).calldata,
    ):
        assert data in batch


def test_core_usdc_reads_the_vault_s_spot_usdc(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    eth_calls: list[Call[Any]],
):
    install_core_account(btc_stubs)
    venue = _venue(alpha_ctx)
    eth_calls.clear()
    assert venue.core_usdc() == CoreSpotUsdc(
        total=CORE_SPOT_USDC_DECIMAL, hold=Decimal(0)
    )
    # One batch; the stubs ignore their input, so the calldata is the only
    # witness of the account and the token.
    [batch] = [call.calldata for call in eth_calls]
    reader = HyperCoreReader()
    assert reader.spot_balance(VAULT, USDC_TOKEN_INDEX).calldata in batch
    assert reader.token_info(USDC_TOKEN_INDEX).calldata in batch


def test_core_usdc_scales_by_core_s_wei_decimals(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # Not Core's 8: a hardcoded scale would read 100 times too much.
    install_core_account(btc_stubs)
    core_precompiles.install_token_info(
        btc_stubs, replace(USDC_TOKEN_INFO, wei_decimals=Decimals(10))
    )
    # A nonzero `hold` too, to check the read scales it by the same
    # `weiDecimals` as `total`.
    core_precompiles.install_spot_balance(
        btc_stubs,
        HyperCoreSpotBalance(total=12_345 * 10**10, hold=45 * 10**10, entry_ntl=0),
    )
    core_usdc = _venue(alpha_ctx).core_usdc()
    assert core_usdc == CoreSpotUsdc(total=Decimal(12_345), hold=Decimal(45))
    assert core_usdc.free == Decimal(12_300)


def test_a_hold_of_the_whole_total_reads_as_nothing_free(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    install_core_account(btc_stubs)
    install_core_spot(btc_stubs, hold_usdc=CORE_SPOT_USDC)
    core_usdc = _venue(alpha_ctx).core_usdc()
    assert core_usdc.total == CORE_SPOT_USDC_DECIMAL
    assert core_usdc.free == 0


def test_a_hold_over_the_total_raises(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # Core never reports one; a negative `free` would size no margin move.
    install_core_account(btc_stubs)
    install_core_spot(btc_stubs, hold_usdc=CORE_SPOT_USDC + 1)
    with pytest.raises(CoreVenueError, match="hold <= total"):
        _venue(alpha_ctx).core_usdc()


@pytest.mark.parametrize(("total", "hold"), [("1", "1.00000001"), ("1", "-0.5")])
def test_core_spot_usdc_rejects_a_hold_outside_the_total(total: str, hold: str):
    with pytest.raises(ValueError, match="hold <= total"):
        CoreSpotUsdc(total=Decimal(total), hold=Decimal(hold))


@pytest.mark.parametrize(
    ("precompile", "read"),
    [
        (core_precompiles.SPOT_BALANCE_PRECOMPILE, "spotBalance"),
        (core_precompiles.TOKEN_INFO_PRECOMPILE, "tokenInfo"),
    ],
)
def test_an_unanswered_core_usdc_read_raises(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer, precompile: str, read: str
):
    # The fork's empty precompile would otherwise pass for "no USDC".
    install_core_account(btc_stubs)
    btc_stubs.set_code(precompile, b"")
    with pytest.raises(CoreVenueError, match=read):
        _venue(alpha_ctx).core_usdc()


def test_mark_px(alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer):
    assert _venue(alpha_ctx).mark_px("BTC") == Decimal("100012.5")


def test_a_zero_mark_px_raises(alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer):
    # What Core answers for a market it does not have.
    venue = _venue(alpha_ctx)
    core_precompiles.install_mark_px(btc_stubs, 0)
    with pytest.raises(CoreVenueError, match="price must be positive"):
        venue.mark_px("BTC")


# 0.77 long at 2 sz decimals, entered at $2 500; mark $2 501.5 (4 decimals).
LONG_2DP = HyperCorePosition(
    szi=77, entry_ntl=1_925_000_000, isolated_raw_usd=0, leverage=10, is_isolated=False
)


@pytest.mark.parametrize(
    ("sz_decimals", "position", "mark_raw", "expected"),
    [
        (
            BTC_SZ_DECIMALS,
            SHORT,
            MARK_RAW,
            VenuePerpPosition(
                coin="BTC",
                szi=Decimal("-0.77193"),
                entry_px=Decimal("100000"),
                margin_used=Decimal("3859.65"),
                position_value=Decimal("0.77193") * Decimal("100012.5"),
                liquidation_px=None,
                leverage=20,
                is_cross=True,
            ),
        ),
        (
            2,
            LONG_2DP,
            25_015_000,
            VenuePerpPosition(
                coin="BTC",
                szi=Decimal("0.77"),
                entry_px=Decimal("2500"),
                margin_used=Decimal("3859.65"),
                position_value=Decimal("0.77") * Decimal("2501.5"),
                liquidation_px=None,
                leverage=10,
                is_cross=True,
            ),
        ),
    ],
    ids=["short", "long, 2 sz decimals"],
)
def test_venue_position_parses_the_scales(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    sz_decimals: int,
    position: HyperCorePosition,
    mark_raw: int,
    expected: VenuePerpPosition,
):
    core_precompiles.install_perp_asset_info(
        btc_stubs, replace(BTC_INFO, sz_decimals=Decimals(sz_decimals))
    )
    core_precompiles.install_position(btc_stubs, position)
    core_precompiles.install_mark_px(btc_stubs, mark_raw)
    assert _venue(alpha_ctx).venue_position(VAULT, "BTC") == expected


def test_venue_position_reads_isolated_margin(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    core_precompiles.install_position(
        btc_stubs, replace(SHORT, is_isolated=True, isolated_raw_usd=500_000_000)
    )
    position = _venue(alpha_ctx).venue_position(VAULT, "BTC")
    assert position is not None
    assert not position.is_cross
    # The account's figure, not the isolated one (the per-position margin is
    # not read yet).
    assert position.margin_used == Decimal("3859.65")


def test_venue_position_flat_is_none(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # A flat account still reports its leverage setting.
    core_precompiles.install_position(btc_stubs, replace(SHORT, szi=0, entry_ntl=0))
    assert _venue(alpha_ctx).venue_position(VAULT, "BTC") is None


def test_venue_position_flat_needs_no_mark(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    # Unlike `mark_px`, which raises on a zero: a flat account prices nothing.
    venue = _venue(alpha_ctx)
    core_precompiles.install_position(btc_stubs, replace(SHORT, szi=0, entry_ntl=0))
    core_precompiles.install_mark_px(btc_stubs, 0)
    assert venue.venue_position(VAULT, "BTC") is None


def test_venue_position_reads_in_one_eth_call(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    eth_calls: list[Call[Any]],
):
    # Three separate reads would pass every value check above, and pair a new
    # size with an old margin when a fill lands between them.
    venue = _venue(alpha_ctx)
    eth_calls.clear()
    assert venue.venue_position(VAULT, "BTC") is not None
    assert len(eth_calls) == 1


def test_venue_position_refuses_an_empty_batch_answer(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    eth_calls: list[Call[Any]],
):
    # What a node glitch, or a missing Multicall3, looks like: the batch is
    # not split into three reads at three Core states.
    venue = _venue(alpha_ctx)
    btc_stubs.set_code(Multicall3(alpha_ctx).address, b"")
    eth_calls.clear()
    with pytest.raises(CoreVenueError, match="read failed"):
        venue.venue_position(VAULT, "BTC")
    assert len(eth_calls) == 1


@pytest.mark.parametrize(
    ("position", "mark_raw", "match"),
    [
        (replace(SHORT, leverage=0), MARK_RAW, "leverage"),
        (replace(SHORT, entry_ntl=0), MARK_RAW, "entry_px"),
        (SHORT, 0, "price must be positive"),
    ],
)
def test_venue_position_refuses_a_bad_venue_value(
    alpha_ctx: Web3Context,
    btc_stubs: AnvilForkContainer,
    position: HyperCorePosition,
    mark_raw: int,
    match: str,
):
    venue = _venue(alpha_ctx)
    core_precompiles.install_position(btc_stubs, position)
    core_precompiles.install_mark_px(btc_stubs, mark_raw)
    with pytest.raises(CoreVenueError, match=match):
        venue.venue_position(VAULT, "BTC")


@pytest.mark.parametrize(
    "precompile",
    [
        core_precompiles.POSITION2_PRECOMPILE,
        core_precompiles.ACCOUNT_MARGIN_SUMMARY_PRECOMPILE,
        core_precompiles.MARK_PX_PRECOMPILE,
    ],
)
def test_venue_position_refuses_a_batch_with_a_read_missing(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer, precompile: str
):
    # The fork's empty answer, inside the batch: never a 0, and never re-read
    # alone at a later state.
    venue = _venue(alpha_ctx)
    btc_stubs.set_code(precompile, b"")
    with pytest.raises(CoreVenueError, match="no answer in the batch"):
        venue.venue_position(VAULT, "BTC")


def test_account_value_refuses_an_empty_answer(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    venue = _venue(alpha_ctx)
    btc_stubs.set_code(core_precompiles.ACCOUNT_MARGIN_SUMMARY_PRECOMPILE, b"")
    with pytest.raises(CoreVenueError, match="read failed"):
        venue.account_value(VAULT)


def test_funding_since_reads_the_ledger(
    alpha_ctx: Web3Context, btc_stubs: AnvilForkContainer
):
    page = [funding_record(1_000, "0.000091")]
    info = FakeInfo([page, page])
    entries = _venue(alpha_ctx, info).funding_since(VAULT, 500)
    assert entries == [funding_entry(1_000, "0.000091", funding_rate="0.0000103496")]
    assert info.calls == [(VAULT, 500), (VAULT, 1_000)]


@pytest.mark.parametrize(
    "usdc", [0, -1, 1.0, True], ids=["zero", "negative", "float", "bool"]
)
def test_sent_transfer_rejects_an_amount_that_moved_nothing(usdc: object) -> None:
    # A mined transfer that moved nothing is the venue's refusal, never a
    # SentTransfer.
    with pytest.raises(ValueError, match="SentTransfer.usdc"):
        SentTransfer(usdc=usdc, tx=STUB_TX)  # type: ignore[arg-type]


# orders

CORE_WRITER = Web3.to_checksum_address("0x" + "33" * 20)
RAW_ACTION_TOPIC = Web3.keccak(text="RawAction(address,bytes)")
TRANSFER_TOPIC = Web3.keccak(text="Transfer(address,address,uint256)")
# CoreWriter's action header: encoding version 1, then the 3-byte action id.
LIMIT_ORDER_HEADER = bytes([1, 0, 0, 1])
USD_CLASS_TRANSFER_HEADER = bytes([1, 0, 0, 7])
IOC = 3
# The limit order's limit_px and sz are integers at 1e8.
ORDER_DECIMALS = 8
CLOID = STUB_CLOID
# 0.0003 BTC at ~$100 000: about $30, under the sandbox's per-order cap.
SIZE = Decimal("0.0003")
SIZE_INT = 30_000  # SIZE at 1e8
SELL_PX = Decimal("99000")
SELL_PX_INT = 9_900_000_000_000  # SELL_PX at 1e8
BUY_PX = Decimal("101000")
# $100: well under the vault's USDC, so the deposit fuse sends all of it.
TRANSFER_USDC = Amount(100 * 10**hyperevm.USDC_DECIMALS)
# $100: under the stubbed Core spot USDC and the sandbox's transfer cap.
MOVE_USD = Decimal("100")
MOVE_USD6 = 100_000_000  # MOVE_USD at 1e6
# The margin fuse's pending window when `WindowTransferSeconds` is unset.
DEFAULT_TRANSFER_WINDOW_S = 2
# The trading stubs' Core L1 block; it stays there unless a test moves it.
TRADING_L1_BLOCK = 1_000
# Distinct from the trading stubs' L1 block, so its read-back is this test's.
L1_BLOCK = 4_321_987


@pytest.fixture
def trading_stubs(btc_stubs: AnvilForkContainer) -> AnvilForkContainer:
    """Core as it answers for an activated vault account short BTC that may
    trade: the order fuse asks `0x810`, and the market-55 refresh after
    `execute` reads the account and the venue position."""
    install_core_account(btc_stubs)
    core_precompiles.install_withdrawable(btc_stubs, 0)
    core_precompiles.install_l1_block_number(btc_stubs, TRADING_L1_BLOCK)
    return btc_stubs


@pytest.fixture
def sandbox_venue(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, trading_stubs: AnvilForkContainer
) -> CoreVenueVault:
    """The venue of the sandbox vault, signing as the test wallet."""
    return _venue(alpha_ctx, vault=funded_sandbox.instance.plasma_vault)


@pytest.fixture
def failing_send(monkeypatch: pytest.MonkeyPatch) -> Callable[[Exception], list[bytes]]:
    """Make every `Call.send` from here on raise the given exception instead
    of sending; returns the calldata of each attempt, in order."""

    def install(failure: Exception) -> list[bytes]:
        attempts: list[bytes] = []

        def fail(self: Call[Any], ctx: Web3Context) -> TxReceipt:
            attempts.append(self.data)
            raise failure

        monkeypatch.setattr(Call, "send", fail)
        return attempts

    return install


def _logs(ctx: Web3Context, tx_hash: str, address: str, topic: bytes) -> list[Any]:
    """Every log `address` emitted with `topic` in the transaction."""
    receipt = ctx.web3.eth.get_transaction_receipt(tx_hash)  # pyright: ignore[reportArgumentType]
    return [
        log
        for log in receipt["logs"]
        if log["address"] == address and log["topics"][0] == topic
    ]


def _topic_address(topic: bytes) -> str:
    return Web3.to_checksum_address(topic[-20:])


def _raw_actions(ctx: Web3Context, tx_hash: str) -> list[tuple[str, bytes]]:
    """(user, action) of every CoreWriter `RawAction` the transaction logged."""
    return [
        (_topic_address(log["topics"][1]), decode(["bytes"], log["data"])[0])
        for log in _logs(ctx, tx_hash, CORE_WRITER, RAW_ACTION_TOPIC)
    ]


def _usdc_transfers(ctx: Web3Context, tx_hash: str) -> list[tuple[str, str, int]]:
    """(from, to, value) of every USDC `Transfer` the transaction logged. Read
    from the token's own logs, independently of the fuse event the venue
    decodes."""
    return [
        (
            _topic_address(log["topics"][1]),
            _topic_address(log["topics"][2]),
            decode(["uint256"], log["data"])[0],
        )
        for log in _logs(ctx, tx_hash, hyperevm.USDC, TRANSFER_TOPIC)
    ]


def _nonce(ctx: Web3Context) -> int:
    return mined_nonce(ctx, TEST_WALLET)


def _revert_match(error_signature: str) -> str:
    """The match for a write refused at the gas estimate with that custom
    error: web3 reports it by its raw selector."""
    selector = function_signature_to_4byte_selector(error_signature)
    return f"reverts, not sent: .*0x{selector.hex()}"


def _assert_refused_before_send(
    ctx: Web3Context, write: Callable[[], object], match: str
) -> None:
    """`write` raises a refusal, never an uncertain error, and sends nothing."""
    nonce = _nonce(ctx)
    with pytest.raises(CoreVenueError, match=match) as caught:
        write()
    assert not isinstance(caught.value, CoreVenueUncertainError)
    assert _nonce(ctx) == nonce


def _assert_rejected_before_send(
    ctx: Web3Context, write: Callable[[], object], match: str
) -> None:
    """`write` raises a caller bug (`ValueError`, never a venue error) and
    sends nothing."""
    nonce = _nonce(ctx)
    with pytest.raises(ValueError, match=match) as caught:
        write()
    assert not isinstance(caught.value, CoreVenueError)
    assert _nonce(ctx) == nonce


# Each venue write, called with valid arguments, for the error-path tests every
# write shares.
WRITES: dict[str, Callable[[CoreVenueVault], object]] = {
    "order": lambda venue: venue.order("BTC", False, SIZE, SELL_PX, cloid=CLOID),
    "refresh": lambda venue: venue.refresh_core_market(),
    "transfer to Core": lambda venue: venue.transfer_to_core(TRANSFER_USDC),
    "transfer to perp": lambda venue: venue.transfer_to_perp(MOVE_USD),
}
each_write = pytest.mark.parametrize(
    "write", list(WRITES.values()), ids=list(WRITES.keys())
)


def _limit_order(
    asset: int, is_buy: bool, limit_px: int, sz: int, reduce_only: bool, cloid: int
) -> bytes:
    """A CoreWriter limit-order action, spelled out independently of the SDK
    so it checks the fuse's encoding; `limit_px` and `sz` are 1e8 integers."""
    return LIMIT_ORDER_HEADER + encode(
        ["uint32", "bool", "uint64", "uint64", "bool", "uint8", "uint128"],
        [asset, is_buy, limit_px, sz, reduce_only, IOC, cloid],
    )


def _usd_class_transfer_to_perp(usd6: int) -> bytes:
    """A CoreWriter USD class transfer, spot to perp, spelled out
    independently of the SDK: (uint64 ntl, bool toPerp)."""
    return USD_CLASS_TRANSFER_HEADER + encode(["uint64", "bool"], [usd6, True])


def test_conforms_to_core_venue(sandbox_venue: CoreVenueVault):
    assert isinstance(sandbox_venue, CoreVenue)


def test_pending_state_reads_through_the_vault(
    sandbox_venue: CoreVenueVault, trading_stubs: AnvilForkContainer
):
    # A fresh vault is not pending whatever the read does, so the read is
    # proved by the stubbed L1 block coming back: the reader, delegatecalled
    # by the vault, asks the precompile for it.
    core_precompiles.install_l1_block_number(trading_stubs, L1_BLOCK)
    state = sandbox_venue.pending_state()
    assert state.is_action_pending is False
    assert state.current_l1_block == L1_BLOCK
    # A fresh vault has no action recorded, so the contract holds 0 for both
    # times; the read turns each 0 into None, as 0 would log as 1970.
    assert (state.pending_until, state.timeout_at) == (None, None)


@pytest.mark.parametrize(
    ("is_buy", "limit_px", "reduce_only", "limit_px_int"),
    [
        (False, SELL_PX, False, SELL_PX_INT),
        (True, BUY_PX, True, 10_100_000_000_000),
    ],
    ids=["sell", "reduce-only buy"],
)
def test_order_queues_one_ioc_limit_order(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    is_buy: bool,
    limit_px: Decimal,
    reduce_only: bool,
    limit_px_int: int,
):
    sent = sandbox_venue.order("BTC", is_buy, SIZE, limit_px, reduce_only, cloid=CLOID)
    assert sent.cloid == CLOID
    tx = assert_sent_fits_small_block(sent.tx)
    expected = _limit_order(0, is_buy, limit_px_int, SIZE_INT, reduce_only, CLOID)
    assert _raw_actions(alpha_ctx, tx.tx_hash) == [
        (sandbox_venue.account_address, expected)
    ]


def test_order_names_the_resolved_asset(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    trading_stubs: AnvilForkContainer,
    failing_send: Callable[[Exception], list[bytes]],
):
    # The sandbox grants asset 0 only, so another asset is checked on the
    # calldata, not sent: an asset other than 0 tells a hardcoded one from the
    # resolved one.
    venue = _venue(
        alpha_ctx,
        FakeInfo(assets={"BTC": 3}),
        vault=funded_sandbox.instance.plasma_vault,
    )
    attempts = failing_send(OSError("not sent"))
    with pytest.raises(CoreVenueUncertainError):
        venue.order("BTC", False, SIZE, SELL_PX, cloid=CLOID)
    fuse_call = HyperCoreOrderFuse(hyperevm.HYPERCORE_ORDER_FUSE).enter(
        asset=HyperCoreAsset(3),
        is_buy=False,
        limit_px=SELL_PX_INT,
        sz=SIZE_INT,
        tif=TimeInForce.IOC,
        cloid=HyperCoreClientOrderId(CLOID),
    )
    assert attempts == [funded_sandbox.vault.execute([fuse_call]).data]


def test_order_refusals_are_certain(
    alpha_ctx: Web3Context, sandbox_venue: CoreVenueVault
):
    # The vault's first order lands; a second in the same L1 block is
    # refused at the gas estimate, so nothing was sent and the caller may step
    # again.
    first = sandbox_venue.order("BTC", False, SIZE, SELL_PX, cloid=CLOID)
    assert_sent_fits_small_block(first.tx)
    _assert_refused_before_send(
        alpha_ctx,
        lambda: sandbox_venue.order("BTC", False, SIZE, SELL_PX, cloid=CLOID + 1),
        "reverts, not sent",
    )


@pytest.mark.parametrize(
    ("setup", "size"),
    [
        (
            lambda anvil: core_precompiles.install_core_user_exists(anvil, False),
            SIZE,
        ),
        # About $100: over the sandbox's per-order cap.
        (lambda anvil: None, Decimal("0.001")),
    ],
    ids=["account not activated", "over the order cap"],
)
def test_order_the_fuse_refuses(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    trading_stubs: AnvilForkContainer,
    setup: Any,
    size: Decimal,
):
    setup(trading_stubs)
    _assert_refused_before_send(
        alpha_ctx,
        lambda: sandbox_venue.order("BTC", False, size, SELL_PX, cloid=CLOID),
        "reverts, not sent",
    )


@each_write
def test_a_write_reverted_on_chain_is_a_refusal(
    sandbox_venue: CoreVenueVault,
    failing_send: Callable[[Exception], list[bytes]],
    write: Callable[[CoreVenueVault], object],
):
    # A transaction that passed its gas estimate and reverted when mined.
    failing_send(TransactionError("Transaction failed", revert_reason="no"))
    with pytest.raises(CoreVenueError, match="reverted on chain") as caught:
        write(sandbox_venue)
    assert not isinstance(caught.value, CoreVenueUncertainError)


def test_refresh_stores_the_core_account_value(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, sandbox_venue: CoreVenueVault
):
    market_value = funded_sandbox.vault.total_assets_in_market(HYPERCORE_MARKET)
    assert market_value.call(alpha_ctx) != CORE_ACCOUNT_USDC
    assert_sent_fits_small_block(sandbox_venue.refresh_core_market())
    assert market_value.call(alpha_ctx) == CORE_ACCOUNT_USDC


def test_refresh_refused_is_certain(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, sandbox_venue: CoreVenueVault
):
    funded_sandbox.access_manager.revoke_role(
        Roles.UPDATE_MARKETS_BALANCES_ROLE, TEST_WALLET
    ).send(alpha_ctx)
    _assert_refused_before_send(
        alpha_ctx, sandbox_venue.refresh_core_market, "refresh reverts, not sent"
    )


def test_transfer_to_core_sends_the_vault_s_usdc(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, sandbox_venue: CoreVenueVault
):
    vault_usdc = funded_sandbox.usdc.balance_of(funded_sandbox.instance.plasma_vault)
    before = vault_usdc.call(alpha_ctx)
    sent = sandbox_venue.transfer_to_core(TRANSFER_USDC)
    tx = assert_sent_fits_small_block(sent.tx)
    assert sent.usdc == TRANSFER_USDC
    assert before - vault_usdc.call(alpha_ctx) == TRANSFER_USDC
    assert _usdc_transfers(alpha_ctx, tx.tx_hash) == [
        (sandbox_venue.account_address, USDC_CORE_DEPOSIT_WALLET, TRANSFER_USDC)
    ]
    # The stubbed Core spot balance never shows the credit, so the transfer
    # waits for it until its timeout.
    state = sandbox_venue.pending_state()
    assert state.is_action_pending is True
    assert state.action_class == HyperCoreActionClass.TRANSFER
    assert state.timeout_at is not None


def test_transfer_to_core_sends_at_most_the_vault_s_usdc(
    alpha_ctx: Web3Context, funded_sandbox: Sandbox, sandbox_venue: CoreVenueVault
):
    vault_usdc = funded_sandbox.usdc.balance_of(funded_sandbox.instance.plasma_vault)
    held = vault_usdc.call(alpha_ctx)
    sent = sandbox_venue.transfer_to_core(Amount(held + 1))
    tx = assert_sent_fits_small_block(sent.tx)
    # What left the vault, as the venue reports it and as the token logged it.
    assert sent.usdc == held
    assert vault_usdc.call(alpha_ctx) == 0
    assert _usdc_transfers(alpha_ctx, tx.tx_hash) == [
        (sandbox_venue.account_address, USDC_CORE_DEPOSIT_WALLET, held)
    ]


def test_transfer_to_core_from_a_vault_with_no_usdc_is_a_refusal(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    sandbox_venue: CoreVenueVault,
):
    vault = funded_sandbox.instance.plasma_vault
    vault_usdc = funded_sandbox.usdc.balance_of(vault)
    anvil.set_balance(vault, 10**19)  # gas for the impersonated vault
    as_vault = ForkedWeb3Context.from_url(url=anvil.http_url, impersonate=vault)
    funded_sandbox.usdc.transfer(TEST_WALLET, vault_usdc.call(alpha_ctx)).send(as_vault)
    assert vault_usdc.call(alpha_ctx) == 0
    # The fuse returns early: the transaction mines and moves nothing, so
    # nothing goes pending either.
    with pytest.raises(CoreVenueError, match="sent nothing") as caught:
        sandbox_venue.transfer_to_core(TRANSFER_USDC)
    assert not isinstance(caught.value, CoreVenueUncertainError)
    assert sandbox_venue.pending_state().is_action_pending is False


@pytest.mark.parametrize(
    "events",
    [
        pytest.param(
            HyperCoreEventDecodeError("malformed"), id="event does not decode"
        ),
        pytest.param(2, id="two deposit events"),
    ],
)
def test_transfer_to_core_with_an_unreadable_outcome_is_uncertain(
    monkeypatch: pytest.MonkeyPatch,
    sandbox_venue: CoreVenueVault,
    events: Exception | int,
):
    # Mined, and the USDC has left: what moved is unknown, never refused.
    real = core_venue_vault.find_hypercore_events

    def find(receipt: TxReceipt, name: str) -> list[Any]:
        if isinstance(events, Exception):
            raise events
        return real(receipt, name) * events

    monkeypatch.setattr(core_venue_vault, "find_hypercore_events", find)
    with pytest.raises(CoreVenueUncertainError, match="mined"):
        sandbox_venue.transfer_to_core(TRANSFER_USDC)


@pytest.mark.parametrize(
    "usd", [MOVE_USD, MOVE_USD + Decimal("0.0000009")], ids=["exact", "floored"]
)
def test_transfer_to_perp_queues_one_usd_class_transfer(
    alpha_ctx: Web3Context, sandbox_venue: CoreVenueVault, usd: Decimal
):
    tx = assert_sent_fits_small_block(sandbox_venue.transfer_to_perp(usd))
    assert _raw_actions(alpha_ctx, tx.tx_hash) == [
        (sandbox_venue.account_address, _usd_class_transfer_to_perp(MOVE_USD6))
    ]
    state = sandbox_venue.pending_state()
    assert state.is_action_pending is True
    assert state.action_class == HyperCoreActionClass.TRANSFER


def test_transfer_to_perp_settles_after_the_window_and_an_l1_block(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    trading_stubs: AnvilForkContainer,
):
    # No Core credit to wait for: time past the window and a later L1 block
    # settle the move, and the next write goes through.
    core_precompiles.install_l1_block_number(trading_stubs, L1_BLOCK)
    assert_sent_fits_small_block(sandbox_venue.transfer_to_perp(MOVE_USD))
    web3 = alpha_ctx.web3
    web3.provider.make_request(
        RPCEndpoint("evm_increaseTime"), [DEFAULT_TRANSFER_WINDOW_S + 1]
    )
    web3.provider.make_request(RPCEndpoint("evm_mine"), [])
    assert sandbox_venue.pending_state().is_action_pending is True
    core_precompiles.install_l1_block_number(trading_stubs, L1_BLOCK + 1)
    assert sandbox_venue.pending_state().is_action_pending is False
    assert_sent_fits_small_block(sandbox_venue.refresh_core_market())


def _hold_all_but_move_usd(anvil: AnvilForkContainer) -> None:
    """Hold part of the stubbed Core spot USDC, leaving exactly MOVE_USD free:
    the fuse limits a move by `total - hold` (`core_usdc().free`)."""
    install_core_spot(anvil, hold_usdc=CORE_SPOT_USDC - MOVE_USD6)


def _fund_core_spot_over_the_cap(anvil: AnvilForkContainer) -> None:
    """Core spot USDC above the transfer cap, so only the cap can refuse a
    move just over it."""
    install_core_spot(anvil, total_usdc=SANDBOX_GUARDS.expected_tvl_usd6 + 2)


# Provisioning caps one margin transfer at V, the expected TVL.
CAP_USD = usd_from_raw(SANDBOX_GUARDS.expected_tvl_usd6)


@pytest.mark.parametrize(
    ("setup", "usd", "usd6"),
    [
        (_hold_all_but_move_usd, MOVE_USD, MOVE_USD6),
        (
            _fund_core_spot_over_the_cap,
            CAP_USD,
            SANDBOX_GUARDS.expected_tvl_usd6,
        ),
    ],
    ids=["all the free Core spot USDC", "the cap"],
)
def test_transfer_to_perp_moves_up_to_the_limit(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    trading_stubs: AnvilForkContainer,
    setup: Any,
    usd: Decimal,
    usd6: int,
):
    setup(trading_stubs)
    tx = assert_sent_fits_small_block(sandbox_venue.transfer_to_perp(usd))
    [(_, action)] = _raw_actions(alpha_ctx, tx.tx_hash)
    assert action == _usd_class_transfer_to_perp(usd6)


def test_the_free_core_spot_usdc_read_is_what_the_fuse_moves(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    trading_stubs: AnvilForkContainer,
):
    # The read's `free` and the fuse's `total - hold` must agree: the margin
    # step sizes a move from the one, the fuse refuses by the other.
    _hold_all_but_move_usd(trading_stubs)
    free = sandbox_venue.core_usdc().free
    assert free == MOVE_USD
    tx = assert_sent_fits_small_block(sandbox_venue.transfer_to_perp(free))
    [(_, action)] = _raw_actions(alpha_ctx, tx.tx_hash)
    assert action == _usd_class_transfer_to_perp(MOVE_USD6)


@pytest.mark.parametrize(
    ("setup", "usd", "error"),
    [
        (
            lambda anvil: core_precompiles.install_core_user_exists(anvil, False),
            MOVE_USD,
            "AccountNotActivated()",
        ),
        (
            _hold_all_but_move_usd,
            MOVE_USD + Decimal("0.000001"),
            "InsufficientSpotBalance(uint256,uint256)",
        ),
        (
            _fund_core_spot_over_the_cap,
            CAP_USD + Decimal("0.000001"),
            "ExceedsCap(uint64,uint240)",
        ),
    ],
    ids=["account not activated", "over the free Core spot USDC", "over the cap"],
)
def test_transfer_to_perp_the_fuse_refuses(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    trading_stubs: AnvilForkContainer,
    setup: Any,
    usd: Decimal,
    error: str,
):
    setup(trading_stubs)
    _assert_refused_before_send(
        alpha_ctx,
        lambda: sandbox_venue.transfer_to_perp(usd),
        _revert_match(f"HyperCoreMarginFuse{error}"),
    )


@each_write
@pytest.mark.parametrize(
    "transfer",
    [
        lambda venue: venue.transfer_to_core(TRANSFER_USDC).tx,
        lambda venue: venue.transfer_to_perp(MOVE_USD),
    ],
    ids=["after a transfer to Core", "after a transfer to perp"],
)
def test_a_write_refused_while_a_transfer_is_pending(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    write: Callable[[CoreVenueVault], object],
    transfer: Callable[[CoreVenueVault], SentTx],
):
    assert_sent_fits_small_block(transfer(sandbox_venue))
    assert sandbox_venue.pending_state().is_action_pending is True
    _assert_refused_before_send(
        alpha_ctx,
        lambda: write(sandbox_venue),
        _revert_match("HyperCoreActionPending(uint64)"),
    )


def test_transfer_to_core_of_zero_sends_nothing(
    alpha_ctx: Web3Context, sandbox_venue: CoreVenueVault
):
    _assert_rejected_before_send(
        alpha_ctx,
        lambda: sandbox_venue.transfer_to_core(Amount(0)),
        "amount must be greater than zero",
    )


def test_transfer_to_perp_flooring_to_zero_sends_nothing(
    alpha_ctx: Web3Context, sandbox_venue: CoreVenueVault
):
    # Floors to zero, which the SDK refuses before anything is built.
    _assert_rejected_before_send(
        alpha_ctx,
        lambda: sandbox_venue.transfer_to_perp(Decimal("0.0000009")),
        "usd6 must be greater than zero",
    )


@each_write
@pytest.mark.parametrize(
    "failure",
    [
        TimeExhausted("no receipt"),
        OSError("connection reset"),
        # What web3 raises for an RPC answer that is not JSON, also after the
        # broadcast: a ValueError, yet not a caller bug.
        json.JSONDecodeError("Expecting value", "<html>", 0),
    ],
    ids=["no receipt", "transport", "unparsable answer"],
)
def test_a_write_with_no_outcome_is_uncertain(
    sandbox_venue: CoreVenueVault,
    failing_send: Callable[[Exception], list[bytes]],
    failure: Exception,
    write: Callable[[CoreVenueVault], object],
):
    failing_send(failure)
    with pytest.raises(CoreVenueUncertainError, match="outcome unknown"):
        write(sandbox_venue)


@pytest.mark.parametrize(
    ("size", "limit_px", "cloid", "match"),
    [
        (Decimal("0.000301"), SELL_PX, CLOID, "off the lot grid"),
        (SIZE, Decimal("99000.5"), CLOID, "off the tick grid"),
        (Decimal("0"), SELL_PX, CLOID, "order size must be > 0"),
        (SIZE, Decimal("0"), CLOID, "price must be positive"),
        (SIZE, SELL_PX, 0, "cloid"),
    ],
    ids=["size", "price", "zero size", "zero price", "zero cloid"],
)
def test_order_a_bad_argument_sends_nothing(
    alpha_ctx: Web3Context,
    sandbox_venue: CoreVenueVault,
    size: Decimal,
    limit_px: Decimal,
    cloid: int,
    match: str,
):
    # Even where the fuse would refuse it too: a refusal it reports after an
    # asynchronous send would reach nobody.
    _assert_rejected_before_send(
        alpha_ctx,
        lambda: sandbox_venue.order("BTC", False, size, limit_px, cloid=cloid),
        match,
    )


def test_order_refuses_a_coin_not_resolved(
    alpha_ctx: Web3Context, sandbox_venue: CoreVenueVault
):
    _assert_refused_before_send(
        alpha_ctx,
        lambda: sandbox_venue.order("ETH", False, SIZE, SELL_PX, cloid=CLOID),
        "'ETH' was not resolved",
    )


@each_write
def test_a_write_needs_a_signer(
    anvil: AnvilForkContainer,
    funded_sandbox: Sandbox,
    trading_stubs: AnvilForkContainer,
    write: Callable[[CoreVenueVault], object],
):
    read_only = Web3Context.from_url(url=anvil.http_url)
    venue = _venue(read_only, vault=funded_sandbox.instance.plasma_vault)
    with pytest.raises(ValueError, match="no signer"):
        write(venue)


@each_write
def test_a_write_with_no_key_is_uncertain(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    trading_stubs: AnvilForkContainer,
    write: Callable[[CoreVenueVault], object],
):
    # A signer address with no key passes the signer check, and the send's
    # refusal is a ValueError like those after the broadcast: the safe
    # reading is the uncertain one. Nothing is sent.
    keyless = Web3Context(alpha_ctx.web3, alpha_ctx.chain_id, signer=TEST_WALLET)
    venue = _venue(keyless, vault=funded_sandbox.instance.plasma_vault)
    nonce = _nonce(alpha_ctx)
    with pytest.raises(CoreVenueUncertainError, match="Private key required"):
        write(venue)
    assert _nonce(alpha_ctx) == nonce


# the tick


def _floor_to_lot(btc: Decimal) -> Decimal:
    # Independent of `normalize_sz`, so a bug there cannot pass on both sides
    # of the assertion.
    return btc.quantize(Decimal(1).scaleb(-BTC_SZ_DECIMALS), rounding=ROUND_DOWN)


def _order_int(value: Decimal) -> int:
    """`value` at 1e8, which it must fit exactly: truncating here would
    match an encoding that truncates too."""
    scaled = value.scaleb(ORDER_DECIMALS)
    assert scaled == scaled.to_integral_value(), f"{value} is off the 1e8 grid"
    return int(scaled)


# A short larger than one step buys: the hedge ahead of the spot leg.
SHORT_AHEAD_BTC = Decimal("0.001")
# A perp account value at the margin target `M` or above, which leaves the
# margin stage nothing to move. A value at or above
# (idle + UBTC + Core spot USDC) / MARGIN_LEVERAGE is at or above `M`; the
# vault holds no UBTC before the tick, and the test asserts the rest.
TICK_PERP_ACCOUNT_VALUE_USDC = 25_000 * 10**hyperevm.USDC_DECIMALS


def _set_up_tick(
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    venue: CoreVenueVault,
    spot_leg: SpotLeg,
    stubs: AnvilForkContainer,
    *,
    short_btc: Decimal,
    mark_per_feed: int = 1,
) -> tuple[AlphaBot, Decimal]:
    """The alpha bot of the sandbox vault, with Core stubbed for a tick: the
    mark at `mark_per_feed` times the price the sandbox's UBTC feed reports,
    a short of `short_btc`, and the perp account value at
    TICK_PERP_ACCOUNT_VALUE_USDC. Asserts the premises every tick test
    shares; returns the bot and the mark."""
    mark_raw = (
        mark_per_feed
        * sandbox.ubtc_feed_answer
        // 10 ** (price_feed.FEED_DECIMALS - MARK_DECIMALS)
    )
    core_precompiles.install_mark_px(stubs, mark_raw)
    mark_px = Decimal(mark_raw).scaleb(-MARK_DECIMALS)
    szi = -int(short_btc.scaleb(BTC_SZ_DECIMALS))
    entry_ntl = int(short_btc * mark_px * USD6)
    core_precompiles.install_position(
        stubs, replace(SHORT, szi=szi, entry_ntl=entry_ntl)
    )
    install_core_account(stubs, perp_account_value_usdc=TICK_PERP_ACCOUNT_VALUE_USDC)
    # The NAV-jump breaker skips a stored value of 0, so the jump to the
    # stubbed account passes; a changed fixture order fails here, not as a
    # revert.
    stored = sandbox.vault.total_assets_in_market(HYPERCORE_MARKET)
    assert stored.call(alpha_ctx) == 0, (
        "premise: market 55 stores 0 (the deposit ran before Core knew the account)"
    )
    assert (
        TICK_PERP_ACCOUNT_VALUE_USDC * MARGIN_LEVERAGE
        >= int(DEPOSIT_USDC) + CORE_SPOT_USDC
    ), "premise: the perp account value is at the margin target or above"
    return _tick_bot(sandbox, venue, spot_leg), mark_px


def _tick_bot(sandbox: Sandbox, venue: CoreVenueVault, spot_leg: SpotLeg) -> AlphaBot:
    """The alpha bot of the sandbox vault over the real spot leg and venue."""
    config = load_config(
        env(
            PLASMA_VAULT_ADDRESS=sandbox.instance.plasma_vault,
            MAX_STEP_USD=str(SANDBOX_MAX_STEP_USD),
        )
    )
    return AlphaBot(
        spot=spot_leg,
        perp=PerpLeg(venue, config.perp),
        core=venue,
        config=config,
    )


@pytest.mark.parametrize(
    ("short_btc", "mark_per_feed", "direction", "clamped_by"),
    [
        (Decimal(0), 1, "increase", None),
        (Decimal(0), 2, "increase", "max_step"),
        (SHORT_AHEAD_BTC, 1, "decrease", "max_step"),
    ],
    ids=["unclamped", "clamped", "buy-back"],
)
def test_the_tick_hedges_the_sandbox_vault(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    sandbox_venue: CoreVenueVault,
    spot_leg: SpotLeg,
    trading_stubs: AnvilForkContainer,
    short_btc: Decimal,
    mark_per_feed: int,
    direction: str,
    clamped_by: str | None,
):
    # Marked at a multiple of the price the sandbox's UBTC feed reports. The
    # swap pays its fees below the feed price, so from flat at 1x the hedge of
    # what it bought stays under the step cap and is the realized UBTC itself;
    # at 2x the cap binds, at MAX_STEP_USD's worth of BTC at the mark. A short
    # of SHORT_AHEAD_BTC exceeds what one step buys by more than the cap.
    bot, mark_px = _set_up_tick(
        alpha_ctx,
        funded_sandbox,
        sandbox_venue,
        spot_leg,
        trading_stubs,
        short_btc=short_btc,
        mark_per_feed=mark_per_feed,
    )
    vault_ubtc = funded_sandbox.ubtc.balance_of(funded_sandbox.instance.plasma_vault)
    # Starts at zero, so the balance after the tick is what the swap bought.
    assert vault_ubtc.call(alpha_ctx) == 0

    report = bot.tick()

    assert isinstance(report, FullTick)
    # The stubbed spot balance, read through the real venue.
    assert report.reads.core_usdc == CoreSpotUsdc(
        total=CORE_SPOT_USDC_DECIMAL, hold=Decimal(0)
    )
    assert report.spot.direction == "increase"
    assert_sent_fits_small_block(report.spot.tx)
    held = Decimal(int(vault_ubtc.call(alpha_ctx))).scaleb(-hyperevm.UBTC_DECIMALS)
    assert held > 0
    # The setup's premise, checked apart from the bot's verdict on it.
    gap_btc = abs(held - short_btc)
    assert (gap_btc * mark_px > SANDBOX_MAX_STEP_USD) == (clamped_by is not None)
    expected_step = _floor_to_lot(
        gap_btc if clamped_by is None else SANDBOX_MAX_STEP_USD / mark_px
    )

    perp = report.perp
    assert (perp.error, perp.direction, perp.clamped_by) == (
        None,
        direction,
        clamped_by,
    )
    assert perp.step_btc == expected_step
    assert perp.step_btc * mark_px <= SANDBOX_MAX_STEP_USD
    assert perp.sent is not None and perp.limit_px is not None
    is_buy = direction == "decrease"
    assert (perp.limit_px > mark_px) if is_buy else (perp.limit_px < mark_px)
    assert_sent_fits_small_block(perp.sent.tx)
    # The order's `execute` refreshed market 55; the tick sent no refresh.
    assert report.refresh is None

    # What the operator reads is checked against the chain: the logged
    # hashes find the transactions, the logged cloid is in the order sent.
    fields = tick_fields(
        report,
        spot_decimals=hyperevm.UBTC_DECIMALS,
        usdc_decimals=hyperevm.USDC_DECIMALS,
    )
    spot_hash, perp_hash, cloid = (
        fields["spot_tx_hash"],
        fields["perp_tx_hash"],
        fields["perp_cloid"],
    )
    assert isinstance(spot_hash, str)
    assert isinstance(perp_hash, str)
    assert isinstance(cloid, str)
    order = _limit_order(
        0,
        is_buy,
        _order_int(perp.limit_px),
        _order_int(expected_step),
        is_buy,
        int(cloid, 16),
    )
    assert _raw_actions(alpha_ctx, perp_hash) == [
        (sandbox_venue.account_address, order)
    ]
    assert _raw_actions(alpha_ctx, spot_hash) == []
    for prefix, tx_hash in (("spot", spot_hash), ("perp", perp_hash)):
        receipt = alpha_ctx.web3.eth.get_transaction_receipt(tx_hash)  # pyright: ignore[reportArgumentType]
        assert fields[f"{prefix}_gas_used"] == receipt["gasUsed"]


def test_a_tick_with_no_perp_order_refreshes_market_55(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    sandbox_venue: CoreVenueVault,
    spot_leg: SpotLeg,
    trading_stubs: AnvilForkContainer,
):
    """The tick's last stage, the market-55 refresh, which a sent order makes
    unnecessary: here the short already matches what the spot step buys."""
    # One spot step's worth of BTC at the UBTC feed price, floored to the lot
    # (the mark is that price to Core's one decimal). The swap buys a little
    # less (its fees) or more (pool vs feed price); the gap stays far below
    # the perp leg's floor.
    feed_px = Decimal(funded_sandbox.ubtc_feed_answer).scaleb(-price_feed.FEED_DECIMALS)
    short_btc = _floor_to_lot(SANDBOX_MAX_STEP_USD / feed_px)
    bot, mark_px = _set_up_tick(
        alpha_ctx,
        funded_sandbox,
        sandbox_venue,
        spot_leg,
        trading_stubs,
        short_btc=short_btc,
    )
    vault_ubtc = funded_sandbox.ubtc.balance_of(funded_sandbox.instance.plasma_vault)
    assert vault_ubtc.call(alpha_ctx) == 0, "premise: the vault holds no UBTC"

    report = bot.tick()

    assert isinstance(report, FullTick)
    assert report.spot.direction == "increase", "premise: the spot leg buys"
    held = Decimal(int(vault_ubtc.call(alpha_ctx))).scaleb(-hyperevm.UBTC_DECIMALS)
    assert abs(held - short_btc) * mark_px < PERP_MIN_TRADE_USD, (
        "premise: the short matches the UBTC bought within the perp leg's floor"
    )
    assert_sent_fits_small_block(report.spot.tx)
    # Dust, not a refused order: either way nothing is sent and the tick
    # refreshes. A swap that buys exactly the short leaves no gap at all,
    # which the perp leg reports as unclamped.
    perp = report.perp
    assert (perp.error, perp.direction, perp.sent) == (None, "none", None)
    assert perp.clamped_by in ("dust", None)
    assert report.refresh is not None
    assert (report.refresh.error, report.refresh.uncertain) == (None, False)
    assert_sent_fits_small_block(report.refresh.tx)
    market_value = funded_sandbox.vault.total_assets_in_market(HYPERCORE_MARKET)
    assert market_value.call(alpha_ctx) == CORE_SPOT_USDC + TICK_PERP_ACCOUNT_VALUE_USDC


# the tick's margin stage


def _margin_shortfall(idle_usdc: int, perp_account_value_usdc: int) -> Fraction:
    """The margin target `M` (`D` / (MARGIN_LEVERAGE + 1)) minus the perp
    account value, in USD, for a vault holding no UBTC: the margin rule
    spelled out apart from `capital_targets` (all amounts in EVM USDC
    units)."""
    deployable = Fraction(idle_usdc + CORE_SPOT_USDC + perp_account_value_usdc, USD6)
    return deployable / (MARGIN_LEVERAGE + 1) - Fraction(perp_account_value_usdc, USD6)


def _assert_premises_of_a_margin_tick(alpha_ctx: Web3Context, sandbox: Sandbox) -> int:
    """The premises both margin-stage tests share; returns the vault's idle
    USDC."""
    stored = sandbox.vault.total_assets_in_market(HYPERCORE_MARKET)
    assert stored.call(alpha_ctx) == 0, (
        "premise: market 55 stores 0 (the deposit ran before Core knew the account)"
    )
    vault = sandbox.instance.plasma_vault
    assert sandbox.ubtc.balance_of(vault).call(alpha_ctx) == 0, (
        "premise: the vault holds no UBTC"
    )
    return int(sandbox.usdc.balance_of(vault).call(alpha_ctx))


def _assert_stubs_read(report: MarginMoveTick, perp_account_value_usdc: int) -> None:
    """The tick read the stubbed perp account value and Core spot USDC, from
    which the test computed the move."""
    assert report.reads.margin_usd == Decimal(perp_account_value_usdc) / USD6
    assert report.reads.core_usdc == CoreSpotUsdc(
        total=CORE_SPOT_USDC_DECIMAL, hold=Decimal(0)
    )


def _assert_move_logged(alpha_ctx: Web3Context, report: MarginMoveTick) -> SentTx:
    """The move's batch fits a small block, and the tick event's
    `margin_tx_hash` and `margin_gas_used` are its receipt's."""
    assert report.margin.sent is not None
    tx = assert_sent_fits_small_block(report.margin.sent.tx)
    fields = tick_fields(
        report,
        spot_decimals=hyperevm.UBTC_DECIMALS,
        usdc_decimals=hyperevm.USDC_DECIMALS,
    )
    tx_hash = fields["margin_tx_hash"]
    assert isinstance(tx_hash, str)
    receipt = alpha_ctx.web3.eth.get_transaction_receipt(tx_hash)  # pyright: ignore[reportArgumentType]
    assert receipt["transactionHash"].to_0x_hex() == tx.tx_hash
    assert fields["margin_gas_used"] == receipt["gasUsed"]
    return tx


def _assert_next_tick_skips(
    alpha_ctx: Web3Context, bot: AlphaBot, venue: CoreVenueVault, *, times_out: bool
) -> None:
    """The move is still pending, so the next tick stops at stage 1. A
    transfer settles only once the Core L1 block has moved past the one it
    was enqueued in, and the stubbed block has not. A move that waits for
    its effect (`times_out`: a move to Core, waiting for the Core credit)
    then also needs the credit or its `timeout_at`; the stub never shows
    the credit, and the timeout is not reached."""
    state = venue.pending_state()
    assert state.current_l1_block == TRADING_L1_BLOCK, (
        "premise: the Core L1 block is the one the move was enqueued in"
    )
    if times_out:
        assert state.timeout_at is not None, "premise: the move has a timeout"
        assert latest_timestamp(alpha_ctx) < state.timeout_at, (
            "premise: the transfer has not timed out"
        )
    else:
        assert state.timeout_at is None, "premise: the move waits for no effect"
    skipped = bot.tick()
    assert isinstance(skipped, SkippedTick)
    assert skipped.pending.action_class == HyperCoreActionClass.TRANSFER


def test_the_tick_moves_usdc_to_core_and_the_next_tick_skips(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    sandbox_venue: CoreVenueVault,
    spot_leg: SpotLeg,
    trading_stubs: AnvilForkContainer,
):
    """The default stubs: $50 on perp and $123.456789 on Core spot, far
    under `M` for the deposit. The refill comes first."""
    idle = _assert_premises_of_a_margin_tick(alpha_ctx, funded_sandbox)
    shortfall = _margin_shortfall(idle, CORE_PERP_ACCOUNT_VALUE_USDC)
    # Floored to 1e-6 USD, the resolution of both transfers; a move to Core
    # in USDC units, which USDC's 6 decimals make the same number.
    move_usd6 = math.floor((shortfall - Fraction(CORE_SPOT_USDC, USD6)) * USD6)
    assert PERP_MIN_TRADE_USD * USD6 <= move_usd6 < idle, (
        "premise: the refill is over the floor and idle USDC covers it"
    )
    move_usd = Decimal(move_usd6) / USD6
    bot = _tick_bot(funded_sandbox, sandbox_venue, spot_leg)
    vault = funded_sandbox.instance.plasma_vault

    report = bot.tick()

    assert isinstance(report, MarginMoveTick)
    _assert_stubs_read(report, CORE_PERP_ACCOUNT_VALUE_USDC)
    assert report.margin.step == MarginStep("to_core", move_usd)
    assert report.margin.sent is not None
    assert report.margin.sent.usd == move_usd
    tx = _assert_move_logged(alpha_ctx, report)
    assert _usdc_transfers(alpha_ctx, tx.tx_hash) == [
        (vault, USDC_CORE_DEPOSIT_WALLET, move_usd6)
    ]
    assert _raw_actions(alpha_ctx, tx.tx_hash) == []
    assert funded_sandbox.usdc.balance_of(vault).call(alpha_ctx) == idle - move_usd6
    # The tick ended at the move: no swap.
    assert funded_sandbox.ubtc.balance_of(vault).call(alpha_ctx) == 0
    _assert_next_tick_skips(alpha_ctx, bot, sandbox_venue, times_out=True)


# The shortfall the next test sets up: between PERP_MIN_TRADE_USD ($10, the
# margin stage's floor) and the Core spot USDC, so Core spot covers it and the
# stage moves it to perp.
PERP_MOVE_SHORTFALL_USD = 60


def test_the_tick_moves_core_spot_usdc_to_perp(
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    sandbox_venue: CoreVenueVault,
    spot_leg: SpotLeg,
    trading_stubs: AnvilForkContainer,
):
    """Core spot USDC covers the shortfall, so the margin stage moves it to
    perp."""
    idle = _assert_premises_of_a_margin_tick(alpha_ctx, funded_sandbox)
    # The perp account value that leaves the shortfall s: with L =
    # MARGIN_LEVERAGE, M - value = s and M = (idle + Core spot + value) /
    # (L + 1) give value = (idle + Core spot - (L + 1) s) / L. Floored to what
    # the stub takes; the move is then computed from the stubbed value.
    account_value = (
        idle + CORE_SPOT_USDC - (MARGIN_LEVERAGE + 1) * PERP_MOVE_SHORTFALL_USD * USD6
    ) // MARGIN_LEVERAGE
    install_core_account(trading_stubs, perp_account_value_usdc=account_value)
    move_usd6 = math.floor(_margin_shortfall(idle, account_value) * USD6)
    assert PERP_MIN_TRADE_USD * USD6 <= move_usd6 <= CORE_SPOT_USDC, (
        "premise: the shortfall is over the floor and Core spot covers it"
    )
    move_usd = Decimal(move_usd6) / USD6
    bot = _tick_bot(funded_sandbox, sandbox_venue, spot_leg)
    vault = funded_sandbox.instance.plasma_vault

    report = bot.tick()

    assert isinstance(report, MarginMoveTick)
    _assert_stubs_read(report, account_value)
    assert report.margin.step == MarginStep("to_perp", move_usd)
    assert report.margin.sent is not None
    assert report.margin.sent.usd == move_usd
    tx = _assert_move_logged(alpha_ctx, report)
    assert _raw_actions(alpha_ctx, tx.tx_hash) == [
        (sandbox_venue.account_address, _usd_class_transfer_to_perp(move_usd6))
    ]
    assert _usdc_transfers(alpha_ctx, tx.tx_hash) == []
    # A move inside Core: the vault's EVM balances stay.
    assert funded_sandbox.usdc.balance_of(vault).call(alpha_ctx) == idle
    assert funded_sandbox.ubtc.balance_of(vault).call(alpha_ctx) == 0
    _assert_next_tick_skips(alpha_ctx, bot, sandbox_venue, times_out=False)
