"""The delta-neutral strategy tick.

One tick: read the world, aim the spot leg at its share of the vault's
deployable capital, let it take at most one bounded step, hedge the spot the
vault actually ended up holding, and log what happened. Nothing here
remembers anything between ticks -- both legs re-read their venue every call,
so a missed, duplicated or half-applied step is corrected by the next tick
rather than by recovery logic. The one rule that spans ticks is enforced the
same way, by reading rather than remembering: the spot leg is not allowed to
get more than one step ahead of the hedge.

A tick first asks whether the vault has a Core action pending, and does
nothing else while one is: the vault's `execute` reverts for everyone until
it settles, so any step would only fail. The next tick asks again.

The split is the margin rule: deployable capital `D` is everything the vault
holds on both venues (idle USDC, the UBTC's value, the free USDC on Core
spot, the perp account's value), the spot target is `S = D * L / (L + 1)`
and the margin target `M = S / L`, with `L` = `MARGIN_LEVERAGE`. So the
short, as large as the spot, is backed by margin as if at `L`x, whatever
leverage Core holds it at. A swap or a transfer between the venues moves
value between the terms of `D` and leaves it alone, so the targets are a
fixed point: a deposit raises them and gets deployed over the following
ticks without anything having to track that it arrived.

The margin stage comes before the spot leg, since an order that grows the
short needs the margin first. It moves USDC one hop towards `M` (HyperEVM
to Core spot, or Core spot to the perp margin), at most one move per tick.
A sent move makes a Core action pending, so it ends the tick; the next
ticks skip until it settles, then the legs run. A refused move lets the
legs run, but holds spot increases back: the spot, and with it the short,
must not grow against a margin that cannot. A fresh vault's account is
funded the same way, from its idle USDC; while the account is unfunded and
no move is under way, the tick raises before the legs.
"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal, Protocol

from ipor_fusion import Amount, PlasmaVault, PriceOracleMiddlewareManager, Web3Context
from structlog.typing import FilteringBoundLogger

from delta_neutral_alpha.config import AppConfig
from delta_neutral_alpha.core_scales import usd6_floor, usd_from_raw
from delta_neutral_alpha.core_venue import (
    CoreVenueError,
    CoreVenueUncertainError,
    cloid_hex,
    is_funded,
)
from delta_neutral_alpha.core_venue_vault import (
    CORE_ACTIVATION_FEE_USD,
    CorePendingState,
    CoreSpotUsdc,
    CoreVenueVault,
    SentTransfer,
)
from delta_neutral_alpha.logging_config import (
    decimal_to_str,
    get_logger,
    units_to_str,
    usd_to_str,
    utc_time,
)
from delta_neutral_alpha.perp_leg import PerpLeg, PerpStepReport
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.spot_leg import OnChainCapOnlyGuard, SpotLeg, StepReport

# The leverage the margin rule sizes the margin at: margin target = spot
# target / 5, and the short matches the spot. Below Core's default for BTC
# (cross, 20x; at most 40x), so once the margin is at its target the short
# sits well clear of liquidation whatever leverage Core holds it at.
MARGIN_LEVERAGE = 5

# Gas headroom warning. GAS_PER_BATCH is a high budget per transaction: the
# alpha bot's transactions use 0.3-0.6M gas on mainnet, so the warning comes
# early. Warn while there is still time to top up rather than at zero, because
# a signer that runs dry mid-batch fails as a transaction error and reads as a
# broken rebalance rather than as an empty wallet.
GAS_PER_BATCH = 1_600_000
MIN_BATCHES_OF_GAS = 20
# Floor under the gas price used for that estimate: a node answering 0 would
# make the check vacuous. 0.1 gwei is what HyperEVM charged when we measured.
MIN_GAS_PRICE_WEI = 10**8

# HYPE is HyperEVM's gas token, 18 decimals like ether.
HYPE_DECIMALS = 18


class SpotLegProtocol(Protocol):
    """What the tick needs from the spot leg.

    Declared by the consumer, and `SpotLeg` satisfies it structurally without
    knowing it exists. The perp side needs no equivalent: `PerpLeg` already
    runs offline over a stubbed `CoreVenue`, whereas a `SpotLeg` would need
    four SDK objects faked to construct at all -- and a plausible-but-wrong
    fake of a vault is exactly the kind of test this repo avoids."""

    def read_idle_usdc(self) -> Amount: ...

    def read_position_ubtc(self) -> Amount: ...

    def usdc_per_ubtc(self) -> Fraction: ...

    def step_towards(
        self, target_ubtc: Amount, max_step_usd: Decimal | float | None = None
    ) -> StepReport: ...


class CoreAccountReads(Protocol):
    """The reads of the vault's Core account beyond the perp leg: whether a
    Core action is pending (`pending_state`), read before either leg; and
    the USDC on Core spot (`core_usdc`), not yet margin.

    Both belong to the vault, not to a leg: while an action is pending, the
    vault's `execute` reverts for both legs, the spot leg's swaps included;
    and Core spot USDC is the vault's capital in transit to the perp margin.
    So the tick reaches them here, not through `PerpLeg`. A caller that only
    shows the account takes this protocol, so pyright refuses a send through
    it."""

    def pending_state(self) -> CorePendingState: ...

    def core_usdc(self) -> CoreSpotUsdc: ...


class CoreAccountProtocol(CoreAccountReads, Protocol):
    """What the tick needs from the vault's Core account beyond the perp leg:
    the reads of `CoreAccountReads`; the refresh of market 55
    (`refresh_core_market`), sent after both legs, as market 55 is a market
    of the vault, not of a leg; and the margin moves
    (`transfer_to_core`, `transfer_to_perp`), as the USDC they move is the
    vault's.

    `CoreVenueVault` provides it, the same object the perp leg trades
    through; it matches this protocol by its methods, without naming it."""

    def refresh_core_market(self) -> SentTx: ...

    def transfer_to_core(self, usdc: Amount) -> SentTransfer: ...

    def transfer_to_perp(self, usd: Decimal) -> SentTx: ...


@dataclass(frozen=True)
class SkippedTick:
    """A tick that stopped at its first stage: a Core action was pending."""

    pending: CorePendingState


@dataclass(frozen=True)
class RefreshReport:
    """The outcome of the tick's market-55 refresh.

    `error` is set when the refresh raised, and the tick reports it rather
    than propagating it, as the perp leg does an order's: a raise would lose
    the tick's event, the order's cloid included, and a refresh refused by
    the NAV-jump breaker would refuse again after every restart. The next
    tick retries. `uncertain` splits the two kinds as `PerpStepReport`'s
    does."""

    tx: SentTx | None  # None when sending raised
    error: str | None
    uncertain: bool


@dataclass(frozen=True)
class SentMove:
    """A margin move whose transaction was mined, as `SentOrder` is an
    order's."""

    # What left the source, exact. Below the move's amount only for a
    # `to_core` whose vault held less USDC at the send than at the read.
    usd: Decimal
    tx: SentTx

    def __post_init__(self) -> None:
        if self.usd <= 0:
            raise ValueError(f"SentMove.usd must be > 0; got {self.usd}")


@dataclass(frozen=True)
class MarginStepReport:
    """The outcome of the tick's margin stage: what `margin_step` gave and
    what became of it.

    It records what happened; what the tick does next (stop, or go on to
    the legs) is the tick's decision, made from `may_be_pending`. A move
    that fails is recorded here (`error`), not raised, as a failed refresh
    is (`RefreshReport`). `uncertain` tells the two kinds of failure apart:
    false, the move was refused and nothing happened; true, the outcome is
    unknown and the transaction may still land."""

    step: MarginStep
    sent: SentMove | None  # None: no move, or sending it raised
    error: str | None
    uncertain: bool

    def __post_init__(self) -> None:
        broken = self._broken_rule()
        if broken is not None:
            raise ValueError(
                f"MarginStepReport for {self.step.direction!r} with sent "
                f"{self.sent}, error {self.error!r}, uncertain {self.uncertain}: "
                f"{broken}"
            )

    def _broken_rule(self) -> str | None:
        """The first rule the report breaks, or None."""
        if self.step.direction == "none":
            if self.sent is not None or self.error is not None:
                return "'none' sends nothing and fails at nothing"
        elif (self.sent is None) == (self.error is None):
            return "a move is either sent or failed"
        if self.uncertain and self.error is None:
            return "only a failure can be uncertain"
        return None

    @property
    def may_be_pending(self) -> bool:
        """A sent or uncertain move: the vault's Core action can be pending,
        and then its `execute` reverts for everyone."""
        return self.sent is not None or self.uncertain


def smallest_fundable_usd(
    floor: Decimal, margin_leverage: int, core_free_usd: Decimal
) -> Decimal:
    """The deployable capital `D` from which the margin stage funds an unfunded
    Core account holding `core_free_usd` on Core spot; `floor` is the move
    floor (`AppConfig.min_trade_usd`), L the leverage.

    A fresh account (nothing on Core spot): the first move takes `M` =
    `D` / (L + 1) to Core spot, which keeps `CORE_ACTIVATION_FEE_USD` of it;
    the second moves the rest to perp and must reach the floor, so `D` >=
    (L + 1) x (floor + fee). Below that, from (L + 1) x floor, the first move
    goes and the second does not: the USDC waits on Core spot. With USDC
    there already, the refill is `M` less it and must reach the floor, so
    `D` >= (L + 1) x (floor + `core_free_usd`). The larger of the two
    covers both cases; it overstates for an account that already paid the
    fee and holds less than it."""
    return (margin_leverage + 1) * (floor + max(core_free_usd, CORE_ACTIVATION_FEE_USD))


_CHECK_VAULT_ADDRESS_HINT = "Check also that PLASMA_VAULT_ADDRESS names the vault."


def unfunded_hint(floor: Decimal, core_free_usd: Decimal) -> str:
    """What an operator does about an unfunded Core account holding
    `core_free_usd` on Core spot; the tick's error and `vault-admin
    status`'s warning both end with it."""
    smallest = smallest_fundable_usd(floor, MARGIN_LEVERAGE, core_free_usd)
    return (
        f"The alpha bot funds it from the vault's USDC once the vault's capital "
        f"reaches ${usd_to_str(smallest)}, and stops before the legs "
        f"otherwise. {_CHECK_VAULT_ADDRESS_HINT}"
    )


def unfunded_message(
    reads: TickReads, margin: MarginStepReport, floor: Decimal, ubtc_decimals: int
) -> str:
    """Why the tick stops on an unfunded margin account (`reads.margin_usd`,
    0 or below), with what its margin stage did instead of funding it;
    `floor` as in `unfunded_hint`.

    The advice depends on why. A refused move: its reason, as capital is not
    the problem. UBTC held and no USDC to move (a liquidated short): the
    vault is large enough, and a deposit of one move's worth funds the
    margin and lets the legs sell the excess UBTC on later ticks. Otherwise
    the vault is too small: `unfunded_hint`'s capital figure."""
    margin_usd = usd_to_str(reads.margin_usd)
    head = (
        f"the vault's Core account has no funded margin (account value ${margin_usd})"
    )
    if margin.error is not None:
        return (
            f"{head}, and the margin stage's {margin.step.direction} move of "
            f"${usd_to_str(margin.step.usd)} was refused: {margin.error}. The "
            f"next tick tries it again; act on the refusal. "
            f"{_CHECK_VAULT_ADDRESS_HINT}"
        )
    no_move = (
        "the margin stage moves nothing: the vault's USDC, on HyperEVM or on "
        "Core spot, is under the floor of one move"
    )
    if int(reads.held_ubtc) == 0:
        hint = unfunded_hint(floor, reads.core_usdc.free)
        return f"{head}, and {no_move}. {hint}"
    held = units_to_str(int(reads.held_ubtc), ubtc_decimals)
    deposit = usd_to_str(floor + CORE_ACTIVATION_FEE_USD)
    return (
        f"{head}, and {no_move}; the alpha bot does not sell the vault's "
        f"{held} UBTC while the account is unfunded. Deposit at least "
        f"${deposit} of USDC to the vault: the alpha bot moves it to the margin "
        f"and rebalances from there. {_CHECK_VAULT_ADDRESS_HINT}"
    )


@dataclass(frozen=True)
class CapitalTargets:
    """The margin rule's split of the vault's capital (`capital_targets`).

    `margin_target_usd` is what the perp account's value should be; the
    tick's margin stage moves USDC towards it."""

    deployable_usd: Fraction  # D
    spot_target_usd: Fraction  # S
    margin_target_usd: Fraction  # M
    # S in UBTC, floored: what the spot leg steps towards.
    spot_target_ubtc: Amount


@dataclass(frozen=True)
class TickReads:
    """What stages 2-5 of a tick read and computed, before anything is sent.
    Both kinds of tick that get past stage 1 hold it: a `FullTick` and a
    `MarginMoveTick`; a `SkippedTick` stops before them."""

    idle_usdc: Amount
    held_ubtc: Amount
    usdc_per_ubtc: Fraction
    margin_usd: Decimal
    core_usdc: CoreSpotUsdc
    short_btc: Decimal
    targets: CapitalTargets
    # Unhedged delta at the top of the tick, before either leg moved, in BTC:
    # the number a delta-neutral strategy exists to keep near zero, so it goes
    # in the tick event (as `spot_ahead_usd`) whether or not it bound anything.
    # Signed -- positive is the spot leg ahead of the hedge (net long),
    # negative the hedge ahead (net short). Those are different risks, and the
    # sign is what tells them apart.
    spot_ahead_btc: Decimal

    @property
    def spot_ahead_usd(self) -> Fraction:
        """`spot_ahead_btc` at the vault's oracle price."""
        return Fraction(self.spot_ahead_btc) * self.usdc_per_ubtc


# Why stage 7 held a spot increase back this tick: `hedge_lag`, the spot leg
# is ahead of the hedge by a gap the perp leg would trade; `margin_refused`,
# stage 6's margin move was refused. None when it did not.
SpotHeldBy = Literal["hedge_lag", "margin_refused"] | None


@dataclass(frozen=True)
class FullTick:
    """A tick that ran every stage: what it saw (`reads`) and what each leg
    did with it.

    Built so `tick_fields` is a pure function of it: the tick's event is what
    an operator follows the strategy by, and the only place a perp rejection
    ever surfaces, so it is worth being able to test without a chain."""

    reads: TickReads
    # No move, or a refused one: a move that may be pending ends the tick
    # (`MarginMoveTick`).
    margin: MarginStepReport
    spot_held_by: SpotHeldBy
    spot: StepReport
    perp: PerpStepReport
    # The market-55 refresh; None when the tick sent none: the order's
    # `execute` refreshed the market, or the order's outcome is unknown.
    refresh: RefreshReport | None

    def __post_init__(self) -> None:
        if self.margin.may_be_pending:
            raise ValueError(
                "FullTick with a margin move that may be pending: such a "
                "move ends the tick, as a MarginMoveTick"
            )


@dataclass(frozen=True)
class MarginMoveTick:
    """A tick ended by its margin stage: a move was sent, or its outcome is
    unknown. Either way the vault's Core action can be pending, so the legs
    and the refresh would only fail; the next ticks skip until it settles."""

    reads: TickReads
    margin: MarginStepReport

    def __post_init__(self) -> None:
        if not self.margin.may_be_pending:
            raise ValueError(
                "MarginMoveTick with a margin stage that cannot be pending: "
                "the tick goes on to the legs, as a FullTick"
            )


def capital_targets(
    idle_usdc: Amount,
    held_ubtc: Amount,
    usdc_per_ubtc: Fraction,
    core_free_usd: Decimal,
    margin_usd: Decimal,
    margin_leverage: int,
    usdc_decimals: int,
    ubtc_decimals: int,
) -> CapitalTargets:
    """The margin rule (module docstring): `D`, then `S` and `M` from it.

    `D` counts every place the vault's capital can be deployed from, so the
    targets are a fixed point rather than a ratchet: buying UBTC or moving
    USDC to Core shifts value between the terms and leaves the sum alone;
    only a deposit, a withdrawal, a price move, the hedge's PnL and funding,
    or a change in a Core spot order's hold shift it. `core_free_usd` and
    `margin_usd` are added as separate balances, as Core keeps spot and perp
    collateral apart in its standard account mode; an account mode that
    pools them would count that USDC twice.

    Of Core spot's USDC, `D` counts only the free part (`CoreSpotUsdc.free`):
    USDC held by an open Core spot order cannot reach the perp margin, and
    counting it would leave the margin short by the hold once a shortfall is
    paid from the spot leg's sale (it sells down to `S = D - M`). `D`
    therefore differs from the NAV (market 55 counts the total) by the
    hold. This bot places no Core spot orders: the hold is 0.

    Taking the leverage as a parameter keeps this a function of its inputs
    alone and puts the choice at the call site.

    Exact rationals throughout, and the UBTC target floored at the end -- it
    feeds a swap size, where a float's rounding would show up as a step that
    misses its own trade floor by a satoshi."""
    idle_usd = Fraction(int(idle_usdc), 10**usdc_decimals)
    held_usd = Fraction(int(held_ubtc), 10**ubtc_decimals) * usdc_per_ubtc
    deployable_usd = (
        idle_usd + held_usd + Fraction(core_free_usd) + Fraction(margin_usd)
    )
    # `D` stays signed, the targets do not: `vault-admin status` passes an
    # unfunded account's value, which can be below zero.
    spot_usd = (
        max(deployable_usd, Fraction(0)) * margin_leverage / (margin_leverage + 1)
    )
    return CapitalTargets(
        deployable_usd=deployable_usd,
        spot_target_usd=spot_usd,
        margin_target_usd=spot_usd / margin_leverage,
        spot_target_ubtc=Amount(int(spot_usd / usdc_per_ubtc * 10**ubtc_decimals)),
    )


def ubtc_to_btc(ubtc: Amount, ubtc_decimals: int) -> Decimal:
    """UBTC is wrapped BTC 1:1, so the spot quantity *is* the hedge size."""
    return Decimal(int(ubtc)).scaleb(-ubtc_decimals)


def tick_reads(
    *,
    idle_usdc: Amount,
    held_ubtc: Amount,
    usdc_per_ubtc: Fraction,
    margin_usd: Decimal,
    core_usdc: CoreSpotUsdc,
    short_btc: Decimal,
    usdc_decimals: int,
    ubtc_decimals: int,
) -> TickReads:
    """Stages 2-4's reads with what stage 5 computes from them: the targets by
    the margin rule and the unhedged delta. The one place the alpha bot and
    `vault-admin status` turn reads into `TickReads`."""
    targets = capital_targets(
        idle_usdc,
        held_ubtc,
        usdc_per_ubtc,
        core_free_usd=core_usdc.free,
        margin_usd=margin_usd,
        margin_leverage=MARGIN_LEVERAGE,
        usdc_decimals=usdc_decimals,
        ubtc_decimals=ubtc_decimals,
    )
    return TickReads(
        idle_usdc=idle_usdc,
        held_ubtc=held_ubtc,
        usdc_per_ubtc=usdc_per_ubtc,
        margin_usd=margin_usd,
        core_usdc=core_usdc,
        short_btc=short_btc,
        targets=targets,
        spot_ahead_btc=ubtc_to_btc(held_ubtc, ubtc_decimals) - short_btc,
    )


# Where the margin stage moves USDC: "to_core" from the vault on HyperEVM to
# its Core spot balance, "to_perp" from Core spot to the perp margin; "none"
# is no move.
MarginDirection = Literal["to_core", "to_perp", "none"]


@dataclass(frozen=True)
class MarginStep:
    """The margin stage's one move (`margin_step`)."""

    direction: MarginDirection
    # USDC to move, floored to 6 decimals; 0 exactly when direction is "none".
    usd: Decimal

    def __post_init__(self) -> None:
        if self.usd < 0 or (self.usd == 0) != (self.direction == "none"):
            raise ValueError(
                f"MarginStep direction {self.direction!r} with usd {self.usd}: "
                f"a move is a positive amount exactly when the direction is not "
                f"'none'"
            )


def margin_step(
    margin_target_usd: Fraction,
    margin_usd: Decimal,
    core_free_usd: Decimal,
    idle_usd: Fraction,
    floor_usd: Decimal,
) -> MarginStep:
    """One move of USDC towards the margin target `M` (`margin_target_usd`),
    along HyperEVM -> Core spot -> perp margin; one move per tick. `D`,
    `S` and `M` are the margin rule's (module docstring).

    Refills Core spot first, as far as idle USDC goes, then moves what Core
    spot holds to perp. Refilling first takes one move fewer when Core spot
    holds part of the margin shortfall (`M - margin`), and leaves no USDC
    parked on Core spot.

    A move under `floor_usd` is never sent: it is the floor the legs trade
    at (`min_trade_usd`), so a move of exactly the floor is sent. Excess
    margin (a negative shortfall) moves nothing: this function never
    moves USDC back.

    Each move is checked against the floor alone, so a shortfall whose
    refill and move are each under the floor stays: up to two floors,
    whatever idle holds; up to two floors plus the spot leg's floor when
    idle is short too and the spot leg, above its target by
    `margin_shortfall - core_free - idle`, is under its own floor. It
    clears on a deposit or a price move.

    A refused refill blocks the move to perp: while `to_core` reaches the
    floor it is the move returned, refused tick after tick, and the free
    Core spot USDC never moves on. This function does not fall back to
    `to_perp` while the refill is refused, for three reasons:

    - Core spot rarely holds free USDC: the refill leaves none parked.
    - The tick holds spot increases back while a move is refused, which
      bounds the cost.
    - A refill refused on every tick needs the operator anyway.

    `core_free_usd` is Core spot's free USDC (`CoreSpotUsdc.free`), in the
    refill (`margin_shortfall - core_free`) and in the move
    (`min(core_free, margin_shortfall)`): USDC held by an open Core spot
    order cannot reach perp, so counting it as already on Core would leave
    the margin short by the hold while the order is open. `D` counts the
    free part alone for the same reason (`capital_targets`).

    Amounts are floored to 6 decimals, the resolution of both transfers
    (USDC on HyperEVM, USD on Core's margin fuse), so the move returned is
    the one sent and the floor applies to it."""
    margin_shortfall = margin_target_usd - Fraction(margin_usd)
    core_free = Fraction(core_free_usd)
    # What Core spot lacks, as far as HyperEVM has it.
    to_core = _floor_move(min(margin_shortfall - core_free, idle_usd))
    # What perp lacks, as far as Core spot has it.
    to_perp = _floor_move(min(core_free, margin_shortfall))
    if to_core >= floor_usd:
        return MarginStep("to_core", to_core)
    if to_perp >= floor_usd:
        return MarginStep("to_perp", to_perp)
    return MarginStep("none", Decimal(0))


def _floor_move(usd: Fraction) -> Decimal:
    """`usd` floored to 6 decimals; a negative amount is no move."""
    return usd_from_raw(usd6_floor(max(usd, Fraction(0))))


def _usdc_units(usd: Decimal, decimals: int) -> Amount:
    """`usd` in USDC's EVM units (`decimals` of them per dollar).
    `margin_step` floors every move to 6 decimals, as many as USDC has, so
    the conversion is exact. With fewer than 6 `decimals`, a move would
    leave a fraction of a unit; this raises then, rather than round it."""
    units = usd.scaleb(decimals)
    if units != units.to_integral_value():
        raise ValueError(f"${usd} is not a whole number of {decimals}-decimal units")
    return Amount(int(units))


def format_btc(value: Decimal) -> str:
    return f"{value:.8f}"


def _tx_fields(prefix: str, tx: SentTx | None) -> dict[str, object]:
    return {
        f"{prefix}_tx_hash": tx.tx_hash if tx is not None else None,
        f"{prefix}_gas_used": tx.gas_used if tx is not None else None,
    }


def _spot_fields(
    report: StepReport, usdc_per_ubtc: Fraction, decimals: int
) -> dict[str, object]:
    traded = report.direction != "none"
    step_usd = Fraction(int(report.step_ubtc), 10**decimals) * usdc_per_ubtc
    return {
        "spot_target_ubtc": units_to_str(int(report.target_ubtc), decimals),
        "spot_direction": report.direction,
        # On a no-trade, why nothing traded: None is "at target".
        "spot_clamped_by": report.clamped_by,
        "spot_step_ubtc": (
            units_to_str(int(report.step_ubtc), decimals) if traded else None
        ),
        "spot_step_usd": usd_to_str(step_usd) if traded else None,
        **_tx_fields("spot", report.tx),
    }


def _perp_fields(report: PerpStepReport) -> dict[str, object]:
    attempted = report.direction != "none"
    return {
        "perp_target_btc": format_btc(report.target_btc),
        "perp_direction": report.direction,
        "perp_clamped_by": report.clamped_by,
        "perp_step_btc": format_btc(report.step_btc) if attempted else None,
        # Never silently dropped. The leg reports a rejected order rather than
        # raising, so a failed send costs one tick instead of the whole run;
        # the price of that choice is that the report of a tick that was
        # refused looks exactly like the report of a tick with nothing to do.
        # The error is what separates them, and a repeated one is a real
        # failure rather than a quiet market. `perp_uncertain` true: the
        # order may have applied.
        "perp_error": report.error,
        "perp_uncertain": report.uncertain if report.error is not None else None,
        # What was sent; the fill is unknown at send time. An IOC whose limit
        # crosses nothing looks exactly like a trade here; the tell is
        # `perp_short_btc` unchanged on the next tick. The cloid is set on a
        # failed send too: after an uncertain one, it finds the order.
        "perp_cloid": cloid_hex(report.cloid) if report.cloid is not None else None,
        **_tx_fields("perp", report.sent.tx if report.sent is not None else None),
    }


def _margin_fields(report: MarginStepReport) -> dict[str, object]:
    step = report.step
    moves = step.direction != "none"
    sent = report.sent
    return {
        "margin_direction": step.direction,
        # All six decimals, where the other `*_usd` fields are rounded to the
        # cent: a move is a known amount, not an estimate.
        "margin_step_usd": decimal_to_str(step.usd) if moves else None,
        # What left the source (`SentMove.usd`).
        "margin_sent_usd": decimal_to_str(sent.usd) if sent is not None else None,
        # Set: the move failed; the next tick tries again. Three-valued
        # `margin_uncertain`, as `perp_uncertain`.
        "margin_error": report.error,
        "margin_uncertain": report.uncertain if report.error is not None else None,
        **_tx_fields("margin", sent.tx if sent is not None else None),
    }


# The fields of what a tick does after its margin stage (the legs, the
# refresh): from the step reports in a `FullTick`, all None in a
# `MarginMoveTick`, where nothing ran after it. A test holds the two kinds'
# key sets equal.
_AFTER_MARGIN_FIELDS = (
    "spot_held_by",
    "spot_target_ubtc",
    "spot_direction",
    "spot_clamped_by",
    "spot_step_ubtc",
    "spot_step_usd",
    "spot_tx_hash",
    "spot_gas_used",
    "perp_target_btc",
    "perp_direction",
    "perp_clamped_by",
    "perp_step_btc",
    "perp_error",
    "perp_uncertain",
    "perp_cloid",
    "perp_tx_hash",
    "perp_gas_used",
    "refresh_error",
    "refresh_uncertain",
    "refresh_tx_hash",
    "refresh_gas_used",
)


def tick_fields(
    report: FullTick | MarginMoveTick, spot_decimals: int, usdc_decimals: int
) -> dict[str, object]:
    """The fields of the one event a tick logs: what an operator reads.

    Three groups: what the tick read, its margin stage, and what it did after
    the margin stage (the legs, the refresh). A `FullTick` ran to the end
    and fills all three; a `MarginMoveTick` stopped at its margin stage and
    logs the third group's keys as None, so every tick event that ran past
    stage 1 has the same keys."""
    after_margin = (
        None
        if isinstance(report, MarginMoveTick)
        else _after_margin_fields(report, spot_decimals)
    )
    return margin_step_fields(
        report.reads, report.margin, after_margin, spot_decimals, usdc_decimals
    )


def margin_step_fields(
    reads: TickReads,
    margin: MarginStepReport,
    after_margin: dict[str, object] | None,
    spot_decimals: int,
    usdc_decimals: int,
) -> dict[str, object]:
    """`tick_fields`' three groups from their parts; `after_margin` None:
    nothing ran after the margin stage, and its keys are logged as None. The
    tick's stop on an unfunded account logs these too, so its event has the
    `tick` event's keys."""
    return {
        **read_fields(reads, spot_decimals, usdc_decimals),
        **_margin_fields(margin),
        **(
            after_margin
            if after_margin is not None
            else {key: None for key in _AFTER_MARGIN_FIELDS}
        ),
    }


def _after_margin_fields(report: FullTick, spot_decimals: int) -> dict[str, object]:
    """The fields named in `_AFTER_MARGIN_FIELDS`, from a tick that went on
    to the legs."""
    return {
        # `SpotHeldBy`. `hedge_lag`: normal once, as the hedge catches up on
        # the next tick; tick after tick, the perp venue is not filling.
        # `margin_refused`: see `margin_error`.
        "spot_held_by": report.spot_held_by,
        **_spot_fields(report.spot, report.reads.usdc_per_ubtc, spot_decimals),
        **_perp_fields(report.perp),
        **_refresh_fields(report.refresh),
    }


def read_fields(
    reads: TickReads, spot_decimals: int, usdc_decimals: int
) -> dict[str, object]:
    """The tick event's fields from the top-of-tick reads; `vault-admin
    status` uses them too."""
    return {
        "idle_usdc": units_to_str(int(reads.idle_usdc), usdc_decimals),
        "margin_usd": usd_to_str(reads.margin_usd),
        **_core_usdc_fields(reads.core_usdc),
        **_target_fields(reads.targets),
        "btc_usd": usd_to_str(reads.usdc_per_ubtc),
        # The unhedged delta is the strategy's whole point, so it is always
        # there. Positive is spot ahead (net long), negative hedge ahead (net
        # short); "-0.00" is negative by at most half a cent, sign kept.
        "spot_ahead_usd": usd_to_str(reads.spot_ahead_usd),
        # Both legs at the top of the tick (stages 3-4), before either moved.
        "spot_ubtc": units_to_str(int(reads.held_ubtc), spot_decimals),
        "perp_short_btc": format_btc(reads.short_btc),
    }


def _core_usdc_fields(core_usdc: CoreSpotUsdc) -> dict[str, object]:
    """The vault's Core spot USDC under the tick event's names. Exact, as
    `idle_usdc`: to Core's wei precision (`weiDecimals`; USDC: 8)."""
    return {
        "core_usdc": decimal_to_str(core_usdc.total),
        # What a move to perp margin can take: `core_usdc` minus Core's hold.
        "core_usdc_free": decimal_to_str(core_usdc.free),
    }


def _target_fields(targets: CapitalTargets) -> dict[str, object]:
    """The margin rule's `D` and `M`, under the tick event's names. `S` is
    logged apart, as `spot_target_ubtc`: in the tick from the spot leg's
    step report (the target after the hold-back; None in a tick ended by
    its margin stage), in `status_fields` from the reads' `targets`."""
    return {
        "deployable_usd": usd_to_str(targets.deployable_usd),
        "margin_target_usd": usd_to_str(targets.margin_target_usd),
    }


def _refresh_fields(report: RefreshReport | None) -> dict[str, object]:
    # None: the tick sent no refresh.
    report = report or RefreshReport(tx=None, error=None, uncertain=False)
    return {
        # Set: the refresh failed; the next tick retries. Repeated: a real
        # problem (a missing role, or the NAV-jump breaker tripping).
        "refresh_error": report.error,
        # Three values, as `perp_uncertain`: true, the outcome is unknown;
        # false, a certain refusal; None, no error to qualify.
        "refresh_uncertain": report.uncertain if report.error is not None else None,
        **_tx_fields("refresh", report.tx),
    }


def _utc_time_or_none(seconds: int | None) -> str | None:
    return None if seconds is None else utc_time(seconds)


def skipped_tick_fields(report: SkippedTick) -> dict[str, object]:
    """The fields of the event a skipped tick logs: what is pending, and until
    when."""
    return pending_fields(report.pending)


def pending_fields(pending: CorePendingState) -> dict[str, object]:
    """The vault's last Core action, under the skipped-tick event's names;
    `vault-admin status` uses them too."""
    return {
        "action_class": action_class_name(pending),
        "action_nonce": pending.action_nonce,
        "pending_until": _utc_time_or_none(pending.pending_until),
        "timeout_at": _utc_time_or_none(pending.timeout_at),
        "core_l1_block": pending.current_l1_block,
    }


def action_class_name(pending: CorePendingState) -> str:
    """The action class's lowercase name (e.g. `transfer`), as the log and
    `vault-admin status` show it."""
    return pending.action_class.name.lower()


def check_signer_gas(ctx: Web3Context, logger: FilteringBoundLogger) -> None:
    """Warn if the alpha signer is short of HYPE for the batches ahead.

    Once, at startup, not per tick: the failure this catches is a wallet that
    was never topped up -- which would otherwise arrive as a transaction error
    mid-batch and read as a broken rebalance. The drain after startup is
    steady (a market-55 refresh every tick without an order, see `tick` stage
    10), so a pass here says nothing about how long the HYPE lasts. The Core
    side gets the equivalent check every tick instead, because margin can be
    drained by the market and not only by us.

    A property of the signing context rather than of the strategy, so it lives
    beside the tick rather than inside it."""
    signer = ctx.signer
    if signer is None:
        raise RuntimeError("Web3Context has no signer; the bot cannot send")
    balance = ctx.web3.eth.get_balance(signer)
    gas_price = max(int(ctx.web3.eth.gas_price), MIN_GAS_PRICE_WEI)
    batches = balance // (GAS_PER_BATCH * gas_price)
    fields = {
        "signer": signer,
        "balance_hype": units_to_str(balance, HYPE_DECIMALS),
        "batches_left": batches,
        "gas_price_gwei": f"{Decimal(gas_price).scaleb(-9):.3f}",
    }
    if batches < MIN_BATCHES_OF_GAS:
        logger.warning("signer gas low, top it up", **fields)
    else:
        logger.info("signer gas", **fields)


def spot_leg_from_config(ctx: Web3Context, config: AppConfig) -> SpotLeg:
    """The spot leg on the configured vault, wired as the vault itself is.

    The price oracle is read off the vault rather than configured: pointing
    the strategy at a different oracle than the one the vault prices its
    NAV with is a mistake no validation would catch."""
    vault = PlasmaVault(config.plasma_vault)
    price_manager = PriceOracleMiddlewareManager(
        vault.get_price_oracle_middleware_address().call(ctx)
    )
    return SpotLeg(
        vault=vault,
        ctx=ctx,
        price_manager=price_manager,
        guard=OnChainCapOnlyGuard(),
        config=config.spot,
    )


def core_venue_from_config(ctx: Web3Context, config: AppConfig) -> CoreVenueVault:
    """The configured vault's own Hyper Core account, ordering through the
    vault's `execute` signed by `ctx`.

    Network-bound: resolves the perp leg's coin on Core. Raises `ValueError`
    off HyperEVM mainnet and `CoreVenueError` when Core cannot be read (an
    unstubbed fork among others)."""
    return CoreVenueVault.from_vault(ctx, config.plasma_vault, [config.perp.coin])


class AlphaBot:
    """The strategy tick, wired over both legs.

    `start` runs the once-only checks; the scheduler then calls `do_fusion`
    every tick."""

    def __init__(
        self,
        spot: SpotLegProtocol,
        perp: PerpLeg,
        core: CoreAccountProtocol,
        config: AppConfig,
    ):
        self._spot = spot
        self._perp = perp
        self._core = core
        self._config = config
        self.logger = get_logger("AlphaBot")

    @classmethod
    def from_config(
        cls, ctx: Web3Context, venue: CoreVenueVault, config: AppConfig
    ) -> AlphaBot:
        """Build the spot leg from the vault's own wiring and the perp leg on
        `venue`, and assemble the bot; `venue` is also its Core account, so
        the pending-state check and the hedge read one account by
        construction."""
        return cls(
            spot=spot_leg_from_config(ctx, config),
            perp=PerpLeg(venue, config.perp),
            core=venue,
            config=config,
        )

    def start(self) -> None:
        """The once-only startup work, before the scheduler takes over.

        Checks the hedge is one the perp leg trades (a short on cross margin,
        or flat), then logs the short, the leverage the venue holds it at
        (None while flat) and the margin: 0 or below while the account is
        unfunded, which the ticks fund (stage 6)."""
        short_btc = self._perp.read_short_btc()
        margin_usd = self._perp.account_value()
        self.logger.info(
            "bot started",
            coin=self._config.perp.coin,
            short_btc=format_btc(short_btc),
            margin_usd=usd_to_str(margin_usd),
            leverage=self._perp.read_leverage(),
            account=self._config.perp.address,
            max_step_usd=usd_to_str(self._config.max_step_usd),
            tick_s=self._config.tick_seconds,
        )

    def tick(self) -> FullTick | MarginMoveTick | SkippedTick:
        """One convergent pass over the margin and both legs, in ten stages:

        1. stop here if the vault has a Core action pending;
        2. read the Core account: its margin and its spot USDC;
        3. read the hedge;
        4. read the vault -- idle USDC, spot position, price;
        5. compute the targets by the margin rule (`capital_targets`) and the
           unhedged delta; stages 2-5 make the tick's `TickReads`;
        6. move USDC towards the margin target (`margin_step`), at most one
           move; stop here if a move was sent or its outcome is unknown
           (`MarginMoveTick`); raise if no move is under way and the margin
           account is still unfunded;
        7. hold a spot increase back if stage 6's move was refused or the
           hedge is too far behind;
        8. step the spot leg toward it;
        9. re-read the spot position and step the perp leg at it;
        10. refresh market 55, unless stage 9 sent an order or cannot tell
            whether it did (an uncertain send).

        Stages 6, 8 and 9 each get a *target*, and decide whether it warrants
        a move or a trade and act, in one call -- there is no separate
        "should we?" anywhere, which is what keeps the loop convergent.
        Nothing is remembered between ticks: stage 9 reads the position back
        rather than assuming stage 8's estimate is what landed."""
        # Stage 1. Stop here if the vault has a Core action pending: until it
        # settles, the vault's `execute` reverts for every caller. The order
        # rate limit (one order per Core L1 block) is not checked: a tick
        # sends at most one order, and the next tick's lands in a later L1
        # block. A collision (a restart within one L1 block) reverts, shows
        # as `perp_error`, and the next tick retries.
        pending = self._core.pending_state()
        if pending.is_action_pending:
            return SkippedTick(pending=pending)

        # Stage 2. Read the Core account: its margin, signed, and its USDC on
        # Core spot, deposited to Core but not yet margin. A margin of 0 or
        # below is an unfunded account, which stage 6 funds or stops at.
        # Either read failing raises, as stage 1's does: nothing has been sent
        # yet, and a failed read here is almost always the RPC or Core
        # failing, which stage 3's reads go through too.
        margin_usd = self._perp.account_value()
        core_usdc = self._core.core_usdc()

        # Stage 3. Read the hedge.
        short_btc = self._perp.read_short_btc()

        # Stage 4. Read the vault -- idle USDC, spot position, price.
        idle_usdc = self._spot.read_idle_usdc()
        held_ubtc = self._spot.read_position_ubtc()
        usdc_per_ubtc = self._spot.usdc_per_ubtc()

        # Stage 5. Compute the targets by the margin rule, from the reads of
        # stages 2 and 4, and the unhedged delta, from those of stages 3 and 4.
        reads = tick_reads(
            idle_usdc=idle_usdc,
            held_ubtc=held_ubtc,
            usdc_per_ubtc=usdc_per_ubtc,
            margin_usd=margin_usd,
            core_usdc=core_usdc,
            short_btc=short_btc,
            usdc_decimals=self._config.spot.usdc_decimals,
            ubtc_decimals=self._config.spot.ubtc_decimals,
        )
        target = reads.targets.spot_target_ubtc

        # Stage 6. Move USDC towards the margin target, before the spot leg:
        # an order that grows the short needs the margin first. One move per
        # tick. A sent move makes a Core action pending, and until it
        # settles the vault's `execute` reverts for every caller, so the
        # tick ends here; so does a move whose outcome is unknown, which may
        # still land. The next ticks skip at stage 1 until it settles, the
        # hedge included. On a funded account a refused move is reported,
        # and the tick goes on: a move refused every tick must not freeze the
        # legs. Stage 7 holds spot increases back meanwhile.
        idle_usd = Fraction(int(idle_usdc), 10**self._config.spot.usdc_decimals)
        margin = self._move_margin(
            margin_step(
                reads.targets.margin_target_usd,
                reads.margin_usd,
                reads.core_usdc.free,
                idle_usd,
                self._config.min_trade_usd,
            )
        )
        if margin.may_be_pending:
            return MarginMoveTick(reads=reads, margin=margin)
        # No move is under way, so the margin is what the legs trade on. On
        # an unfunded account an order fails on Core a block later, where
        # nothing on HyperEVM reports it: stop here instead. The check runs
        # every tick, so it also catches an account drained mid-run. The
        # raise ends the tick before `do_fusion` logs it, so the reads and
        # the margin stage (a refused move's error) are logged here.
        if not is_funded(reads.margin_usd):
            self.logger.error(
                "tick stopped: unfunded Core account",
                **margin_step_fields(
                    reads,
                    margin,
                    None,
                    self._config.spot.ubtc_decimals,
                    self._config.spot.usdc_decimals,
                ),
            )
            raise CoreVenueError(
                unfunded_message(
                    reads,
                    margin,
                    self._config.min_trade_usd,
                    self._config.spot.ubtc_decimals,
                )
            )

        # Stage 7. Hold a spot increase back if stage 6's move was refused or
        # the hedge is too far behind.
        #
        # The delta is signed, and the sign matters: positive means the spot
        # leg is ahead of the hedge -- net long, the exposure this guard exists
        # for. Negative means the hedge is ahead, where growing spot *closes*
        # the gap rather than widening it, so holding the spot back would block
        # the very trade that fixes it.
        #
        # Three conditions answering different questions, tested in this
        # order. The first is a direction test only: decreases always pass,
        # because selling spot can only move the delta downward and so can
        # never widen the gap this guard is about. It can carry the delta
        # past zero into net short -- a withdrawal shrinks the target while
        # the hedge is still whole -- which the perp leg closes on the same
        # tick at stage 9. The second: a refused margin move holds the spot
        # leg back. The move had a shortfall of at least the floor to close,
        # and while it stays, a spot increase would grow the short against a
        # margin that cannot grow. The third: a hedge that trails by a gap
        # the perp leg would trade holds it back too, so spot cannot outgrow
        # the hedge: max_step_usd bounds one tick, never the running total.
        # The perp leg answers by its own sizing (the mark, the lot grid, its
        # dust floor); a gap it leaves alone is the resting state, and
        # waiting for it would hold spot back for good. A hold that tolerated
        # a gap up to max_step_usd would let the delta park just under a
        # large cap while the spot leg kept buying. When both of the last
        # two apply, the refused move is the reason given: it points the
        # operator at `margin_error`, which needs action, while a lagging
        # hedge usually clears on the next tick.
        #
        # The target is held at the current position rather than the call
        # skipped, which keeps the leg convergent: it is asked for a real
        # target and truthfully reports nothing to do.
        spot_held_by: SpotHeldBy
        if int(target) <= int(held_ubtc):
            spot_held_by = None
        elif margin.error is not None:
            spot_held_by = "margin_refused"
        elif reads.spot_ahead_btc > 0 and self._perp.would_trade(reads.spot_ahead_btc):
            spot_held_by = "hedge_lag"
        else:
            spot_held_by = None
        spot_target = target if spot_held_by is None else held_ubtc

        # Stage 8. Step the spot leg toward it.
        spot = self._spot.step_towards(spot_target, self._config.max_step_usd)

        # Stage 9. Re-read the spot position and step the perp leg at it.
        # Hedge the spot the vault actually holds, not the one asked for.
        # The swap either lands whole or reverts, so this is not about partial
        # execution: the step size is a price *estimate*, and fees and impact
        # make the UBTC received differ from it. That difference is precisely
        # the unhedged delta this leg exists to remove. Re-reading also means a
        # swap that landed just before a crash is hedged on the next start,
        # since the position is read rather than remembered.
        realized_ubtc = self._spot.read_position_ubtc()
        perp = self._perp.step_towards(
            ubtc_to_btc(realized_ubtc, self._config.spot.ubtc_decimals),
            self._config.max_step_usd,
        )

        # Stage 10. Refresh market 55 unless stage 9's order already did, so
        # its stored value keeps up with the hedge's uPnL (the NAV-jump
        # breaker compares against it). A swap's `execute` does not refresh
        # it. Runs with no order and after a refused one; not after an
        # uncertain one, which may still be unmined: the SDK takes the nonce
        # at "latest", so the refresh would replace the order or be rejected.
        # The next tick refreshes then. A failed refresh is reported
        # (`RefreshReport`).
        refresh = self._refresh() if perp.sent is None and not perp.uncertain else None

        return FullTick(
            reads=reads,
            margin=margin,
            spot_held_by=spot_held_by,
            spot=spot,
            perp=perp,
            refresh=refresh,
        )

    def _move_margin(self, step: MarginStep) -> MarginStepReport:
        """Send `step`'s move, if any, and report its outcome. A refusal or
        an unknown outcome of the write is reported, as `_refresh` does;
        anything else raises."""
        if step.direction == "none":
            return MarginStepReport(step=step, sent=None, error=None, uncertain=False)
        decimals = self._config.spot.usdc_decimals
        try:
            if step.direction == "to_core":
                transfer = self._core.transfer_to_core(_usdc_units(step.usd, decimals))
                sent = SentMove(
                    usd=Decimal(int(transfer.usdc)).scaleb(-decimals), tx=transfer.tx
                )
            else:
                # The margin fuse moves the exact amount or reverts.
                sent = SentMove(usd=step.usd, tx=self._core.transfer_to_perp(step.usd))
        except CoreVenueError as exc:
            return MarginStepReport(
                step=step,
                sent=None,
                error=str(exc),
                uncertain=isinstance(exc, CoreVenueUncertainError),
            )
        return MarginStepReport(step=step, sent=sent, error=None, uncertain=False)

    def _refresh(self) -> RefreshReport:
        try:
            tx = self._core.refresh_core_market()
        except CoreVenueError as exc:
            return RefreshReport(
                tx=None,
                error=str(exc),
                uncertain=isinstance(exc, CoreVenueUncertainError),
            )
        return RefreshReport(tx=tx, error=None, uncertain=False)

    def do_fusion(self) -> None:
        """One tick, as the scheduler calls it.

        Nothing is caught here on purpose: a raising tick should stop the
        process and let the container's restart policy bring it back, rather
        than have this loop invent a recovery it has not been designed for.
        A failed margin move, the perp leg's rejections and a failed refresh
        do not raise -- they arrive as `error` on the report and are logged in
        the event below -- except on an unfunded Core account: there `tick`
        logs `tick stopped: unfunded Core account` and raises. A tick ended by
        its margin stage logs the same `tick` event, its leg and refresh fields
        None. A skipped tick logs an event of its own, so a filter on `tick`
        sees only ticks that ran."""
        report = self.tick()
        if isinstance(report, SkippedTick):
            self.logger.info(
                "tick skipped: Core action pending", **skipped_tick_fields(report)
            )
            return
        self.logger.info(
            "tick",
            **tick_fields(
                report,
                spot_decimals=self._config.spot.ubtc_decimals,
                usdc_decimals=self._config.spot.usdc_decimals,
            ),
        )
