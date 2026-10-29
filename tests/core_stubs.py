"""Reusable `CoreVenue` stubs for offline branch tests.

Canned reads and recorded writes -- no book, no state that moves between calls.
Anything that needs the venue to *react* belongs in `test_core_venue_mainnet.py`
against the real exchange: a stateful Core fake is a plausible-but-wrong venue,
which is the failure mode the test conventions exist to avoid.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from delta_neutral_alpha.core_venue import (
    FundingEntry,
    SentOrder,
    VenuePerpPosition,
    require_positive,
)
from delta_neutral_alpha.hl_precision import normalize_px, normalize_sz

BTC_SZ_DECIMALS = 5
# The mark price the stub venue quotes unless a test passes its own.
MARK_PX = Decimal("100000")

# A cloid for tests that build an order by hand; and the transaction and gas
# every StubVenue order reports.
STUB_CLOID = 0x1234
STUB_TX_HASH = "0x" + "cd" * 32
STUB_GAS_USED = 400_000

# The account a StubVenue writes on, and so the address a PerpLeg config must
# carry to construct against it.
MASTER_ADDRESS = "0x" + "ab" * 20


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

    `order` returns a `SentOrder` with `STUB_TX_HASH` and `STUB_GAS_USED`.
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
        account_address: str = MASTER_ADDRESS,
        funding: list[FundingEntry] | None = None,
    ) -> None:
        self._mark_px = mark_px
        self._position = position
        self._account_value = account_value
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
    def position_reads(self) -> int:
        """How many times `venue_position` was called -- the convergent design
        promises exactly one per `step_towards`."""
        return sum(1 for read in self.reads if read.method == "venue_position")

    def account_value(self, address: str) -> Decimal:
        self.reads.append(ReadCall("account_value", address, None))
        return self._account_value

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
        if normalize_sz(size, self._sz_decimals) != size:
            raise ValueError(
                f"order size {size} is off the lot grid "
                f"(szDecimals={self._sz_decimals})"
            )
        if normalize_px(limit_px, self._sz_decimals) != limit_px:
            raise ValueError(
                f"limit price {limit_px} is off the price grid "
                f"(szDecimals={self._sz_decimals})"
            )
        sent = SentOrder(cloid=cloid, tx_hash=STUB_TX_HASH, gas_used=STUB_GAS_USED)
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
