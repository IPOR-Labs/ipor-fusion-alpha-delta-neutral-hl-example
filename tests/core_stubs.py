"""Reusable `CoreVenue` stubs for offline branch tests.

Canned reads and recorded writes -- no book, no state that moves between calls.
Anything that needs the venue to *react* belongs in a fork test against
`CoreVenueVault` (`test_core_venue_vault.py`), not in a stateful Core fake: that
would be a plausible-but-wrong venue, the failure mode the test conventions
exist to avoid.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from decimal import Decimal
from typing import Any

from ipor_fusion import Amount
from ipor_fusion.hypercore import HyperCoreActionClass
from web3.types import Timestamp

from delta_neutral_alpha.alpha_bot import MarginDirection
from delta_neutral_alpha.core_venue import (
    FundingEntry,
    SentOrder,
    VenuePerpPosition,
    require_positive,
)
from delta_neutral_alpha.core_venue_vault import (
    CorePendingState,
    CoreSpotUsdc,
    SentTransfer,
)
from delta_neutral_alpha.hl_precision import require_on_grid
from delta_neutral_alpha.hyperevm import USDC_DECIMALS
from delta_neutral_alpha.sent_tx import SentTx

BTC_SZ_DECIMALS = 5
# The mark price the stub venue quotes unless a test passes its own.
MARK_PX = Decimal("100000")

# A cloid for tests that build an order by hand; and the transaction every
# StubVenue order reports.
STUB_CLOID = 0x1234
STUB_TX = SentTx(tx_hash="0x" + "cd" * 32, gas_used=400_000)
# The transaction every StubCoreAccount refresh reports, distinct from STUB_TX.
REFRESH_TX = SentTx(tx_hash="0x" + "ef" * 32, gas_used=300_000)
# The transaction every StubCoreAccount transfer reports, distinct from both.
TRANSFER_TX = SentTx(tx_hash="0x" + "7e" * 32, gas_used=250_000)

# The account a StubVenue writes on, and so the address a PerpLeg config must
# carry to construct against it.
ACCOUNT_ADDRESS = "0x" + "ab" * 20


def short_position(
    size: str,
    coin: str = "BTC",
    entry_px: Decimal = Decimal("97000"),
    margin_used: Decimal = Decimal("100"),
    position_value: Decimal = Decimal("970"),
    liquidation_px: Decimal | None = Decimal("120000"),
    leverage: int = 20,
    is_cross: bool = True,
) -> VenuePerpPosition:
    """A short of `size` (a positive magnitude; the sign is applied here)."""
    return VenuePerpPosition(
        coin=coin,
        szi=-Decimal(size),
        entry_px=entry_px,
        margin_used=margin_used,
        position_value=position_value,
        liquidation_px=liquidation_px,
        leverage=leverage,
        is_cross=is_cross,
    )


@dataclass(frozen=True)
class OrderCall:
    """What `StubVenue.order` was asked to send."""

    coin: str
    is_buy: bool
    size: Decimal
    limit_px: Decimal
    reduce_only: bool
    cloid: int


@dataclass(frozen=True)
class ReadCall:
    """Which account and coin a read was issued for.

    Recorded because the stub answers every read the same way: without this,
    a leg that read the wrong account -- or hardcoded a coin -- would satisfy
    every assertion about the order it then sent."""

    method: str
    address: str | None  # None for reads that take no account
    coin: str | None  # None for reads that take no coin


class StubVenue:
    """A `CoreVenue` answering with fixed values and recording every write.

    `order` returns a `SentOrder` with `STUB_TX`.
    `order_raises`, when set, is raised instead -- the refused and the
    uncertain-send branches.

    `order` enforces the size and price grids before recording, as the venue
    and the real wrapper do: a stub that accepted an off-grid order would let
    every rounding regression through as a plausible-looking order, which is
    the one thing a test against a fake cannot afford to miss."""

    def __init__(
        self,
        mark_px: Decimal = MARK_PX,
        position: VenuePerpPosition | None = None,
        account_value: Decimal = Decimal("1000"),
        sz_decimals: int = BTC_SZ_DECIMALS,
        order_raises: Exception | None = None,
        account_address: str = ACCOUNT_ADDRESS,
        funding: list[FundingEntry] | None = None,
    ) -> None:
        self._mark_px = mark_px
        self._position = position
        # Public: a test drains or funds the account between ticks.
        self.account_value_usd = account_value
        self._sz_decimals = sz_decimals
        self._order_raises = order_raises
        self._account_address = account_address
        self._funding = funding or []
        self.orders: list[OrderCall] = []
        self.reads: list[ReadCall] = []

    @property
    def account_address(self) -> str:
        return self._account_address

    @property
    def read_methods(self) -> list[str]:
        """The methods of `reads`, in order."""
        return [read.method for read in self.reads]

    @property
    def position_reads(self) -> int:
        """How many times `venue_position` was called -- the convergent design
        promises exactly one per `step_towards`."""
        return sum(1 for read in self.reads if read.method == "venue_position")

    def account_value(self, address: str) -> Decimal:
        self.reads.append(ReadCall("account_value", address, None))
        return self.account_value_usd

    def venue_position(self, address: str, coin: str) -> VenuePerpPosition | None:
        self.reads.append(ReadCall("venue_position", address, coin))
        return self._position

    def mark_px(self, coin: str) -> Decimal:
        self.reads.append(ReadCall("mark_px", None, coin))
        return self._mark_px

    def sz_decimals(self, coin: str) -> int:
        self.reads.append(ReadCall("sz_decimals", None, coin))
        return self._sz_decimals

    def funding_since(self, address: str, since_ms: int) -> list[FundingEntry]:
        self.reads.append(ReadCall("funding_since", address, None))
        return [entry for entry in self._funding if entry.time_ms >= since_ms]

    def order(
        self,
        coin: str,
        is_buy: bool,
        size: Decimal,
        limit_px: Decimal,
        reduce_only: bool = False,
        *,
        cloid: int,
    ) -> SentOrder:
        require_positive("order size", size)
        require_on_grid(coin, size, limit_px, self._sz_decimals)
        sent = SentOrder(cloid=cloid, tx=STUB_TX)
        self.orders.append(
            OrderCall(
                coin=coin,
                is_buy=is_buy,
                size=size,
                limit_px=limit_px,
                reduce_only=reduce_only,
                cloid=cloid,
            )
        )
        if self._order_raises is not None:
            raise self._order_raises
        return sent


# A vault whose last Core action, a transfer, has settled.
NOT_PENDING = CorePendingState(
    is_action_pending=False,
    action_class=HyperCoreActionClass.TRANSFER,
    action_nonce=2,
    pending_until=Timestamp(1_793_000_000),
    timeout_at=Timestamp(1_793_000_600),
    current_l1_block=900_000_123,
)
PENDING_TRANSFER = replace(NOT_PENDING, is_action_pending=True, action_nonce=3)
# A vault with no USDC on Core spot.
NO_CORE_USDC = CoreSpotUsdc(total=Decimal(0), hold=Decimal(0))


class StubCoreAccount:
    """A `CoreAccountProtocol` answering `pending_state` and `core_usdc`,
    recording its reads like `StubVenue`; `read_raises`, when set, is raised
    by every read instead, `core_usdc_raises` by `core_usdc` alone. A refresh
    is counted in `refreshes` and returns `REFRESH_TX`, or raises
    `refresh_raises` when set. Each transfer is recorded in `transfers` as
    `(direction, usd)`, then raises `transfer_raises` when set;
    `transfer_to_core(usdc)` returns `SentTransfer(usdc, TRANSFER_TX)`, or
    `to_core_sends` in place of `usdc` when set, and `transfer_to_perp`
    returns `TRANSFER_TX`."""

    def __init__(
        self,
        pending: CorePendingState = NOT_PENDING,
        read_raises: Exception | None = None,
        refresh_raises: Exception | None = None,
        core_usdc: CoreSpotUsdc = NO_CORE_USDC,
        core_usdc_raises: Exception | None = None,
        transfer_raises: Exception | None = None,
        to_core_sends: Amount | None = None,
    ) -> None:
        self.pending = pending
        self._core_usdc = core_usdc
        self._read_raises = read_raises
        self._core_usdc_raises = core_usdc_raises
        self._refresh_raises = refresh_raises
        self._transfer_raises = transfer_raises
        self._to_core_sends = to_core_sends
        self.reads: list[ReadCall] = []
        self.refreshes = 0
        self.transfers: list[tuple[MarginDirection, Decimal]] = []

    @property
    def read_methods(self) -> list[str]:
        """The methods of `reads`, in order."""
        return [read.method for read in self.reads]

    def _record(self, method: str, raises: Exception | None = None) -> None:
        self.reads.append(ReadCall(method, None, None))
        raises = self._read_raises or raises
        if raises is not None:
            raise raises

    def pending_state(self) -> CorePendingState:
        self._record("pending_state")
        return self.pending

    def core_usdc(self) -> CoreSpotUsdc:
        self._record("core_usdc", self._core_usdc_raises)
        return self._core_usdc

    def refresh_core_market(self) -> SentTx:
        self.refreshes += 1
        if self._refresh_raises is not None:
            raise self._refresh_raises
        return REFRESH_TX

    def _transfer(self, direction: MarginDirection, usd: Decimal) -> None:
        self.transfers.append((direction, usd))
        if self._transfer_raises is not None:
            raise self._transfer_raises

    def transfer_to_core(self, usdc: Amount) -> SentTransfer:
        self._transfer("to_core", Decimal(int(usdc)).scaleb(-USDC_DECIMALS))
        sent = usdc if self._to_core_sends is None else self._to_core_sends
        return SentTransfer(usdc=sent, tx=TRANSFER_TX)

    def transfer_to_perp(self, usd: Decimal) -> SentTx:
        self._transfer("to_perp", usd)
        return TRANSFER_TX


def funding_entry(
    time_ms: int,
    usdc: str,
    coin: str = "BTC",
    szi: str = "-0.00051",
    funding_rate: str = "0.00001",
) -> FundingEntry:
    """A payment of `usdc` (signed, + received) at `time_ms`."""
    return FundingEntry(
        time_ms=time_ms,
        coin=coin,
        usdc=Decimal(usdc),
        szi=Decimal(szi),
        funding_rate=Decimal(funding_rate),
    )


def funding_record(time_ms: int, usdc: str = "0.000445", coin: str = "BTC") -> Any:
    """One `userFunding` record, shaped as mainnet returns it."""
    return {
        "time": time_ms,
        "hash": "0x" + "00" * 32,
        "delta": {
            "type": "funding",
            "coin": coin,
            "usdc": usdc,
            "szi": "-0.00051",
            "fundingRate": "0.0000103496",
            "nSamples": None,
        },
    }


class FakeFundingInfo:
    """The `Info` read the funding pager makes: one canned `userFunding`
    response per call, in order; an exception is raised instead of returned."""

    def __init__(self, pages: list[Any] | None = None) -> None:
        self._pages = list(pages or [])
        self.calls: list[tuple[str, int]] = []

    def user_funding_history(
        self, user: str, startTime: int, endTime: int | None = None
    ) -> Any:
        self.calls.append((user, startTime))
        if not self._pages:
            raise AssertionError("more funding reads than canned pages")
        page = self._pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page
