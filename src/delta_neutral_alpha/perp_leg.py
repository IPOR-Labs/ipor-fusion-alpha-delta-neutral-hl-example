"""Convergent perp-leg module.

`PerpLeg.step_towards(target_btc)` reads the venue-merged perp position
from Hyper Core and sends **at most one bounded order** toward holding that
short, returning a report. Like `SpotLeg.step_towards`, it is not one-shot
entry/reduce: the strategy tick loop calls it repeatedly until converged, and
every call re-reads the venue, so a missed, stale or duplicated call is
corrected on the next tick rather than needing crash-recovery logic here.

Money and sizes are `Decimal` (the `core_venue` boundary convention), never
float. Orders are IOC with an explicit limit price derived from the venue's
mark price plus `perp_slippage_bps` -- a deep single order book needs a limit
price, not a pool-depth quote, so there is no `SlippageGuard` here.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from decimal import Decimal
from typing import Callable, Literal

from delta_neutral_alpha.core_venue import (
    CoreVenue,
    CoreVenueError,
    CoreVenueUncertainError,
    FundingEntry,
    SentOrder,
)
from delta_neutral_alpha.hl_precision import (
    Number,
    normalize_px,
    normalize_sz,
    to_decimal,
)
from delta_neutral_alpha.validation import require_plain_int

# basis points in one whole: the divisor that turns a bps figure back into a
# fraction, and the exclusive upper bound on any bps-valued fraction
_BPS_IN_ONE = Decimal(10_000)


@dataclass(frozen=True)
class PerpLegConfig:
    """What a `PerpLeg` trades: the coin, the account it hedges on, the IOC
    limit offset, and the dust floor.

    Validated at construction, since every field here is a way to lose money
    quietly: a zero slippage offset never crosses, and a non-positive dust
    floor reintroduces the livelock it exists to prevent."""

    coin: str
    # the Core account the reads are about: the one holding the margin and the
    # venue position, which must be the account the venue writes on
    address: str
    # IOC limit offset from the mark: sell below it to increase, buy above it
    # to reduce. Must be wider than one tick (see hl_precision.normalize_px).
    perp_slippage_bps: int
    # below this USD notional, step_towards self-terminates (direction="none")
    # instead of sending a dust order. Hyper Core rejects orders under ~$10
    # notional, so a value below that just moves the rejection to the venue.
    min_trade_usd: Decimal

    def __post_init__(self) -> None:
        if not self.coin:
            raise ValueError("coin must be a non-empty string")
        if not self.address.startswith("0x") or len(self.address) != 42:
            raise ValueError(
                f"address must be a 0x-prefixed EVM address; got {self.address!r}"
            )
        require_plain_int("perp_slippage_bps", self.perp_slippage_bps)
        if not 0 < self.perp_slippage_bps < _BPS_IN_ONE:
            # 0 would place the limit exactly at the mark (an IOC that mostly
            # finds nothing to cross); >= 10000 drives the sell-side limit to or
            # below zero, which normalize_px rejects far from here.
            raise ValueError(
                f"perp_slippage_bps must be in 1..9999; got {self.perp_slippage_bps}"
            )
        if not isinstance(self.min_trade_usd, Decimal):
            # Checked before is_finite(), which a float does not have: money is
            # Decimal at the Core boundary, and coercing a float here would
            # carry its binary noise into the dust floor instead of rejecting it.
            raise ValueError(
                f"min_trade_usd must be a Decimal; got "
                f"{type(self.min_trade_usd).__name__} {self.min_trade_usd!r}"
            )
        if not self.min_trade_usd.is_finite() or self.min_trade_usd <= 0:
            raise ValueError(
                f"min_trade_usd must be a positive finite Decimal; got {self.min_trade_usd}"
            )


@dataclass(frozen=True)
class PerpStepReport:
    """The outcome of one `step_towards` call.

    `direction == "none"` with `sent is None` means nothing was sent (at target,
    within the dust floor, or a clamp starved the step); `clamped_by` says what,
    if anything, limited the step below the full gap.

    `error` is set when the order raised, and the leg reports it rather than
    propagating it: a dead tick is the one failure a convergent controller
    cannot fix by re-reading. **The caller must log it** -- a repeated `error`
    is a real failure wearing the costume of a quiet tick.

    `uncertain` splits the two kinds. False means the venue refused and nothing
    applied, so the next tick steps from the same state. True means the outcome
    was never reported (no receipt, a transport failure), so the position may
    or may not have moved and only the next read settles it."""

    target_btc: Decimal
    short_btc_before: Decimal  # positive magnitude of the short held; 0 when flat
    gap_btc_before: Decimal  # signed: target - short_btc_before
    direction: Literal["increase", "decrease", "none"]
    step_btc: Decimal  # size actually sent, after clamps and lot rounding
    limit_px: Decimal | None  # None when no order was sent
    # The cloid of the order attempted, set on a failed send too: after an
    # uncertain one it is the handle to look the order up on the venue. None
    # when no order was attempted.
    cloid: int | None
    # The receipt of a send that returned; None when no order was sent, or
    # when sending raised. It carries no fill: the next tick's read of the
    # venue position is the only outcome check.
    sent: SentOrder | None
    clamped_by: Literal["max_step", "dust"] | None
    error: str | None
    # True only when the venue never reported the outcome; a refusal is False
    uncertain: bool

    def __post_init__(self) -> None:
        # `perp_cloid` and `perp_tx_hash` are logged from the two fields; a
        # mismatch would pair one order's cloid with another's transaction.
        if self.sent is not None and self.sent.cloid != self.cloid:
            raise ValueError(
                f"sent.cloid {self.sent.cloid} is not the report's cloid {self.cloid}"
            )


def _no_trade(
    target: Decimal,
    short_btc_before: Decimal,
    gap: Decimal,
    clamped_by: Literal["max_step", "dust"] | None,
) -> PerpStepReport:
    """The report for a tick that sent no order.

    Terminal for the tick, not an error: the leg never over-trades, and the
    caller's band / liveness logic decides what "close enough" means.
    `clamped_by` carries why nothing was sent -- None at target, "dust" when
    the gap itself is under the floor, "max_step" when the cap shrank a real
    gap to dust, which names the knob to change rather than the symptom."""
    return PerpStepReport(
        target_btc=target,
        short_btc_before=short_btc_before,
        gap_btc_before=gap,
        direction="none",
        step_btc=Decimal(0),
        limit_px=None,
        cloid=None,
        sent=None,
        clamped_by=clamped_by,
        error=None,
        uncertain=False,
    )


class PerpLeg:
    """Drives the Core short hedge toward a target size by bounded steps.

    Construct once with a `CoreVenue` and a config, then call `step_towards`
    each tick. `clock_ns` gives each order its cloid: nanoseconds since the
    epoch, raised to one past the previous cloid when the clock has not moved
    on, so cloids are unique and grow within one run of one leg. Across a
    restart they rely on a clock that moves forward, and on one bot for each
    account."""

    def __init__(
        self,
        venue: CoreVenue,
        config: PerpLegConfig,
        clock_ns: Callable[[], int] = time.time_ns,
    ):
        # The account we read must be the account the venue writes on. When
        # they differ -- a venue built for another vault, a config from another
        # environment -- the read comes back flat rather than failing, so
        # every tick sees no position, sells the full gap again, and the
        # short grows without bound: max_step_usd caps a tick, not the sum.
        # Compared case-insensitively; the two sides come from different
        # places and need not agree on checksum casing.
        if config.address.lower() != venue.account_address.lower():
            raise CoreVenueError(
                f"config.address {config.address} is not the account this venue "
                f"writes on ({venue.account_address}); reads and orders would "
                f"target different accounts"
            )
        self._venue = venue
        self._config = config
        self._clock_ns = clock_ns
        self._last_cloid = 0

    def _next_cloid(self) -> int:
        # The wall clock can step back (NTP, a manual change); a repeated
        # cloid would make two orders indistinguishable on the venue.
        self._last_cloid = max(self._clock_ns(), self._last_cloid + 1)
        return self._last_cloid

    def account_value(self) -> Decimal:
        """The hedge account's USD value, signed: 0 or below when unfunded
        (`core_venue.is_funded`)."""
        return self._venue.account_value(self._config.address)

    def read_leverage(self) -> int | None:
        """The leverage the venue holds this leg's position at, or None when
        flat."""
        position = self._venue.venue_position(self._config.address, self._config.coin)
        return None if position is None else position.leverage

    def funding_received(self, since_ms: int) -> list[FundingEntry]:
        """The funding payments on this leg's coin and account since `since_ms`
        (epoch ms, inclusive), in time order; each `usdc` is + when received."""
        return [
            entry
            for entry in self._venue.funding_since(self._config.address, since_ms)
            if entry.coin == self._config.coin
        ]

    def read_short_btc(self, cross_required: bool = True) -> Decimal:
        """The short currently held, as a positive magnitude (0 when flat).

        Raises if the account is *long*: this leg only ever holds a short, the
        buy-back that reduces it is `reduce_only`, and so a long means either
        the wrong account or someone else trading this one. Either way, trading
        on top of it is the one thing not to do.

        Raises too if the position is on isolated margin, unless
        `cross_required` is False (for reads that send nothing): only its own
        margin backs it, nothing here adds to that, and so a rally can
        liquidate the hedge while the account still holds free margin."""
        position = self._venue.venue_position(self._config.address, self._config.coin)
        if position is None:
            return Decimal(0)
        if not position.is_short:
            raise CoreVenueError(
                f"{self._config.address} is LONG {position.szi} {self._config.coin}; "
                f"the hedge leg only ever holds a short -- check the account and "
                f"who else trades it before stepping"
            )
        if cross_required and not position.is_cross:
            raise CoreVenueError(
                f"{self._config.address} holds its {self._config.coin} short on "
                f"isolated margin; the hedge needs cross margin, where the whole "
                f"account backs it"
            )
        return position.size_abs

    def _read_mark_px(self) -> Decimal:
        """The venue's mark price: what it values the short, its margin and
        its liquidation at."""
        mark_px = self._venue.mark_px(self._config.coin)
        if mark_px <= 0:
            # The wrapper parses whatever the venue sent; a non-positive mark
            # would collapse every notional below the dust floor and read as
            # "converged" forever.
            raise CoreVenueError(f"mark_px({self._config.coin}) is {mark_px}")
        return mark_px

    def would_trade(self, gap_btc: Number) -> bool:
        """Whether an uncapped `step_towards` would send an order for a gap
        of `gap_btc` (either sign) at the current mark: the gap, floored to
        the lot grid, is worth at least `min_trade_usd`.

        It sizes the gap as `step_towards` does, so a caller that waits for
        the hedge by this answer never waits for a gap the leg leaves alone."""
        gap = abs(to_decimal(gap_btc))
        if gap == 0:
            return False
        sz_decimals = self._venue.sz_decimals(self._config.coin)
        step, _ = self._sized_step(gap, self._read_mark_px(), sz_decimals, None)
        return step > 0

    def _sized_step(
        self,
        gap_btc: Decimal,
        mark_px: Decimal,
        sz_decimals: int,
        max_step_usd: Decimal | None,
    ) -> tuple[Decimal, Literal["max_step", "dust"] | None]:
        """The order size for a non-negative gap of `gap_btc`, and what
        limited it below the gap: capped at `max_step_usd` at the mark (None
        = no cap), floored to the lot grid. 0 when the order would be dust,
        with the limit that made it so."""
        if gap_btc * mark_px < self._config.min_trade_usd:
            # Self-termination: an increase toward an exact target rarely lands
            # on gap == 0 (a partial fill leaves a residue). Sizing such a gap
            # to 0 lets `step_towards` report no trade rather than send a dust
            # order the venue rejects for being under its minimum notional.
            return Decimal(0), "dust"

        step = gap_btc
        clamped_by: Literal["max_step", "dust"] | None = None
        if max_step_usd is not None:
            max_step_btc = max_step_usd / mark_px
            if step > max_step_btc:
                step = max_step_btc
                clamped_by = "max_step"

        # Floor to the lot grid: `CoreVenue.order` raises on an off-grid size
        # rather than rounding on our behalf (rounding there would send an
        # order the caller did not ask for). Floor never grows the step past the
        # gap; a sub-lot step floors to 0.
        step = normalize_sz(step, sz_decimals)

        # Re-check after the clamp and the floor: a step that cleared the
        # full-gap dust check can still be shrunk to dust, and sending it would
        # only buy a venue rejection.
        if step * mark_px < self._config.min_trade_usd:
            return Decimal(0), clamped_by or "dust"
        return step, clamped_by

    def step_towards(
        self, target_btc: Number, max_step_usd: Number | None = None
    ) -> PerpStepReport:
        """Send at most one bounded IOC order toward holding `target_btc`.

        Sells to increase the short, buys (`reduce_only`) to reduce it, capped
        at `max_step_usd` of the gap (None = the whole gap). Sends nothing when
        already within the dust floor.

        The tick loop calls this every tick and never stops calling it:
        `direction == "none"` means "nothing to do at this target, at this
        mark", not "converged, we are done". The target, the position and the
        mark all move between ticks, so a tick that traded nothing says nothing
        about the next one."""
        max_step = None if max_step_usd is None else to_decimal(max_step_usd)
        # is_finite() first, and not merged into the comparison: Decimal("NaN")
        # <= 0 raises InvalidOperation rather than answering, and
        # Decimal("Infinity") answers False -- so an infinite cap would pass,
        # make max_step_btc infinite, clamp nothing, and send the whole gap as
        # one order while the operator believed it was bounded. A cap *below*
        # min_trade_usd is not rejected: it clamps to dust and reports
        # clamped_by="max_step", which names the knob to change.
        if max_step is not None and (not max_step.is_finite() or max_step <= 0):
            raise ValueError(
                "max_step_usd must be positive and finite, or None for "
                f"unlimited; got {max_step}"
            )
        target = to_decimal(target_btc)
        if target < 0:
            raise ValueError(f"target_btc must be non-negative; got {target}")

        short_btc_before = self.read_short_btc()
        gap = target - short_btc_before

        if gap == 0:
            # exactly at target -- nothing clamped, nothing to do
            return _no_trade(target, short_btc_before, gap, clamped_by=None)

        mark_px = self._read_mark_px()
        sz_decimals = self._venue.sz_decimals(self._config.coin)
        step, clamped_by = self._sized_step(abs(gap), mark_px, sz_decimals, max_step)
        if step == 0:
            return _no_trade(target, short_btc_before, gap, clamped_by=clamped_by)

        if gap > 0:
            direction: Literal["increase", "decrease"] = "increase"
            is_buy = False  # sell to open/grow a short: cross the bid
            px_factor_bps = _BPS_IN_ONE - self._config.perp_slippage_bps
        else:
            direction = "decrease"
            is_buy = True  # buy back to shrink the short: cross the ask
            px_factor_bps = _BPS_IN_ONE + self._config.perp_slippage_bps
            if step > short_btc_before:
                # target >= 0 and floor-rounding make this unreachable; keep it
                # as a fail-closed guard that (unlike assert) survives python -O,
                # because the venue-side belt for it is reduce_only and a
                # rejection there costs a tick.
                raise ValueError(
                    f"reduce step {step} exceeds the short held {short_btc_before}"
                )

        # The price the limit is offset from, kept apart from the sizing price
        # above although both are the mark: the IOC crosses the book, and the
        # mark can sit off it. The touch (best bid to sell, best ask to buy,
        # from Core's BBO precompile) would be a better anchor once the SDK
        # reads it; the sizing would stay on the mark.
        anchor_px = mark_px
        limit_px = normalize_px(anchor_px * px_factor_bps / _BPS_IN_ONE, sz_decimals)
        # The bps factor is nominal; the grid is what the venue sees. At BTC
        # prices one tick is ~0.1 bps (five significant figures binds before
        # szDecimals does, putting the grid at $1 on a ~$100k price), but it is
        # tens of bps on a cheap coin with a coarse grid -- and there a small
        # perp_slippage_bps rounds back onto, or past, the anchor. Fail loudly:
        # that is a configuration error. Passing says nothing about the book:
        # with the mark more than perp_slippage_bps off it, the IOC crosses
        # nothing, and only the next tick's unchanged venue position shows it.
        if (is_buy and limit_px <= anchor_px) or (not is_buy and limit_px >= anchor_px):
            raise ValueError(
                f"limit {limit_px} does not cross for a "
                f"{'buy' if is_buy else 'sell'} offset from the anchor price {anchor_px}; "
                f"perp_slippage_bps={self._config.perp_slippage_bps} is under one tick"
            )

        cloid = self._next_cloid()
        try:
            sent = self._venue.order(
                self._config.coin,
                is_buy=is_buy,
                size=step,
                limit_px=limit_px,
                # Venue-enforced belt: a buy-back that races a position which
                # shrank in the meantime is rejected rather than flipping the
                # hedge net long. The rejection surfaces as `error` below.
                reduce_only=is_buy,
                cloid=cloid,
            )
        except CoreVenueError as exc:
            return PerpStepReport(
                target_btc=target,
                short_btc_before=short_btc_before,
                gap_btc_before=gap,
                direction=direction,
                step_btc=step,
                limit_px=limit_px,
                cloid=cloid,
                sent=None,
                clamped_by=clamped_by,
                error=str(exc),
                uncertain=isinstance(exc, CoreVenueUncertainError),
            )

        return PerpStepReport(
            target_btc=target,
            short_btc_before=short_btc_before,
            gap_btc_before=gap,
            direction=direction,
            step_btc=step,
            limit_px=limit_px,
            cloid=cloid,
            sent=sent,
            clamped_by=clamped_by,
            error=None,
            uncertain=False,
        )
