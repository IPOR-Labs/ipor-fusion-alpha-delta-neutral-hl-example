"""Convergent perp-leg module.

`PerpLeg.step_towards(target_btc)` reads the venue-merged perp position
from Hyper Core and sends **at most one bounded order** toward holding that
short, returning a report. Like `SpotLeg.step_towards`, it is not one-shot
entry/reduce: the strategy tick loop calls it repeatedly until converged, and
every call re-reads the venue, so a missed, stale or duplicated call is
corrected on the next tick rather than needing crash-recovery logic here.

Money and sizes are `Decimal` (the `core_venue` boundary convention), never
float. Orders are IOC with an explicit limit price derived from the venue mid
plus `perp_slippage_bps` -- a deep single order book needs a limit price, not a
pool-depth quote, so there is no `SlippageGuard` here.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Literal

from delta_neutral_alpha.core_venue import (
    CoreVenue,
    CoreVenueError,
    CoreVenueUncertainError,
    Fill,
    FundingEntry,
    require_funded,
    require_plain_int,
)
from delta_neutral_alpha.hl_precision import (
    Number,
    normalize_px,
    normalize_sz,
    to_decimal,
)

# basis points in one whole: the divisor that turns a bps figure back into a
# fraction, and the exclusive upper bound on any bps-valued fraction
_BPS_IN_ONE = Decimal(10_000)


@dataclass(frozen=True)
class PerpLegConfig:
    """What a `PerpLeg` trades: the coin, the account it hedges on, the leverage
    to apply before the first order, the IOC limit offset, and the dust floor.

    Validated at construction, since every field here is a way to lose money
    quietly: a float leverage signs to the wrong address, a zero slippage offset
    never crosses, and a non-positive dust floor reintroduces the livelock it
    exists to prevent."""

    coin: str
    # the holder EOA (the Core *master* account) the reads are about -- not the
    # agent wallet the venue signs with, which carries no position of its own
    address: str
    leverage: int
    # IOC limit offset from mid: sell below it to increase, buy above it to
    # reduce. Must be wider than one tick (see hl_precision.normalize_px).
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
        require_plain_int("leverage", self.leverage)
        if self.leverage < 1:
            raise ValueError(f"leverage must be >= 1; got {self.leverage}")
        require_plain_int("perp_slippage_bps", self.perp_slippage_bps)
        if not 0 < self.perp_slippage_bps < _BPS_IN_ONE:
            # 0 would place the limit exactly at mid (an IOC that mostly finds
            # nothing to cross); >= 10000 drives the sell-side limit to or below
            # zero, which normalize_px rejects far from here.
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

    `direction == "none"` with `fill is None` means nothing was sent (at target,
    within the dust floor, or a clamp starved the step); `clamped_by` says what,
    if anything, limited the step below the full gap.

    `error` is set when the order raised, and the leg reports it rather than
    propagating it: a dead tick is the one failure a convergent controller
    cannot fix by re-reading. **The caller must log it** -- a repeated `error`
    is a real failure wearing the costume of a quiet tick.

    `uncertain` splits the two kinds. False means the venue refused and nothing
    applied, so the next tick steps from the same state. True means the outcome
    was never reported (a 5xx, a transport failure), so the position may or may
    not have moved and only the next read settles it."""

    target_btc: Decimal
    short_btc_before: Decimal  # positive magnitude of the short held; 0 when flat
    gap_btc_before: Decimal  # signed: target - short_btc_before
    direction: Literal["increase", "decrease", "none"]
    step_btc: Decimal  # size actually sent, after clamps and lot rounding
    limit_px: Decimal | None  # None when no order was sent
    fill: Fill | None  # None when no order was sent, or when one raised
    clamped_by: Literal["max_step", "dust"] | None
    error: str | None
    # True only when the venue never reported the outcome; a refusal is False
    uncertain: bool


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
        fill=None,
        clamped_by=clamped_by,
        error=None,
        uncertain=False,
    )


class PerpLeg:
    """Drives the Core short hedge toward a target size by bounded steps.

    Construct once with a `CoreVenue` and a config; call `apply_leverage` at
    startup, then `step_towards` each tick until converged."""

    def __init__(self, venue: CoreVenue, config: PerpLegConfig):
        # The account we read must be the account the venue writes on. When
        # they differ -- the agent wallet configured as `address`, a stale
        # master, a config from another environment -- the read comes back flat
        # rather than failing, so every tick sees no position, sells the full
        # gap again, and the short grows without bound: max_step_usd caps a
        # tick, not the sum. Compared case-insensitively; the two sides come
        # from different places and need not agree on checksum casing.
        if config.address.lower() != venue.account_address.lower():
            raise CoreVenueError(
                f"config.address {config.address} is not the account this venue "
                f"writes on ({venue.account_address}); reads and orders would "
                f"target different accounts"
            )
        self._venue = venue
        self._config = config

    def require_funded(self) -> Decimal:
        """Assert the hedge account is funded, returning its USD value.

        The tick loop calls this at the top of *every* tick, not only at
        startup: the same read that catches a never-funded or wrong account
        before anything is signed also catches the account being drained
        mid-run, which would otherwise surface as a rejected order and read as
        a bug in the leg."""
        return require_funded(self._venue, self._config.address)

    def apply_leverage(self) -> None:
        """Assert the account is funded, then set the configured leverage.

        Leverage is a startup concern, so the tick loop calls this once rather
        than per tick: it only changes when the config does, and every signed
        action spends rate limit. The funded check runs first because an
        unfunded or wrong account answers a leverage write with "does not
        exist", which reads as a signing bug and is debugged as one."""
        self.require_funded()
        self._venue.set_leverage(self._config.coin, self._config.leverage)

    def funding_received(self, since_ms: int) -> list[FundingEntry]:
        """The funding payments on this leg's coin and account since `since_ms`
        (epoch ms, inclusive), in time order; each `usdc` is + when received."""
        return [
            entry
            for entry in self._venue.funding_since(self._config.address, since_ms)
            if entry.coin == self._config.coin
        ]

    def read_short_btc(self) -> Decimal:
        """The short currently held, as a positive magnitude (0 when flat).

        Raises if the account is *long*: this leg only ever holds a short, the
        buy-back that reduces it is `reduce_only`, and so a long means either
        the wrong account or someone else trading this one. Either way, trading
        on top of it is the one thing not to do."""
        position = self._venue.venue_position(self._config.address, self._config.coin)
        if position is None:
            return Decimal(0)
        if not position.is_short:
            raise CoreVenueError(
                f"{self._config.address} is LONG {position.szi} {self._config.coin}; "
                f"the hedge leg only ever holds a short -- check the account and "
                f"who else trades it before stepping"
            )
        return position.size_abs

    def step_towards(
        self, target_btc: Number, max_step_usd: Number | None = None
    ) -> PerpStepReport:
        """Send at most one bounded IOC order toward holding `target_btc`.

        Sells to increase the short, buys (`reduce_only`) to reduce it, capped
        at `max_step_usd` of the gap (None = the whole gap). Sends nothing when
        already within the dust floor.

        The tick loop calls this every tick and never stops calling it:
        `direction == "none"` means "nothing to do at this target, at this
        mid", not "converged, we are done". The target, the position and the
        mid all move between ticks, so a tick that traded nothing says nothing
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

        mid = self._venue.mid(self._config.coin)
        if mid <= 0:
            # The wrapper parses whatever the venue sent; a non-positive mid
            # would collapse every notional below the dust floor and read as
            # "converged" forever.
            raise CoreVenueError(f"mid({self._config.coin}) is {mid}")

        if abs(gap) * mid < self._config.min_trade_usd:
            # Self-termination: an increase toward an exact target rarely lands
            # on gap == 0 (a partial fill leaves a residue), so without this a
            # caller looping "until direction == 'none'" sends dust orders the
            # venue rejects for being under its minimum notional.
            return _no_trade(target, short_btc_before, gap, clamped_by="dust")

        step = abs(gap)
        clamped_by: Literal["max_step", "dust"] | None = None
        if max_step is not None:
            max_step_btc = max_step / mid
            if step > max_step_btc:
                step = max_step_btc
                clamped_by = "max_step"

        # Floor to the lot grid: the venue rejects an off-grid size, and the
        # wrapper refuses to round on our behalf (rounding there would send an
        # order the caller did not ask for). Floor never grows the step past the
        # gap; a sub-lot step floors to 0 and is handled as dust below.
        sz_decimals = self._venue.sz_decimals(self._config.coin)
        step = normalize_sz(step, sz_decimals)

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

        # Re-check after the clamp and the floor: a step that cleared the
        # full-gap dust check can still be shrunk to dust, and sending it would
        # only buy a venue rejection.
        if step * mid < self._config.min_trade_usd:
            return _no_trade(
                target, short_btc_before, gap, clamped_by=clamped_by or "dust"
            )

        limit_px = normalize_px(mid * px_factor_bps / _BPS_IN_ONE, sz_decimals)
        # The bps factor is nominal; the grid is what the venue sees. At BTC
        # prices one tick is ~0.1 bps (five significant figures binds before
        # szDecimals does, putting the grid at $1 on a ~$100k mid), but it is
        # tens of bps on a cheap coin with a coarse grid -- and there a small
        # perp_slippage_bps rounds back onto, or past, mid, so the IOC crosses
        # nothing, every tick, reporting a clean zero fill. Fail loudly
        # instead: a non-crossing limit is a configuration error, not a market
        # outcome.
        if (is_buy and limit_px <= mid) or (not is_buy and limit_px >= mid):
            raise ValueError(
                f"limit {limit_px} does not cross for a "
                f"{'buy' if is_buy else 'sell'} at mid {mid}; "
                f"perp_slippage_bps={self._config.perp_slippage_bps} is under one tick"
            )

        try:
            fill = self._venue.order(
                self._config.coin,
                is_buy=is_buy,
                size=step,
                limit_px=limit_px,
                # Venue-enforced belt: a buy-back that races a position which
                # shrank in the meantime is rejected rather than flipping the
                # hedge net long. The rejection surfaces as `error` below.
                reduce_only=is_buy,
            )
        except CoreVenueError as exc:
            return PerpStepReport(
                target_btc=target,
                short_btc_before=short_btc_before,
                gap_btc_before=gap,
                direction=direction,
                step_btc=step,
                limit_px=limit_px,
                fill=None,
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
            fill=fill,
            clamped_by=clamped_by,
            error=None,
            uncertain=False,
        )
