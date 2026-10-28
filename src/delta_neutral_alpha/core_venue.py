"""The Hyper Core venue protocol.

The perp leg talks to Hyper Core only through the `CoreVenue` protocol, never
importing the Hyperliquid SDK directly. This is what keeps the leg testable
(stub the protocol in a unit test) and lets mainnet/testnet be a swap-in
(`CoreVenueHL.from_account(NetworkConfig.testnet(), wallet)` vs `.mainnet()`).

Money is `Decimal` at this boundary -- Core sizes are BTC quantities on a lot
grid and account values are dollars; never float (`Decimal("0.1") + ...` stays
exact where a float would drift).

Nothing here imports the Hyperliquid SDK's clients: the only thing taken from
it is the endpoint URL pair, string constants with no transitive weight. The
one implementation, `CoreVenueHL`, lives in `core_venue_hl.py` and carries
`Exchange`, `Info`, `eth_account` and their stack with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from hyperliquid.utils import constants as hl_constants

# Taken from the SDK rather than retyped: the URL is half of the signing
# identity (the SDK derives its `source` flag from `base_url == MAINNET_API_URL`),
# so a copy that drifts by one character signs to the wrong address.
MAINNET_API_URL = hl_constants.MAINNET_API_URL
TESTNET_API_URL = hl_constants.TESTNET_API_URL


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


def require_nonneg(name: str, value: Decimal) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0; got {value}")


def require_positive(name: str, value: Decimal) -> None:
    if value <= 0:
        raise ValueError(f"{name} must be > 0; got {value}")


def require_plain_int(name: str, value: object) -> None:
    """Reject a float (or a bool) where an integer is meant.

    Neither fails on its own: a float `3.0` passes every range check, and a
    bool is an `int` to `isinstance`, so either would travel on as a
    plausible integer."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise ValueError(f"{name} must be a plain int; got {value!r}")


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
    # The leverage the venue holds the position at; Core's default unless set
    # on the account. The bot never sets it, so it behaves the same on a
    # vault's Core account, where CoreWriter has no action for it.
    leverage: int
    # Cross margin: the whole account backs the position. False is isolated,
    # where only the margin assigned to it does.
    is_cross: bool

    def __post_init__(self) -> None:
        if self.szi == 0:
            raise ValueError(
                "VenuePerpPosition.szi is 0; a flat position is None, not a zero"
            )
        # Non-negative magnitudes, strictly-positive prices: a bad value here is
        # a wrapper parse bug, so fail loud.
        require_nonneg("position_value", self.position_value)
        require_nonneg("margin_used", self.margin_used)
        require_positive("entry_px", self.entry_px)
        if self.liquidation_px is not None:
            require_positive("liquidation_px", self.liquidation_px)
        require_plain_int("leverage", self.leverage)
        if self.leverage < 1:
            raise ValueError(f"leverage must be >= 1; got {self.leverage}")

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
    wrapper raises on it (a rejection usually means a bug), so it is never
    silently returned as an empty Fill."""

    avg_px: Decimal
    size: Decimal
    ref_id: int | None  # the venue order id (oid, an int), when one came back

    def __post_init__(self) -> None:
        # Non-negative magnitudes; a negative is a wrapper parse bug -- fail loud,
        # consistent with VenuePerpPosition.
        require_nonneg("Fill.size", self.size)
        require_nonneg("Fill.avg_px", self.avg_px)
        # A real fill (size > 0) has a real price; size 0 (no cross) carries 0.
        if self.size > 0 and self.avg_px == 0:
            raise ValueError("Fill.avg_px must be > 0 when size > 0")


@dataclass(frozen=True)
class FundingEntry:
    """One hourly funding payment on one coin, from the account's point of
    view: `usdc` is signed, positive when received. A short receives funding
    while the rate is positive, and the hedge is a short."""

    time_ms: int
    coin: str
    usdc: Decimal  # signed; > 0 received, < 0 paid
    szi: Decimal  # the signed venue position the payment was computed on
    funding_rate: Decimal  # the hourly rate applied


@runtime_checkable
class CoreVenue(Protocol):
    """What the perp leg needs from Hyper Core. Reads return typed value objects;
    writes are IOC and may partial-fill. Deferred methods (transfers, isolated
    margin) are declared as comments so the protocol's eventual shape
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

    def mark_px(self, coin: str) -> Decimal:
        """The venue's mark price for `coin`: what it values the position, its
        margin and its liquidation at -- not the order-book mid."""
        ...

    def sz_decimals(self, coin: str) -> int:
        """The asset's size-decimals from venue metadata -- feeds
        `hl_precision.normalize_sz` / `normalize_px` (never hardcode)."""
        ...

    def funding_since(self, address: str, since_ms: int) -> list[FundingEntry]:
        """Every funding payment to `address` from `since_ms` (inclusive, epoch
        milliseconds) on, all coins, in time order. The venue's ledger is the
        record: nothing here is cached, so a repeated call re-reads it whole."""
        ...

    # writes act on the venue's own signing account.
    @property
    def account_address(self) -> str:
        """The account the writes below act on.

        Exposed so a caller can check it against the address it *reads*: the
        two being different accounts is silent -- reads come back as a flat
        position rather than an error -- and a leg that reads one account while
        trading another never converges, it just keeps stepping."""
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
        (`hl_precision.normalize_sz` / `normalize_px`). An implementation
        raises `ValueError` on an off-grid value before sending anything, so
        it never reaches the venue: rounding there would send an order the
        caller did not ask for, and where orders are asynchronous the venue's
        rejection arrives after the send succeeded, seen by nobody."""
        ...

    # deferred -- declared, not implemented yet:
    # def adjust_isolated_margin(self, coin: str, usd_delta: Decimal) -> None: ...
    # def transfer_out(self, amount: Decimal) -> TransferReceipt: ...


class CoreVenueError(RuntimeError):
    """A Hyper Core call the venue refused, or a response we cannot parse.

    Both are bugs or outages, never routine. The one routine "nothing happened"
    outcome -- an IOC that crossed nothing -- is a `Fill` of size 0, not this.

    Raising this for a write asserts the write did **not** apply: the venue
    answered, and its answer was no. When that cannot be asserted, the write
    path raises `CoreVenueUncertainError` instead.

    A *read* raises only this type -- it changes nothing at the venue, so there
    is no uncertain outcome to distinguish."""


class CoreVenueUncertainError(CoreVenueError):
    """A write whose outcome the venue never reported: a 5xx, or a transport
    failure after the request left.

    The distinction from a plain `CoreVenueError` is the whole point: a refusal
    is a certainty (nothing happened, step again from the same state), while
    this may or may not have applied. Re-read the venue before sending anything
    that assumes either."""


def require_funded(venue: CoreVenue, address: str) -> Decimal:
    """Assert `address` has a funded Core account, returning its value.

    Call this at startup, before anything is signed. Two distinct mistakes read
    as a zero rather than an error -- an address with no Core account (never
    funded) and an agent address passed where the master belongs -- and both
    then surface at the first order as "does not exist", which looks like a
    signing bug and is debugged as one. This turns them into one clear failure
    at the point where the address is still in view.

    Takes the Protocol, not the wrapper, so a stubbed venue can exercise the
    startup path too."""
    value = venue.account_value(address)
    if value <= 0:
        raise CoreVenueError(
            f"{address} has no funded Core account (account_value {value}); "
            f"deposit first, and check this is the master account, not the agent"
        )
    return value
