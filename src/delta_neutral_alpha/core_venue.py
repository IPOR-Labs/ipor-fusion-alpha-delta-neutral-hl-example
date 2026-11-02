"""The Hyper Core venue protocol.

The perp leg talks to Hyper Core only through the `CoreVenue` protocol, never
importing the Hyperliquid SDK directly. This is what keeps the leg testable:
stub the protocol in a unit test.

Money is `Decimal` at this boundary -- Core sizes are BTC quantities on a lot
grid and account values are dollars; never float (`Decimal("0.1") + ...` stays
exact where a float would drift).

Nothing here imports the Hyperliquid SDK. The implementation,
`CoreVenueVault` in `core_venue_vault.py`, carries it and the Fusion SDK's
HyperCore support with it.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol, runtime_checkable

from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.validation import require_plain_int


def require_nonneg(name: str, value: Decimal) -> None:
    if value < 0:
        raise ValueError(f"{name} must be >= 0; got {value}")


def require_positive(name: str, value: Decimal) -> None:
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


# `HyperCoreOrderFuse` takes the cloid as a uint128 and refuses 0, which it
# reads as "no cloid".
_UINT128_END = 2**128


def cloid_hex(cloid: int) -> str:
    """A cloid as Hyper Core shows it: `0x` and 32 hex digits."""
    return f"{cloid:#034x}"


@dataclass(frozen=True)
class SentOrder:
    """An order the venue accepted for sending. Says nothing about the fill:
    the order executes after the send returns, so only the next read of the
    venue position shows what it did -- possibly nothing, when the IOC crossed
    nothing."""

    cloid: int  # the client order id the order carries
    tx: SentTx | None  # the EVM transaction that sent it; None off-chain

    def __post_init__(self) -> None:
        require_plain_int("SentOrder.cloid", self.cloid)
        if not 0 < self.cloid < _UINT128_END:
            raise ValueError(
                f"SentOrder.cloid must be in 1..2**128-1; got {self.cloid}"
            )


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
        *,
        cloid: int,
    ) -> SentOrder:
        """Send one IOC order carrying `cloid` and return once it is sent. The
        fill is unknown here: the next read of the venue position is the only
        outcome check.

        `size` and `limit_px` must already be on the venue grid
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

    Both are bugs or outages, never routine. An IOC that crossed nothing is not
    this: it shows only as a venue position the next read finds unchanged.

    Raising this for a write asserts the write did **not** apply: the venue
    answered, and its answer was no. When that cannot be asserted, the write
    path raises `CoreVenueUncertainError` instead.

    A *read* raises only this type -- it changes nothing at the venue, so there
    is no uncertain outcome to distinguish."""


class CoreVenueUncertainError(CoreVenueError):
    """A write whose outcome the venue never reported: no receipt, or a
    transport failure after the transaction left.

    The distinction from a plain `CoreVenueError` is the whole point: a refusal
    is a certainty (nothing happened, step again from the same state), while
    this may or may not have applied. Re-read the venue before sending anything
    that assumes either."""


def require_funded(value: Decimal, address: str) -> Decimal:
    """Assert `value`, the account value of `address`, is funded, returning it.

    Call this at startup, before anything is signed, and every tick. An
    address with no Core account (never funded, or not the account that
    holds the margin) reads as a zero rather than an error, and an order
    for it is queued on HyperEVM but fails on Core a block later, where
    nothing on HyperEVM reports it. This turns it into one clear failure at
    the point where the address is still in view."""
    if not is_funded(value):
        raise CoreVenueError(
            f"{address} has no funded Core account (account_value {value}); "
            f"deposit margin to its Perps balance first, and check this is the "
            f"account that holds it"
        )
    return value


def is_funded(account_value: Decimal) -> bool:
    """Whether a Core account value counts as funded; signed, so an account in
    negative equity is not."""
    return account_value > 0
