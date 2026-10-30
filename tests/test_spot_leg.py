"""Integration tests for the convergent spot-leg module (spot_leg.py),
driven against the funded sandbox vault on the HyperEVM fork; the step
report's own checks run offline."""

from fractions import Fraction

import pytest
from ipor_fusion import Amount, Web3Context
from web3.exceptions import ContractCustomError

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.spot_leg import (
    Direction,
    SpotLeg,
    SpotLegConfig,
    StepReport,
)
from tests import price_feed
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    DECREASE_PATH,
    INCREASE_PATH,
    SANDBOX_MIN_TRADE_USD,
    Sandbox,
    assert_sent_fits_small_block,
    latest_timestamp,
    usdc_per_ubtc,
)
from tests.core_stubs import STUB_TX

# Realized fill vs the pool mid price -- see test_swap.py::MID_PRICE_BAND for
# the full rationale (fee + impact, plus fork-block-to-block liquidity drift).
MID_PRICE_BAND = Fraction(5, 100)

# ~ the size the 10k USDC swap reached on 2026-08-19 (tests/test_swap.py),
# computed from the current oracle price rather than hardcoded -- the fork
# tracks HEAD, so a hardcoded UBTC quantity would drift out of tolerance.
TARGET_USD = 10_000


def _target_ubtc(ctx: Web3Context) -> Amount:
    return Amount(
        int(Fraction(TARGET_USD) / usdc_per_ubtc(ctx) * 10**hyperevm.UBTC_DECIMALS)
    )


@pytest.mark.usefixtures("restore_chain")  # revert the swap; keep the sandbox pristine
def test_step_increase_from_zero(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    vault_address = funded_sandbox.instance.plasma_vault
    target = _target_ubtc(alpha_ctx)

    usdc_before = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_before = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    assert (
        ubtc_before == 0
    )  # "from zero" -- the "full gap taken" check below assumes it
    total_before = funded_sandbox.vault.total_assets().call(alpha_ctx)
    # Mid read before the step, so our own impact doesn't bias the expectation.
    mid_usdc_per_ubtc = usdc_per_ubtc(alpha_ctx)

    report = spot_leg.step_towards(target, max_step_usd=None)

    assert report.direction == "increase"
    assert report.clamped_by is None  # full gap taken; ample USDC, nothing binds
    assert_sent_fits_small_block(report.tx)

    usdc_after = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_after = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    assert usdc_before - usdc_after == report.amount_in
    assert ubtc_after > ubtc_before  # strict increase

    # Output bound independent of the vault's registered feed -- see
    # test_swap.py::test_swap_usdc_to_ubtc for the full rationale.
    received = ubtc_after - ubtc_before
    expected = (
        Fraction(report.amount_in, 10**hyperevm.USDC_DECIMALS)
        / mid_usdc_per_ubtc
        * 10**hyperevm.UBTC_DECIMALS
    )
    assert abs(received - expected) <= MID_PRICE_BAND * expected, (
        f"received {received} UBTC base units vs {float(expected):.0f} at mid, "
        f"more than {float(MID_PRICE_BAND) * 100:.0f}% off"
    )

    total_after = funded_sandbox.vault.total_assets().call(alpha_ctx)
    # Bound relative to the swap (not totalAssets), same reasoning as
    # test_swap.py: ~0.2% of the 100k deposit, ~5x the observed drift.
    tolerance = report.amount_in * 2 // 100
    assert abs(total_after - total_before) <= tolerance, (
        f"totalAssets moved from {total_before} to {total_after}, "
        f"outside the {tolerance}-unit tolerance"
    )


@pytest.mark.usefixtures("restore_chain")
def test_max_step_clamps(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    target = _target_ubtc(alpha_ctx)
    max_step_usd = 2_000.0  # well below the ~10k USD gap

    report = spot_leg.step_towards(target, max_step_usd=max_step_usd)

    assert report.direction == "increase"
    assert report.clamped_by == "max_step"
    assert_sent_fits_small_block(report.tx)

    # Against OUR controlled feed (test convention), not a fork-frozen real
    # one -- this is also the exact value step_towards derives max_step_ubtc
    # from, so it is not circular with the pool-mid check in the other test.
    expected_step_ubtc = int(
        Fraction(max_step_usd)
        / Fraction(funded_sandbox.ubtc_feed_answer, price_feed.USD_ONE)
        * 10**hyperevm.UBTC_DECIMALS
    )
    assert report.step_ubtc == expected_step_ubtc


@pytest.mark.usefixtures("restore_chain")
def test_converges_to_target(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    vault_address = funded_sandbox.instance.plasma_vault

    # Seed a starting position via one unclamped increase; not itself under
    # test -- only the decrease convergence loop below is.
    seed_report = spot_leg.step_towards(_target_ubtc(alpha_ctx), max_step_usd=None)
    assert seed_report.direction == "increase"
    assert_sent_fits_small_block(seed_report.tx)

    position = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    assert position > 0
    position_usd = float(
        Fraction(position, 10**hyperevm.UBTC_DECIMALS) * usdc_per_ubtc(alpha_ctx)
    )

    # Decrease is exact: a decrease step's `amount_in` IS the UBTC quantity
    # sold (an ERC20 transfer out of the vault's own balance), not a
    # price-derived estimate -- so unlike increase, the gap shrinks by
    # exactly `step_ubtc` every call, regardless of the swap's realized
    # (slippage-affected) USDC output. That makes convergence to an *exact*
    # target deterministic here, which increase (subject to slippage on the
    # UBTC received) is not within a small, fixed number of steps.
    # Sized so step 1 clamps on max_step and step 2 covers the remainder.
    max_step_usd = position_usd * 0.6

    gaps: list[int] = []
    reports = []
    for _ in range(3):
        report = spot_leg.step_towards(Amount(0), max_step_usd=max_step_usd)
        reports.append(report)
        gaps.append(abs(report.gap_ubtc_before))
        if report.direction != "none":
            assert_sent_fits_small_block(report.tx)

    assert gaps[0] > gaps[1] > gaps[2]  # strictly decreasing (decrease is exact)
    assert reports[0].direction == "decrease"
    assert reports[0].clamped_by == "max_step"
    assert reports[1].direction == "decrease"
    assert reports[1].clamped_by is None  # full remaining gap taken
    assert reports[2].direction == "none"

    # The dust floor means "converged" is "residual below min_trade_usd", not
    # necessarily an exact-zero position -- see spot_leg.py's dust checks.
    residual = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    residual_usd = float(
        Fraction(residual, 10**hyperevm.UBTC_DECIMALS) * usdc_per_ubtc(alpha_ctx)
    )
    assert residual_usd < SANDBOX_MIN_TRADE_USD


@pytest.mark.usefixtures("restore_chain")
def test_increase_converges(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    """An unclamped increase self-terminates via the dust floor. Each buy
    undershoots the target (fees/impact), so the gap shrinks geometrically until
    its notional falls below min_trade_usd and step_towards returns "none" -- so
    a caller looping until "none" converges rather than livelocking on dust
    swaps."""
    vault_address = funded_sandbox.instance.plasma_vault
    target = _target_ubtc(alpha_ctx)

    reports = []
    for _ in range(6):  # generous bound; convergence is ~2-3 steps in practice
        report = spot_leg.step_towards(target, max_step_usd=None)
        reports.append(report)
        if report.direction == "none":
            break
        assert_sent_fits_small_block(report.tx)

    directions = [r.direction for r in reports]
    assert directions[0] == "increase"
    assert directions[-1] == "none", (
        f"increase did not converge within {len(directions)} steps: {directions}"
    )
    # terminated via the dust floor, not gap==0 (increase never lands exact)
    assert reports[-1].clamped_by == "dust"

    # Converged means the residual gap is below the dust floor, not zero:
    # increase is slippage-inexact, so it never lands on the exact target.
    position = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    residual_gap_usd = float(
        Fraction(abs(int(target) - int(position)), 10**hyperevm.UBTC_DECIMALS)
        * usdc_per_ubtc(alpha_ctx)
    )
    assert residual_gap_usd < SANDBOX_MIN_TRADE_USD


@pytest.mark.usefixtures("restore_chain")
def test_step_decrease_price_band(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    vault_address = funded_sandbox.instance.plasma_vault

    # Seed a position to decrease; not itself under test.
    seed_report = spot_leg.step_towards(_target_ubtc(alpha_ctx), max_step_usd=None)
    assert seed_report.direction == "increase"
    assert_sent_fits_small_block(seed_report.tx)

    usdc_before = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_before = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    # Mid read before the step, so our own impact doesn't bias the expectation.
    mid_usdc_per_ubtc = usdc_per_ubtc(alpha_ctx)

    report = spot_leg.step_towards(Amount(0), max_step_usd=None)

    assert report.direction == "decrease"
    assert report.clamped_by is None  # unclamped: full gap taken
    assert_sent_fits_small_block(report.tx)

    usdc_after = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_after = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    assert ubtc_before - ubtc_after == report.amount_in

    # Output bound independent of the vault's registered feed -- see
    # test_swap.py::test_swap_usdc_to_ubtc for the full rationale.
    received = usdc_after - usdc_before
    assert received > 0  # strict increase in USDC
    expected = (
        Fraction(report.amount_in, 10**hyperevm.UBTC_DECIMALS)
        * mid_usdc_per_ubtc
        * 10**hyperevm.USDC_DECIMALS
    )
    assert abs(received - expected) <= MID_PRICE_BAND * expected, (
        f"received {received} USDC base units vs {float(expected):.0f} at mid, "
        f"more than {float(MID_PRICE_BAND) * 100:.0f}% off"
    )


@pytest.mark.usefixtures("restore_chain")
def test_usdc_available_clamps(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    vault_address = funded_sandbox.instance.plasma_vault

    usdc_before = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_before = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)

    # Feed price (not a fresh pool read -- test convention: assert against OUR
    # controlled feed, the same value step_towards derives amount_in from, so
    # the recomputed step_ubtc below is exact, not just approximately right).
    feed_usdc_per_ubtc = Fraction(funded_sandbox.ubtc_feed_answer, price_feed.USD_ONE)

    # Target requires far more USDC than the vault holds (deposit is 100k
    # USDC): converted through the same feed price, so the USDC this target
    # needs is ~target_usd regardless of the actual UBTC price.
    target_usd = 150_000
    target = Amount(
        int(Fraction(target_usd) / feed_usdc_per_ubtc * 10**hyperevm.UBTC_DECIMALS)
    )

    report = spot_leg.step_towards(target, max_step_usd=None)

    assert report.direction == "increase"
    assert report.clamped_by == "usdc_available"
    assert_sent_fits_small_block(report.tx)
    assert report.amount_in == usdc_before  # spent every USDC the vault held

    usdc_after = funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx)
    ubtc_after = funded_sandbox.ubtc.balance_of(vault_address).call(alpha_ctx)
    assert usdc_after == 0
    assert usdc_before - usdc_after == report.amount_in
    assert ubtc_after > ubtc_before

    # step_ubtc is recomputed from the clamped amount_in, not the original
    # (unaffordable) gap -- same formula step_towards uses internally. It is
    # the price-derived intent for an increase, not the realized fill (that's
    # `ubtc_after - ubtc_before`, already asserted > 0 above).
    expected_step_ubtc = int(
        Fraction(report.amount_in)
        / feed_usdc_per_ubtc
        * 10**hyperevm.UBTC_DECIMALS
        // 10**hyperevm.USDC_DECIMALS
    )
    assert report.step_ubtc == expected_step_ubtc


@pytest.mark.usefixtures("restore_chain")
def test_no_usdc_no_trade(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    vault_address = funded_sandbox.instance.plasma_vault
    feed_usdc_per_ubtc = Fraction(funded_sandbox.ubtc_feed_answer, price_feed.USD_ONE)
    unaffordable = Amount(
        int(Fraction(150_000) / feed_usdc_per_ubtc * 10**hyperevm.UBTC_DECIMALS)
    )

    # First increase spends the vault's entire USDC balance.
    drained = spot_leg.step_towards(unaffordable, max_step_usd=None)
    assert drained.clamped_by == "usdc_available"
    assert funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx) == 0

    # A further increase has nothing to spend: amount_in clamps to 0 -> no trade.
    report = spot_leg.step_towards(unaffordable, max_step_usd=None)
    assert report.direction == "none"
    assert report.clamped_by == "usdc_available"
    assert report.tx is None


# --- pure / no-op branches (no swap sent) -------------------------------------


def test_config_validation():
    """SpotLegConfig fails loud at construction on a mis-wired route (swapped
    or truncated path) or a dust floor that would disable the livelock guard."""

    def make(
        *,
        increase: bytes = INCREASE_PATH,
        decrease: bytes = DECREASE_PATH,
        min_trade: float = 1.0,
    ) -> SpotLegConfig:
        return SpotLegConfig(
            usdc=hyperevm.USDC,
            ubtc=hyperevm.UBTC,
            usdc_decimals=hyperevm.USDC_DECIMALS,
            ubtc_decimals=hyperevm.UBTC_DECIMALS,
            swapper_fuse=hyperevm.SWAPPER_FUSE,
            router=hyperevm.PROJECTX_ROUTER,
            increase_path=increase,
            decrease_path=decrease,
            min_trade_usd=min_trade,
        )

    make()  # valid -- no raise
    with pytest.raises(ValueError, match="increase_path endpoints"):
        make(increase=DECREASE_PATH)
    with pytest.raises(ValueError, match="decrease_path endpoints"):
        make(decrease=INCREASE_PATH)
    with pytest.raises(ValueError, match="not a valid V3 path"):
        make(increase=INCREASE_PATH[:-5])  # truncated -> wrong length
    for bad in (0.0, -1.0, float("inf"), float("nan")):
        with pytest.raises(ValueError, match="min_trade_usd"):
            make(min_trade=bad)


def test_rejects_negative_target(spot_leg: SpotLeg):
    with pytest.raises(ValueError, match="non-negative"):
        spot_leg.step_towards(Amount(-1))


def test_rejects_nonpositive_max_step(spot_leg: SpotLeg, alpha_ctx: Web3Context):
    target = _target_ubtc(alpha_ctx)
    with pytest.raises(ValueError, match="must be positive"):
        spot_leg.step_towards(target, max_step_usd=0)
    with pytest.raises(ValueError, match="must be positive"):
        spot_leg.step_towards(target, max_step_usd=-5.0)


def test_gap_zero_is_no_trade(spot_leg: SpotLeg):
    # Target the current position exactly -> gap 0 -> no trade, nothing clamped.
    position = spot_leg.read_position_ubtc()
    report = spot_leg.step_towards(position)
    assert report.direction == "none"
    assert report.clamped_by is None
    assert report.tx is None


def test_max_step_below_lot_is_no_trade(spot_leg: SpotLeg, alpha_ctx: Web3Context):
    # A max_step so small it floors the step to 0 UBTC: no trade, and flagged
    # as clamped by max_step (distinct from a dust-gap or being at target).
    target = _target_ubtc(alpha_ctx)  # ~$10k gap, far above the dust floor
    report = spot_leg.step_towards(target, max_step_usd=1e-6)
    assert report.direction == "none"
    assert report.clamped_by == "max_step"
    assert report.tx is None


def test_step_clamped_below_dust_floor_no_trade(
    spot_leg: SpotLeg, alpha_ctx: Web3Context
):
    # max_step below the dust floor but above the lot size: the step is a
    # NONZERO UBTC amount whose USD notional is still sub-floor, so the
    # post-clamp dust re-check (not the step==0 guard) returns a no-trade.
    target = _target_ubtc(alpha_ctx)  # ~$10k gap, far above the dust floor
    report = spot_leg.step_towards(target, max_step_usd=SANDBOX_MIN_TRADE_USD / 2)
    assert report.direction == "none"
    assert report.clamped_by == "max_step"
    assert report.tx is None


@pytest.mark.usefixtures("restore_chain")
def test_zero_oracle_price_fails_loud(
    spot_leg: SpotLeg, anvil: AnvilForkContainer, alpha_ctx: Web3Context
):
    # A broken/unset feed reading 0 must fail loud, not silently report "dust"
    # convergence. The on-chain oracle reverts on a non-positive price, so the
    # price read raises rather than returning 0 (which would collapse the gap
    # notional to 0 and look "converged").
    target = _target_ubtc(alpha_ctx)  # gap > 0 so the price is actually read
    price_feed.install_fixed_feed(
        anvil, price_feed.UBTC_FEED, 0, latest_timestamp(alpha_ctx)
    )
    with pytest.raises(ContractCustomError):
        spot_leg.step_towards(target)


def _report(direction: Direction, tx: SentTx | None) -> StepReport:
    return StepReport(
        target_ubtc=Amount(0),
        position_ubtc_before=Amount(0),
        gap_ubtc_before=0,
        direction=direction,
        step_ubtc=Amount(0),
        amount_in=Amount(0),
        min_amount_out=Amount(0),
        clamped_by=None,
        tx=tx,
    )


@pytest.mark.parametrize(
    ("direction", "tx"),
    [("none", STUB_TX), ("increase", None), ("decrease", None)],
    ids=["no trade with a tx", "increase without a tx", "decrease without a tx"],
)
def test_a_report_sends_a_swap_exactly_when_it_trades(
    direction: Direction, tx: SentTx | None
) -> None:
    with pytest.raises(ValueError, match="exactly when"):
        _report(direction, tx)


@pytest.mark.parametrize(
    ("direction", "tx"),
    [("none", None), ("increase", STUB_TX), ("decrease", STUB_TX)],
    ids=["no trade", "increase", "decrease"],
)
def test_a_report_pairs_a_trade_with_its_tx(
    direction: Direction, tx: SentTx | None
) -> None:
    assert _report(direction, tx).tx == tx
