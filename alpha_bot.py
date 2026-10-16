"""The delta-neutral strategy tick.

One tick: read the world, aim the spot leg at `SPOT_SHARE` of the vault's
deployable capital, let it take at most one bounded step, hedge the spot the
vault actually ended up holding, and narrate what happened. Nothing here
remembers anything between ticks -- both legs re-read their venue every call,
so a missed, duplicated or half-applied step is corrected by the next tick
rather than by recovery logic. The one rule that spans ticks is enforced the
same way, by reading rather than remembering: the spot leg is not allowed to
get more than one step ahead of the hedge.

Half the capital, not all of it: the spot leg's USD counterpart is the margin
already sitting on Hyper Core behind the hedge, and moving money from the vault
to Core is not something this service does yet. Targeting half makes the split
a fixed point -- as spot grows, idle shrinks, and the target settles where the
two are equal -- so a deposit raises the target and gets deployed over the
following ticks without anything having to track that it arrived.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Protocol

from ipor_fusion import Amount, PlasmaVault, PriceOracleMiddlewareManager, Web3Context

from config import AppConfig
from logging_config import LoggingConfig
from perp_leg import PerpLeg, PerpStepReport
from spot_leg import OnChainCapOnlyGuard, SpotLeg, StepReport

# Share of deployable capital held as spot UBTC. The rest stays idle as the
# accounting counterpart of the perp margin pre-funded on Hyper Core.
SPOT_SHARE = Fraction(1, 2)

# Gas headroom warning. One swapper batch costs ~1.6M gas, measured on the
# fork; warn while there is still time to top up rather than at zero, because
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


@dataclass(frozen=True)
class TickReport:
    """What one tick saw and what each leg did with it.

    Built so `format_tick` is a pure function of it: the narrated line is the
    demo's user interface and the only place a perp rejection ever surfaces,
    so it is worth being able to test without a chain."""

    idle_usdc: Amount
    held_ubtc: Amount
    target_ubtc: Amount
    usdc_per_ubtc: Fraction
    margin_usd: Decimal
    # Unhedged delta at the top of the tick, before either leg moved: the
    # number a delta-neutral strategy exists to keep near zero, so it goes in
    # the line whether or not it bound anything. Signed -- positive is the spot
    # leg ahead of the hedge (net long), negative the hedge ahead (net short).
    # Those are different risks, and the sign is what tells them apart.
    spot_ahead_usd: Fraction
    # True when that delta held the spot leg back from increasing this tick.
    is_spot_held_back: bool
    spot: StepReport
    perp: PerpStepReport


def target_ubtc(
    idle_usdc: Amount,
    held_ubtc: Amount,
    usdc_per_ubtc: Fraction,
    spot_share: Fraction,
    usdc_decimals: int,
    ubtc_decimals: int,
) -> Amount:
    """Where the spot leg should be: `spot_share` of the deployable capital.

    Deployable is idle USDC plus what the spot position is already worth, so
    the target is a fixed point rather than a ratchet: buying moves value from
    one side of the sum to the other and leaves the total alone, and only a
    deposit or a price move shifts it.

    Taking the share as a parameter keeps this a function of its inputs alone
    and puts the choice of share at the call site, so when the share comes to
    be computed per deployment only the caller changes.

    Exact rationals throughout, and floored at the end -- the result feeds a
    swap size, where a float's rounding would show up as a step that misses
    its own trade floor by a satoshi."""
    idle_usd = Fraction(int(idle_usdc), 10**usdc_decimals)
    held_usd = Fraction(int(held_ubtc), 10**ubtc_decimals) * usdc_per_ubtc
    wanted_usd = (idle_usd + held_usd) * spot_share
    return Amount(int(wanted_usd / usdc_per_ubtc * 10**ubtc_decimals))


def format_usd(value: Fraction | Decimal | float) -> str:
    return f"${float(value):,.2f}"


def format_btc_raw(raw: int, decimals: int) -> str:
    # 8 dp throughout, so a dust residual is visible rather than rounded away.
    return f"{Decimal(raw).scaleb(-decimals):.8f}"


def format_btc(value: Decimal) -> str:
    return f"{value:.8f}"


def _short_hash(tx_hash: str) -> str:
    """Abbreviate a transaction hash to something pasteable into an explorer.

    `HexBytes.hex()` yields 64 bare hex characters, so the `0x` is added here.
    The length guard is unreachable with a real receipt; it keeps the helper
    from rendering a short string as a misleading `0xabc..xabc`, where the two
    slices overlap."""
    body = tx_hash if tx_hash.startswith("0x") else f"0x{tx_hash}"
    return body if len(body) <= 18 else f"{body[:10]}..{body[-4:]}"


def _format_spot(report: StepReport, usdc_per_ubtc: Fraction, decimals: int) -> str:
    held = format_btc_raw(int(report.position_ubtc_before), decimals)
    target = format_btc_raw(int(report.target_ubtc), decimals)
    head = f"SPOT {held} -> {target}"
    if report.direction == "none":
        reason = report.clamped_by or "at target"
        return f"{head}: no trade ({reason})"
    step_usd = Fraction(int(report.step_ubtc), 10**decimals) * usdc_per_ubtc
    capped = " capped" if report.clamped_by else ""
    tx = _short_hash(report.tx_hash) if report.tx_hash else "no tx"
    return (
        f"{head}: {report.direction}{capped} "
        f"{format_btc_raw(int(report.step_ubtc), decimals)} ({format_usd(step_usd)}) tx {tx}"
    )


def _format_perp(report: PerpStepReport) -> str:
    head = (
        f"PERP {format_btc(report.short_btc_before)} -> {format_btc(report.target_btc)}"
    )
    if report.error is not None:
        # Never silently dropped. The leg reports a rejected order rather than
        # raising, so a failed send costs one tick instead of the whole run;
        # the price of that choice is that the report of a tick that was
        # refused looks exactly like the report of a tick with nothing to do.
        # Printing the error is what separates them, and a repeated one is a
        # real failure rather than a quiet market.
        kind = "FAILED (UNCERTAIN, may have applied)" if report.uncertain else "FAILED"
        return f"{head}: {report.direction} {format_btc(report.step_btc)} {kind}: {report.error}"
    if report.direction == "none":
        reason = report.clamped_by or "at target"
        return f"{head}: no trade ({reason})"
    capped = " capped" if report.clamped_by else ""
    body = f"{head}: {report.direction}{capped} {format_btc(report.step_btc)}"
    if report.fill is None:
        return f"{body}, no fill reported"
    if report.fill.size == 0:
        # An IOC whose limit landed inside the spread crosses nothing and comes
        # back as an empty fill with every other field looking like a trade.
        # Repeated, that is a silent livelock, and the fill size is the only
        # tell -- hence printing it even though the step already appears above.
        return f"{body}, filled 0 (no cross)"
    return f"{body}, filled {format_btc(report.fill.size)} @ {format_usd(report.fill.avg_px)}"


def format_tick(report: TickReport, spot_decimals: int, usdc_decimals: int) -> str:
    """The one narrated line a tick emits. This is the demo's readout."""
    idle = Fraction(int(report.idle_usdc), 10**usdc_decimals)
    # The unhedged delta is the strategy's whole point, so it is always shown.
    # The sign is spelled out rather than printed as a minus: "spot ahead" and
    # "hedge ahead" are the two risks, and a reader should not have to remember
    # which way the subtraction ran. A repeated SPOT HELD is a hedge venue that
    # needs looking at.
    delta = f"delta {format_usd(abs(report.spot_ahead_usd))}"
    if report.spot_ahead_usd > 0:
        delta += " spot ahead"
    elif report.spot_ahead_usd < 0:
        delta += " hedge ahead"
    if report.is_spot_held_back:
        delta += " -- SPOT HELD"
    return (
        f"idle {format_usd(idle)} | margin {format_usd(report.margin_usd)} | "
        f"BTC {format_usd(report.usdc_per_ubtc)} | {delta} | "
        f"{_format_spot(report.spot, report.usdc_per_ubtc, spot_decimals)} | "
        f"{_format_perp(report.perp)}"
    )


def check_signer_gas(ctx: Web3Context, logger: logging.Logger) -> None:
    """Warn if the alpha signer is short of HYPE for the batches ahead.

    Once, at startup, not per tick: gas drains slowly and predictably, and the
    failure this catches is a wallet that was never topped up -- which would
    otherwise arrive as a transaction error mid-batch and read as a broken
    rebalance. The Core side gets the equivalent check every tick instead,
    because margin can be drained by the market and not only by us.

    A property of the signing context rather than of the strategy, so it lives
    beside the tick rather than inside it."""
    signer = ctx.signer
    if signer is None:
        raise RuntimeError("Web3Context has no signer; the bot cannot send")
    balance = ctx.web3.eth.get_balance(signer)
    gas_price = max(int(ctx.web3.eth.gas_price), MIN_GAS_PRICE_WEI)
    batches = balance // (GAS_PER_BATCH * gas_price)
    message = (
        f"alpha signer {signer} holds "
        f"{Decimal(balance).scaleb(-HYPE_DECIMALS):.6f} HYPE, about {batches} "
        f"rebalance batches at {Decimal(gas_price).scaleb(-9):.3f} gwei"
    )
    if batches < MIN_BATCHES_OF_GAS:
        logger.warning(f"{message} -- top it up before it runs dry")
    else:
        logger.info(message)


def spot_leg_from_config(ctx: Web3Context, config: AppConfig) -> SpotLeg:
    """The spot leg on the configured vault, wired as the vault itself is.

    The price oracle is read off the vault rather than configured: pointing
    the strategy at a different oracle than the one the vault prices its
    NAV with is a mistake no validation would catch."""
    vault = PlasmaVault(ctx, config.plasma_vault)
    price_manager = PriceOracleMiddlewareManager(
        ctx, vault.get_price_oracle_middleware_address().call()
    )
    return SpotLeg(
        vault=vault,
        ctx=ctx,
        price_manager=price_manager,
        guard=OnChainCapOnlyGuard(),
        config=config.spot,
    )


class AlphaBot:
    """The strategy tick, wired over both legs.

    `start` runs the once-only checks; the scheduler then calls `do_fusion`
    every tick."""

    def __init__(self, spot: SpotLegProtocol, perp: PerpLeg, config: AppConfig):
        self._spot = spot
        self._perp = perp
        self._config = config
        self.logger = LoggingConfig.get_logger("AlphaBot")

    @classmethod
    def from_config(
        cls, ctx: Web3Context, venue_perp: PerpLeg, config: AppConfig
    ) -> AlphaBot:
        """Build the spot leg from the vault's own wiring and assemble the bot."""
        return cls(
            spot=spot_leg_from_config(ctx, config), perp=venue_perp, config=config
        )

    def start(self) -> None:
        """The once-only startup work, before the scheduler takes over."""
        self._perp.apply_leverage()
        self.logger.info(
            f"hedging {self._config.perp.coin} at {self._config.perp.leverage}x for "
            f"{self._config.perp.address}, steps capped at "
            f"{format_usd(self._config.max_step_usd)}, tick {self._config.tick_seconds}s"
        )

    def _ubtc_to_btc(self, ubtc: Amount) -> Decimal:
        """UBTC is wrapped BTC 1:1, so the spot quantity *is* the hedge size."""
        return Decimal(int(ubtc)).scaleb(-self._config.spot.ubtc_decimals)

    def tick(self) -> TickReport:
        """One convergent pass over both legs.

        1. assert the Core margin account is funded;
        2. read the hedge;
        3. read the vault -- idle USDC, spot position, price;
        4. compute the spot target, `SPOT_SHARE` of deployable capital;
        5. hold that target back if the hedge is too far behind;
        6. step the spot leg toward it;
        7. re-read the spot position and step the perp leg at it.

        Steps 6 and 7 hand each leg a *target*, and the leg decides whether
        that warrants a trade and acts, in one call -- there is no separate
        "should we?" anywhere, which is what keeps the loop convergent.
        Nothing is remembered between ticks: step 7 reads the position back
        rather than assuming step 6's estimate is what landed."""
        # Step 1. Assert the Core margin account is funded. Every tick, not
        # only at startup: the same read that catches a wrong or never-funded
        # account also catches it being drained mid-run.
        margin_usd = self._perp.require_funded()

        # Step 2. Read the hedge.
        short_btc = self._perp.read_short_btc()

        # Step 3. Read the vault -- idle USDC, spot position, price.
        idle_usdc = self._spot.read_idle_usdc()
        held_ubtc = self._spot.read_position_ubtc()
        usdc_per_ubtc = self._spot.usdc_per_ubtc()

        # Step 4. Compute the spot target, SPOT_SHARE of deployable capital.
        target = target_ubtc(
            idle_usdc,
            held_ubtc,
            usdc_per_ubtc,
            SPOT_SHARE,
            usdc_decimals=self._config.spot.usdc_decimals,
            ubtc_decimals=self._config.spot.ubtc_decimals,
        )

        # Step 5. Hold that target back if the hedge is too far behind.
        #
        # Signed, and the sign matters: positive means the spot leg is ahead of
        # the hedge -- net long, the exposure this guard exists for. Negative
        # means the hedge is ahead, where growing spot *closes* the gap rather
        # than widening it, so holding the spot back would block the very trade
        # that fixes it.
        spot_ahead_usd = (
            Fraction(int(held_ubtc), 10**self._config.spot.ubtc_decimals)
            - Fraction(short_btc)
        ) * usdc_per_ubtc

        # Two conditions answering different questions. The first holds the
        # spot leg back while the hedge trails by more than the perp leg will
        # trade, so spot cannot outgrow the hedge: max_step_usd bounds one
        # tick, never the running total. The second is a direction test only:
        # decreases always pass, because selling spot can only move the delta
        # downward and so can never widen the gap this guard is about. It can
        # carry the delta past zero into net short -- a withdrawal shrinks the
        # target while the hedge is still whole -- which the perp leg closes on
        # the same tick at step 7.
        #
        # The target is held at the current position rather than the call
        # skipped, which keeps the leg convergent: it is asked for a real
        # target and truthfully reports nothing to do.
        spot_target = target
        is_spot_held_back = spot_ahead_usd > Fraction(
            self._config.max_hedge_lag_usd
        ) and int(target) > int(held_ubtc)
        if is_spot_held_back:
            spot_target = held_ubtc

        # Step 6. Step the spot leg toward it.
        spot = self._spot.step_towards(spot_target, self._config.max_step_usd)

        # Step 7. Re-read the spot position and step the perp leg at it.
        # Hedge the spot the vault actually holds, not the one asked for.
        # The swap either lands whole or reverts, so this is not about partial
        # execution: the step size is a price *estimate*, and fees and impact
        # make the UBTC received differ from it. That difference is precisely
        # the unhedged delta this leg exists to remove. Re-reading also means a
        # swap that landed just before a crash is hedged on the next start,
        # since the position is read rather than remembered.
        realized_ubtc = self._spot.read_position_ubtc()
        perp = self._perp.step_towards(
            self._ubtc_to_btc(realized_ubtc), self._config.max_step_usd
        )

        return TickReport(
            idle_usdc=idle_usdc,
            held_ubtc=held_ubtc,
            target_ubtc=target,
            usdc_per_ubtc=usdc_per_ubtc,
            margin_usd=margin_usd,
            spot_ahead_usd=spot_ahead_usd,
            is_spot_held_back=is_spot_held_back,
            spot=spot,
            perp=perp,
        )

    def do_fusion(self) -> None:
        """One tick, as the scheduler calls it.

        Nothing is caught here on purpose: a raising tick should stop the
        process and let the container's restart policy bring it back, rather
        than have this loop invent a recovery it has not been designed for.
        The perp leg's own rejections do not raise -- they arrive as `error` on
        the report and are printed in the line below."""
        self.logger.info(
            format_tick(
                self.tick(),
                spot_decimals=self._config.spot.ubtc_decimals,
                usdc_decimals=self._config.spot.usdc_decimals,
            )
        )
