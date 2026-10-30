"""Convergent spot-leg module.

`SpotLeg.step_towards(target)` reads the vault's current UBTC position from
chain and executes **at most one bounded step** towards `target_ubtc`,
returning a report. It is not one-shot entry/reduce: callers (the strategy tick
loop) call it repeatedly until converged. Every call re-reads the world, so a
missed, stale or duplicated call is corrected on the next tick rather than
needing crash-recovery logic here.

The vault holds its UBTC unlent, so the UBTC token balance IS the spot
position.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from typing import Literal, Protocol

from eth_typing import ChecksumAddress
from ipor_fusion import (
    ERC20,
    Amount,
    FuseAddress,
    PlasmaVault,
    Price,
    PriceOracleMiddlewareManager,
    UniversalTokenSwapperAbi,
    UniversalTokenSwapperFuse,
    Web3Context,
)

from delta_neutral_alpha import dex
from delta_neutral_alpha.sent_tx import SentTx

# Router deadline buffer: generous enough for a batch to land, not derived from
# any tick cadence. Revisit once the strategy loop defines its tick period --
# with min_amount_out currently 0, this is the batch's only time bound.
DEADLINE_BUFFER_SECONDS = 1200


class SlippageGuard(Protocol):
    """The off-chain minimum-output floor for a swap, injected into `SpotLeg`.

    `min_out` returns the least `token_out` a swap of `amount_in` `token_in` may
    yield before it should revert. `urgency` (0 = none) lets an implementation
    widen the floor when leaving the position unhedged costs more than the extra
    slippage."""

    def min_out(
        self,
        token_in: ChecksumAddress,
        token_out: ChecksumAddress,
        amount_in: Amount,
        urgency: float,
    ) -> Amount: ...


class OnChainCapOnlyGuard:
    """Stub guard: no off-chain floor is derived yet, so this returns 0 and the
    vault's on-chain 1% value cap (market-1202 Slippage substrate,
    hyperevm.SLIPPAGE_WAD) is the only active floor."""

    def min_out(
        self,
        token_in: ChecksumAddress,
        token_out: ChecksumAddress,
        amount_in: Amount,
        urgency: float,
    ) -> Amount:
        return Amount(0)


def _check_path_endpoints(
    name: str, path: bytes, first: ChecksumAddress, last: ChecksumAddress
) -> None:
    """A mis-wired route (a swapped, mistyped or truncated path) otherwise only
    surfaces as an opaque revert deep in the router; catch it at construction."""
    # Uniswap V3 path: token(20) | fee(3) | token(20) | ... = 20 + 23*hops bytes.
    if len(path) < 43 or (len(path) - 20) % 23 != 0:
        raise ValueError(f"{name} is not a valid V3 path: {len(path)} bytes")
    want_first, want_last = bytes.fromhex(first[2:]), bytes.fromhex(last[2:])
    if path[:20] != want_first or path[-20:] != want_last:
        raise ValueError(
            f"{name} endpoints {path[:20].hex()}..{path[-20:].hex()} do not match "
            f"its tokens {want_first.hex()}..{want_last.hex()}"
        )


@dataclass(frozen=True)
class SpotLegConfig:
    """Addresses, decimals, routes and dust floor a `SpotLeg` trades with.

    Validated at construction (`__post_init__`): the paths must be well-formed
    V3 routes whose endpoints match `usdc`/`ubtc`, and `min_trade_usd` must be
    positive and finite."""

    usdc: ChecksumAddress
    ubtc: ChecksumAddress
    usdc_decimals: int
    ubtc_decimals: int
    swapper_fuse: FuseAddress
    router: ChecksumAddress
    # route both directions; path bytes carry the WHYPE hub + fee tiers
    increase_path: bytes  # USDC -> WHYPE -> UBTC (dex.encode_path at construction)
    decrease_path: bytes  # UBTC -> WHYPE -> USDC
    # below this USD notional, step_towards self-terminates (direction="none")
    # instead of sending a dust trade
    min_trade_usd: float

    def __post_init__(self) -> None:
        if not math.isfinite(self.min_trade_usd) or self.min_trade_usd <= 0:
            # A non-positive floor disables the dust check, reintroducing the
            # increase-livelock it exists to prevent; an infinite one never trades.
            raise ValueError(
                f"min_trade_usd must be a positive finite number; got "
                f"{self.min_trade_usd}"
            )
        _check_path_endpoints("increase_path", self.increase_path, self.usdc, self.ubtc)
        _check_path_endpoints("decrease_path", self.decrease_path, self.ubtc, self.usdc)


# Which way a step moved the UBTC holding; "none" is no swap.
Direction = Literal["increase", "decrease", "none"]


@dataclass(frozen=True)
class StepReport:
    """The outcome of one `step_towards` call.

    `direction == "none"` means no swap was sent and `tx` is None (at target,
    within the dust floor, or a clamp starved the step); otherwise a swap
    landed and `tx` is set. `clamped_by` says what, if anything, limited the
    step below the full gap (see its field comment)."""

    target_ubtc: Amount
    position_ubtc_before: Amount  # BTC qty read from chain
    gap_ubtc_before: int  # signed: target - position
    direction: Direction
    step_ubtc: Amount  # requested step (estimate for increase, exact for decrease)
    amount_in: Amount  # token units sent to the swap (0 if none)
    min_amount_out: Amount  # what the guard required
    # what limited the step below the full gap; None if nothing did. On a trade:
    # None = took the full gap. On a no-trade: None = already at target;
    # "dust" = within min_trade_usd of it; "max_step"/"usdc_available" = a clamp
    # starved the step below the dust floor.
    clamped_by: Literal["max_step", "usdc_available", "dust"] | None
    tx: SentTx | None  # None when no batch was sent

    def __post_init__(self) -> None:
        # A trade with no transaction, or a transaction with no trade, would
        # log as the other: the tick event reads the direction and the hash.
        if (self.tx is None) != (self.direction == "none"):
            raise ValueError(
                f"StepReport direction {self.direction!r} with tx {self.tx!r}: "
                f"a swap is sent exactly when the direction is not 'none'"
            )


def _price_ratio(numerator: Price, denominator: Price) -> Fraction:
    """USD value of one whole `numerator` unit per one whole `denominator`
    unit (e.g. USDC-per-UBTC when numerator=UBTC price, denominator=USDC
    price). Ratio-sensitive only, never treated as an absolute USD figure."""
    return Fraction(numerator.amount, 10**numerator.decimals) / Fraction(
        denominator.amount, 10**denominator.decimals
    )


def _no_trade(
    target_ubtc: Amount,
    position: Amount,
    gap: int,
    clamped_by: Literal["max_step", "usdc_available", "dust"] | None,
) -> StepReport:
    # Terminal for the tick, not an error: the module never over-trades.
    # The caller's band / liveness logic decides what "close enough" means.
    return StepReport(
        target_ubtc=target_ubtc,
        position_ubtc_before=position,
        gap_ubtc_before=gap,
        direction="none",
        step_ubtc=Amount(0),
        amount_in=Amount(0),
        min_amount_out=Amount(0),
        clamped_by=clamped_by,
        tx=None,
    )


def _notional_usd(q: int, usdc_per_ubtc: Fraction, ubtc_decimals: int) -> Fraction:
    """USD notional of a UBTC quantity `q` (raw base units). USDC is the unit
    of account (~$1), so this is directly comparable to `min_trade_usd`."""
    return Fraction(q, 10**ubtc_decimals) * usdc_per_ubtc


class SpotLeg:
    """Drives the vault's spot UBTC position toward a target by bounded steps.

    Construct once with the vault, its price manager, a slippage guard and a
    config; call `step_towards` each tick until converged."""

    def __init__(
        self,
        vault: PlasmaVault,
        ctx: Web3Context,
        price_manager: PriceOracleMiddlewareManager,
        guard: SlippageGuard,
        config: SpotLegConfig,
    ):
        self._vault = vault
        self._ctx = ctx
        self._price_manager = price_manager
        self._guard = guard
        self._config = config
        self._usdc = ERC20(config.usdc)
        self._ubtc = ERC20(config.ubtc)
        # EXECUTOR() is immutable per fuse deployment; cache after first read.
        self._executor: ChecksumAddress | None = None

    def read_position_ubtc(self) -> Amount:
        """The vault's current UBTC balance -- its spot position (UBTC is held
        unlent, so the token balance IS the position)."""
        return self._ubtc.balance_of(self._vault.address).call(self._ctx)

    def read_idle_usdc(self) -> Amount:
        """The vault's undeployed USDC -- what an increase has to spend."""
        return self._usdc.balance_of(self._vault.address).call(self._ctx)

    def usdc_per_ubtc(self) -> Fraction:
        """USDC per whole UBTC, from the vault's own price oracle.

        Public because the strategy loop sizes its target in USD and must do so
        against the same feed this leg trades on: a second oracle wired
        separately would let the target and the step disagree about the price,
        which reads as a leg that never converges."""
        price_ubtc = self._price_manager.get_asset_price(self._config.ubtc).call(
            self._ctx
        )
        price_usdc = self._price_manager.get_asset_price(self._config.usdc).call(
            self._ctx
        )
        ratio = _price_ratio(price_ubtc, price_usdc)
        if ratio <= 0:
            # The on-chain oracle reverts on a non-positive price, so this is
            # unreachable; keep it as a fail-closed guard, since a zero here
            # divides in the caller's target arithmetic rather than raising
            # anywhere near the feed that caused it.
            raise ValueError(f"usdc_per_ubtc is {ratio}; the price feed is broken")
        return ratio

    def _executor_address(self) -> ChecksumAddress:
        if self._executor is None:
            self._executor = dex.read_executor(self._ctx, self._config.swapper_fuse)
        return self._executor

    def _deadline(self) -> int:
        timestamp = self._ctx.web3.eth.get_block("latest").get("timestamp")
        if timestamp is None:
            raise RuntimeError("node returned a block without a timestamp")
        return int(timestamp) + DEADLINE_BUFFER_SECONDS

    def step_towards(
        self, target_ubtc: Amount, max_step_usd: Decimal | float | None = None
    ) -> StepReport:
        """Take at most one bounded swap toward holding `target_ubtc` UBTC.

        Swaps USDC->UBTC to increase or UBTC->USDC to decrease, capped at
        `max_step_usd` of the gap (None = the whole gap). Sends nothing when
        already within the dust floor.

        The tick loop calls this every tick and never stops calling it:
        `direction == "none"` means "nothing to do at this target, at this
        price", not "converged, we are done". The target, the position and the
        price all move between ticks, so a tick that swapped nothing says
        nothing about the next one.

        `Decimal` is accepted alongside `float` so the controller can hold one
        cap and pass it to both legs: the perp leg's is `Decimal`, money being
        exact at the Hyper Core boundary. Everything below goes through
        `Fraction`, which takes either without loss."""
        # isfinite() first: a NaN Decimal raises InvalidOperation on the
        # comparison rather than answering it, and an infinite cap answers False
        # and then clamps nothing -- the whole gap would go out as one swap while
        # the operator believed it was bounded. math.isfinite takes Decimal and
        # float alike, which this argument accepts both of. A cap *below*
        # min_trade_usd is not rejected: it clamps to dust and reports
        # clamped_by="max_step", which names the knob to change.
        if max_step_usd is not None and (
            not math.isfinite(max_step_usd) or max_step_usd <= 0
        ):
            raise ValueError(
                "max_step_usd must be positive and finite, or None for "
                f"unlimited; got {max_step_usd}"
            )
        if int(target_ubtc) < 0:
            raise ValueError(f"target_ubtc must be non-negative; got {target_ubtc}")

        position = self.read_position_ubtc()
        gap = int(target_ubtc) - int(position)

        if gap == 0:
            # exactly at target -- nothing clamped, nothing to do
            return _no_trade(target_ubtc, position, gap, clamped_by=None)

        price_ubtc = self._price_manager.get_asset_price(self._config.ubtc).call(
            self._ctx
        )
        price_usdc = self._price_manager.get_asset_price(self._config.usdc).call(
            self._ctx
        )
        # A broken/unset feed fails loud here: the on-chain oracle reverts on a
        # non-positive price rather than returning 0, so a dead feed raises
        # instead of silently collapsing gap_notional to 0 and reporting "dust".
        # (A garbage-but-positive price is a feed-quality problem, monitored
        # off-chain, not something this module can distinguish.)
        usdc_per_ubtc = _price_ratio(price_ubtc, price_usdc)

        gap_notional_usd = _notional_usd(
            abs(gap), usdc_per_ubtc, self._config.ubtc_decimals
        )
        if gap_notional_usd < self._config.min_trade_usd:
            # Self-termination: an increase toward an exact target never lands
            # on gap==0 (each swap buys slightly less than intended, thanks to
            # fees/impact), so without this a caller looping "until
            # direction=='none'" livelocks, sending dust swaps that buy ~0
            # UBTC forever.
            return _no_trade(target_ubtc, position, gap, clamped_by="dust")

        step_ubtc = abs(gap)
        clamped_by: Literal["max_step", "usdc_available"] | None = None
        if max_step_usd is not None:
            # max_step is a USD cap, so convert via the raw UBTC/USD price;
            # amount_in and the dust check use usdc_per_ubtc (the UBTC/USDC
            # ratio) instead. The two agree while USDC ~ $1 (its role as the
            # vault's unit of account) and diverge only on a depeg.
            max_step_ubtc = int(
                Fraction(max_step_usd)
                / Fraction(price_ubtc.amount, 10**price_ubtc.decimals)
                * 10**self._config.ubtc_decimals
            )
            if step_ubtc > max_step_ubtc:
                step_ubtc = max_step_ubtc
                clamped_by = "max_step"

        if step_ubtc == 0:
            return _no_trade(target_ubtc, position, gap, clamped_by=clamped_by)

        if gap > 0:
            direction: Literal["increase", "decrease"] = "increase"
            # amount_in is a price estimate; realized UBTC is a bit less
            # (fees/impact), so an increase undershoots and converges from
            # below. A large oracle-above-pool divergence could instead
            # overshoot, corrected by the next call's exact decrease (one round
            # trip, no livelock) -- the strategy loop may add a deadband to save
            # that fee.
            amount_in = (
                Fraction(step_ubtc)
                * usdc_per_ubtc
                * 10**self._config.usdc_decimals
                // 10**self._config.ubtc_decimals
            )
            usdc_available = self.read_idle_usdc()
            if amount_in > usdc_available:
                amount_in = usdc_available
                clamped_by = "usdc_available"
                # recompute the step this clamped amount_in actually buys
                step_ubtc = (
                    Fraction(amount_in)
                    / usdc_per_ubtc
                    * 10**self._config.ubtc_decimals
                    // 10**self._config.usdc_decimals
                )
            if amount_in == 0:
                return _no_trade(target_ubtc, position, gap, clamped_by=clamped_by)
            token_in, token_out = self._config.usdc, self._config.ubtc
            path = self._config.increase_path
            approve_token = self._usdc
        else:  # gap < 0: decrease
            direction = "decrease"
            amount_in = step_ubtc
            if amount_in > position:
                # target_ubtc >= 0 makes this unreachable; keep it as a
                # fail-closed guard that (unlike assert) survives python -O.
                raise ValueError(
                    f"decrease step {amount_in} exceeds held UBTC {position}"
                )
            token_in, token_out = self._config.ubtc, self._config.usdc
            path = self._config.decrease_path
            approve_token = self._ubtc

        # Re-check after all clamps (max_step, and for increase the
        # usdc_available clamp+recompute above): a step that survived the
        # full-gap dust check can still be shrunk to dust by a clamp -- don't
        # send a wasteful dust trade just because the unclamped gap wasn't dust.
        if (
            _notional_usd(int(step_ubtc), usdc_per_ubtc, self._config.ubtc_decimals)
            < self._config.min_trade_usd
        ):
            return _no_trade(target_ubtc, position, gap, clamped_by=clamped_by)

        amount_in = Amount(int(amount_in))
        executor = self._executor_address()
        deadline = self._deadline()

        # NOTE: with the stub guard returning 0, the vault's on-chain ~1% value
        # cap is the ONLY slippage protection -- sandwichable up to that on
        # mainnet, and never exercised on the fork. A real off-chain floor from
        # a fresh quote is future work; until then the stub must not gate a
        # mainnet deployment.
        min_amount_out = self._guard.min_out(
            token_in=token_in,
            token_out=token_out,
            amount_in=amount_in,
            urgency=0.0,
        )

        swap_calldata = dex.exact_input_calldata(
            path=path,
            recipient=executor,
            deadline=deadline,
            amount_in=amount_in,
            amount_out_minimum=min_amount_out,
        )
        fuse = UniversalTokenSwapperFuse(
            self._config.swapper_fuse, abi=UniversalTokenSwapperAbi.MIN_AMOUNT_OUT
        )
        action = fuse.swap(
            token_in=token_in,
            token_out=token_out,
            amount_in=amount_in,
            targets=[approve_token.address, self._config.router],
            data=[
                # Approve exactly amount_in in the same atomic batch as the swap
                # that consumes it -- no leftover allowance, no reset needed. A
                # require-zero-allowance token (USDT-style) would need a reset;
                # USDC/UBTC are not such tokens.
                approve_token.approve(self._config.router, amount_in).calldata,
                swap_calldata,
            ],
            min_amount_out=min_amount_out,
        )
        # .send(ctx) raises on a reverted tx (the SDK checks receipt status), so
        # the success-shaped report below always reflects a landed swap.
        receipt = self._vault.execute([action]).send(self._ctx)

        return StepReport(
            target_ubtc=target_ubtc,
            position_ubtc_before=position,
            gap_ubtc_before=gap,
            direction=direction,
            step_ubtc=Amount(int(step_ubtc)),
            amount_in=amount_in,
            min_amount_out=min_amount_out,
            clamped_by=clamped_by,
            tx=SentTx.from_receipt(receipt),
        )
