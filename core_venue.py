"""Hyper Core venue protocol.

The perp leg talks to Hyper Core only through the `CoreVenue` protocol, never
importing the Hyperliquid SDK directly. This is what keeps the leg testable
(stub the protocol in a unit test) and lets mainnet/testnet be a swap-in
(`CoreVenueHL(NetworkConfig.testnet(), key)` vs `.mainnet()`).

Money is `Decimal` at this boundary -- Core sizes are BTC quantities on a lot
grid and account values are dollars; never float (`Decimal("0.1") + ...` stays
exact where a float would drift). The real implementation (`CoreVenueHL`) wraps
the official SDK's `Exchange`/`Info`; it lands with the wrapper, not here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

# Mirrors hyperliquid.utils.constants; inlined so this module carries no SDK
# dependency (the wrapper imports the SDK, the protocol does not).
MAINNET_API_URL = "https://api.hyperliquid.xyz"
TESTNET_API_URL = "https://api.hyperliquid-testnet.xyz"


@dataclass(frozen=True)
class NetworkConfig:
    """Which Hyper Core to talk to. `is_mainnet` is the phantom-agent `source`
    flag the SDK stamps into every signed action -- getting it out of step with
    `api_url` yields a signature that recovers to the wrong address, which the
    exchange reports as "account does not exist", never "wrong network". Use the
    `mainnet()` / `testnet()` constructors rather than pairing the two by hand.
    """

    api_url: str
    is_mainnet: bool

    def __post_init__(self) -> None:
        # Enforce the pairing the docstring warns about: a mismatched
        # is_mainnet/api_url signs to the wrong address. A raw two-field
        # construction must match one of the known endpoints; the
        # mainnet()/testnet() constructors are the intended path.
        expected = MAINNET_API_URL if self.is_mainnet else TESTNET_API_URL
        if self.api_url != expected:
            raise ValueError(
                f"api_url {self.api_url!r} does not match is_mainnet="
                f"{self.is_mainnet}; expected {expected!r} (use "
                f"NetworkConfig.mainnet()/testnet())"
            )

    @classmethod
    def mainnet(cls) -> NetworkConfig:
        return cls(api_url=MAINNET_API_URL, is_mainnet=True)

    @classmethod
    def testnet(cls) -> NetworkConfig:
        return cls(api_url=TESTNET_API_URL, is_mainnet=False)


def _require_nonneg(name: str, value: Decimal) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0; got {value}")


def _require_positive(name: str, value: Decimal) -> None:
    if value <= 0:
        raise ValueError(f"{name} must be > 0; got {value}")


@dataclass(frozen=True)
class VenuePerpPosition:
    """The venue-merged perp position (one per account+coin, owns the liquidation
    price) -- distinct from a *slice* of our own bookkeeping, which represents
    part of it and has no liquidation price of its own. A flat position is
    `None`, not a zero here, so `szi` is always non-zero (asserted). `szi` is
    signed: negative is short, the side the hedge holds."""

    coin: str
    szi: Decimal  # signed size; < 0 short, > 0 long
    entry_px: Decimal
    margin_used: Decimal
    position_value: Decimal  # absolute notional, always >= 0 (unlike signed szi)
    # None when the venue reports no liquidation price (a legitimate state, e.g.
    # excess cross-margin equity -- not an error)
    liquidation_px: Decimal | None

    def __post_init__(self) -> None:
        if self.szi == 0:
            raise ValueError(
                "VenuePerpPosition.szi is 0; a flat position is None, not a zero"
            )
        # Non-negative magnitudes, strictly-positive prices: a bad value here is
        # a wrapper parse bug, so fail loud.
        _require_nonneg("position_value", self.position_value)
        _require_nonneg("margin_used", self.margin_used)
        _require_positive("entry_px", self.entry_px)
        if self.liquidation_px is not None:
            _require_positive("liquidation_px", self.liquidation_px)

    @property
    def is_short(self) -> bool:
        return self.szi < 0

    @property
    def size_abs(self) -> Decimal:
        return abs(self.szi)


@dataclass(frozen=True)
class Fill:
    """The outcome of an order. `size == 0` means the IOC crossed nothing (the
    market moved away) -- a benign, expected outcome the convergent leg re-reads
    and steps past next tick. A venue *rejection* is a different thing and the
    wrapper raises on it (a rejection usually means a bug, e.g. an off-grid
    price), so it is never silently returned as an empty Fill."""

    avg_px: Decimal
    size: Decimal
    ref_id: int | None  # the venue order id (oid, an int), when one came back

    def __post_init__(self) -> None:
        # Non-negative magnitudes; a negative is a wrapper parse bug -- fail loud,
        # consistent with VenuePerpPosition.
        _require_nonneg("Fill.size", self.size)
        _require_nonneg("Fill.avg_px", self.avg_px)
        # A real fill (size > 0) has a real price; size 0 (no cross) carries 0.
        if self.size > 0 and self.avg_px == 0:
            raise ValueError("Fill.avg_px must be > 0 when size > 0")


@runtime_checkable
class CoreVenue(Protocol):
    """What the perp leg needs from Hyper Core. Reads return typed value objects;
    writes are IOC and may partial-fill. Deferred methods (transfers, isolated
    margin, funding) are declared as comments so the protocol's eventual shape
    is known without building them now.

    `runtime_checkable` so a test stub can be checked with `isinstance` in the
    offline suite. That check is names-only -- it passes an object whose methods
    take the wrong arguments -- so pyright remains the real conformance check;
    the runtime one exists because it runs under `pytest`, which gates a release,
    while the type check runs when someone remembers."""

    # reads. `address` may be any Core account -- reads are public; the leg
    # passes the holder EOA. The writes below act on the venue's own signing
    # account and take no address.
    def account_value(self, address: str) -> Decimal:
        """USD account value: collateral plus unrealized PnL (equity), from the
        venue's clearinghouse state."""
        ...

    def venue_position(self, address: str, coin: str) -> VenuePerpPosition | None:
        """The venue-merged `coin` position, or None when the account is flat in
        it. Named `venue_position` (not `position`) because it feeds
        `reconcile(slices, venue_position)` -- the exchange's merged position,
        never one of our slices."""
        ...

    def mid(self, coin: str) -> Decimal:
        """Order-book mid price (best-bid/best-ask midpoint) for `coin`."""
        ...

    def sz_decimals(self, coin: str) -> int:
        """The asset's size-decimals from venue metadata -- feeds
        `hl_precision.normalize_sz` / `normalize_px` (never hardcode)."""
        ...

    # writes act on the venue's own signing account.
    def set_leverage(self, coin: str, leverage: int, is_cross: bool = True) -> None:
        """Set `coin`'s leverage and margin mode on the venue's own account.
        Defaults to cross: with a single position the whole account balance
        cushions it against liquidation, and isolated-margin top-up
        (`adjust_isolated_margin`) is not implemented yet."""
        ...

    def order(
        self,
        coin: str,
        is_buy: bool,
        size: Decimal,
        limit_px: Decimal,
        reduce_only: bool = False,
    ) -> Fill:
        """`size` and `limit_px` must already be on the venue grid
        (`hl_precision.normalize_sz` / `normalize_px`): the SDK does not
        pre-validate the grid, so an off-grid value reaches the venue and is
        rejected -- which the wrapper surfaces as a raise (see `Fill`), never a
        silent empty result. Pre-round to avoid it."""
        ...

    # deferred -- declared, not implemented yet:
    # def adjust_isolated_margin(self, coin: str, usd_delta: Decimal) -> None: ...
    # def transfer_out(self, amount: Decimal) -> TransferReceipt: ...
    # def funding_since(self, address: str, since_ms: int) -> list[FundingEntry]: ...
