"""`CoreVenueVault`'s reads against the Hyper Core precompile stubs.

The fork has no Core: every precompile is an empty account there, and a read of
one returns no data. Each test installs the stubs it reads, and asserts the
decoded value equals what the stub returned, so the fork's empty answer can
never pass for a value. A stub answers every input alike (`core_precompiles`),
so which market and account are read is checked on the calldata instead.
"""

from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from typing import Any

import pytest
from ipor_fusion import Call, Decimals, Multicall3, Web3Context
from ipor_fusion.hypercore import (
    HyperCoreAccountMarginSummary,
    HyperCorePerpAssetInfo,
    HyperCorePosition,
    HyperCoreReader,
    MarginTableId,
)
from web3 import Web3

from delta_neutral_alpha import core_venue_vault, hl_info, hyperevm
from delta_neutral_alpha.core_venue import (
    MAINNET_API_URL,
    CoreVenueError,
    VenuePerpPosition,
)
from delta_neutral_alpha.core_venue_vault import CoreVenueVault
from tests import core_precompiles
from tests.anvil import AnvilForkContainer
from tests.core_stubs import (
    BTC_SZ_DECIMALS,
    FakeFundingInfo,
    funding_entry,
    funding_record,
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
    ctx: Web3Context, info: FakeInfo | None = None, coins: tuple[str, ...] = ("BTC",)
) -> CoreVenueVault:
    # The fake stands in for `Info` structurally.
    return CoreVenueVault(ctx, VAULT, info or FakeInfo(), coins)  # pyright: ignore[reportArgumentType]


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
