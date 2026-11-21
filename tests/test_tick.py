"""The strategy tick, offline.

Two things are pinned here that nothing else can pin. First the *order* of the
tick: the margin stage and the funded check before the legs, and the hedge
sized from the spot position re-read after the swap rather than from the one
asked for.
Second the tick's log event, which is the operator's whole view of the
strategy -- a perp rejection and the sent order's cloid exist nowhere else, so
a refactor that drops either from the event loses them entirely.

The perp leg is the real one over a `StubVenue`; only the spot leg is stubbed,
since constructing a `SpotLeg` needs four SDK objects and a faked vault is
exactly the plausible-but-wrong test this repo avoids.
"""

import math
import re
from dataclasses import replace
from decimal import Decimal
from fractions import Fraction
from types import SimpleNamespace
from typing import cast

import pytest
from ipor_fusion import Amount, Web3Context
from ipor_fusion.hypercore import HyperCoreActionClass
from structlog.testing import capture_logs
from structlog.typing import EventDict

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.alpha_bot import (
    GAS_PER_BATCH,
    MIN_GAS_PRICE_WEI,
    MIN_BATCHES_OF_GAS,
    MARGIN_LEVERAGE,
    AlphaBot,
    CapitalTargets,
    MarginDirection,
    MarginMoveTick,
    MarginStep,
    MarginStepReport,
    RefreshReport,
    SentMove,
    SkippedTick,
    SpotHeldBy,
    TickReads,
    FullTick,
    _usdc_units,
    capital_targets,
    check_signer_gas,
    core_venue_from_config,
    margin_step,
    read_fields,
    skipped_tick_fields,
    smallest_fundable_usd,
    tick_fields,
)
from delta_neutral_alpha.config import AppConfig, load_config
from delta_neutral_alpha.core_venue import (
    CoreVenueError,
    CoreVenueUncertainError,
    SentOrder,
    VenuePerpPosition,
    cloid_hex,
)
from delta_neutral_alpha.core_venue_vault import (
    CORE_ACTIVATION_FEE_USD,
    CorePendingState,
    CoreSpotUsdc,
    CoreVenueVault,
)
from delta_neutral_alpha.logging_config import get_logger, usd_to_str
from delta_neutral_alpha.perp_leg import PerpLeg, PerpStepReport
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.spot_leg import StepReport
from tests.constants import TEST_WALLET
from tests.core_stubs import (
    ACCOUNT_ADDRESS,
    MARK_PX,
    NOT_PENDING,
    PENDING_TRANSFER,
    REFRESH_TX,
    STUB_CLOID,
    STUB_TX,
    TRANSFER_TX,
    StubCoreAccount,
    StubVenue,
    short_position,
)
from tests.test_config import env

_USDC = 10**hyperevm.USDC_DECIMALS
_UBTC = 10**hyperevm.UBTC_DECIMALS
# The stub venue's mark price, so the two sides of a test agree on the price.
PRICE = Fraction(MARK_PX)
# What a tick reports for a StubCoreAccount refresh that went through.
REFRESHED = RefreshReport(tx=REFRESH_TX, error=None, uncertain=False)


class StubSpotLeg:
    """Canned reads and a canned step, recording the order it was called in.

    `position_after` is what `read_position_ubtc` answers once `step_towards`
    has run -- the realized position, which is not the one the step asked for
    and is what the hedge must be sized from."""

    def __init__(
        self,
        idle_usdc: int = 0,
        position: int = 0,
        position_after: int | None = None,
        price: Fraction = PRICE,
        report: StepReport | None = None,
    ) -> None:
        self._idle = idle_usdc
        self._position = position
        self._position_after = position if position_after is None else position_after
        self._price = price
        self._report = report
        self.calls: list[str] = []
        self.targets: list[tuple[Amount, Decimal | float | None]] = []

    def read_idle_usdc(self) -> Amount:
        self.calls.append("read_idle_usdc")
        return Amount(self._idle)

    def read_position_ubtc(self) -> Amount:
        self.calls.append("read_position_ubtc")
        stepped = "step_towards" in self.calls
        return Amount(self._position_after if stepped else self._position)

    def usdc_per_ubtc(self) -> Fraction:
        self.calls.append("usdc_per_ubtc")
        return self._price

    def step_towards(
        self, target_ubtc: Amount, max_step_usd: Decimal | float | None = None
    ) -> StepReport:
        self.calls.append("step_towards")
        self.targets.append((target_ubtc, max_step_usd))
        if self._report is not None:
            return self._report
        return no_spot_trade(target_ubtc, Amount(self._position))


def no_spot_trade(target: Amount, position: Amount) -> StepReport:
    return StepReport(
        target_ubtc=target,
        position_ubtc_before=position,
        gap_ubtc_before=int(target) - int(position),
        direction="none",
        step_ubtc=Amount(0),
        amount_in=Amount(0),
        min_amount_out=Amount(0),
        clamped_by=None,
        tx=None,
    )


def config() -> AppConfig:
    return load_config(env(MAX_STEP_USD="25"))


def bot(
    spot: StubSpotLeg,
    venue: StubVenue | None = None,
    core: StubCoreAccount | None = None,
    app: AppConfig | None = None,
) -> AlphaBot:
    app = app or config()
    return AlphaBot(
        spot=spot,
        perp=PerpLeg(venue or StubVenue(), app.perp),
        core=core or StubCoreAccount(),
        config=app,
    )


def ran(strategy: AlphaBot) -> FullTick:
    """One tick, which must run rather than skip."""
    report = strategy.tick()
    assert isinstance(report, FullTick)
    return report


# --- the margin rule --------------------------------------------------------


def ubtc_worth(usd: int | Fraction, price: Fraction = PRICE) -> int:
    """`usd` of UBTC at `price`, in UBTC units, floored."""
    return int(Fraction(usd) / price * _UBTC)


def targets_of(
    idle_usd: int = 0,
    held_ubtc: int = 0,
    core_free_usd: str | Decimal = "0",
    margin_usd: str = "0",
    price: Fraction = PRICE,
) -> CapitalTargets:
    return capital_targets(
        Amount(idle_usd * _USDC),
        Amount(held_ubtc),
        price,
        core_free_usd=Decimal(core_free_usd),
        margin_usd=Decimal(margin_usd),
        margin_leverage=MARGIN_LEVERAGE,
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
    )


def test_all_idle_splits_five_sixths_spot_one_sixth_margin() -> None:
    # $120 idle, BTC at $100k: S = 120 * 5/6 = $100 (0.001 BTC), M = $20.
    targets = targets_of(idle_usd=120)
    assert targets.deployable_usd == 120
    assert targets.spot_target_usd == 100
    assert targets.margin_target_usd == 20
    assert int(targets.spot_target_ubtc) == ubtc_worth(100)


def test_deployable_counts_both_venues() -> None:
    # $50 of UBTC + $10 free on Core spot + $60 of margin = the $120 above.
    targets = targets_of(held_ubtc=ubtc_worth(50), core_free_usd="10", margin_usd="60")
    assert targets == targets_of(idle_usd=120)


def test_a_swap_or_a_transfer_to_core_leaves_the_targets_alone() -> None:
    """The fixed point: value moves between the terms of `D`, not out of it.
    (Fees and slippage do shrink `D`, by the little they cost.)"""
    settled = targets_of(idle_usd=120)
    bought = targets_of(idle_usd=70, held_ubtc=ubtc_worth(50))
    moved_to_core = targets_of(idle_usd=100, core_free_usd="10", margin_usd="10")
    assert bought == settled
    assert moved_to_core == settled


def test_a_deposit_raises_both_targets() -> None:
    settled = targets_of(idle_usd=20, held_ubtc=ubtc_worth(100))
    after_deposit = targets_of(idle_usd=80, held_ubtc=ubtc_worth(100))
    assert after_deposit.spot_target_usd == settled.spot_target_usd + 50
    assert after_deposit.margin_target_usd == settled.margin_target_usd + 10


def test_btc_up_puts_the_spot_leg_above_its_target() -> None:
    # Converged at $100k (0.001 BTC held, $20 idle, no margin): S = $100.
    # BTC +20% grows D to $140, S to $116.67, while the held UBTC is worth
    # $120.
    held = ubtc_worth(100)
    price = PRICE * Fraction(6, 5)
    targets = targets_of(idle_usd=20, held_ubtc=held, price=price)
    assert targets.deployable_usd == 140
    assert targets.spot_target_usd == Fraction(350, 3)
    assert int(targets.spot_target_ubtc) == ubtc_worth(Fraction(350, 3), price)
    assert int(targets.spot_target_ubtc) < held


def test_the_leverage_sets_the_split() -> None:
    # L = 1: half spot, half margin.
    targets = capital_targets(
        Amount(120 * _USDC),
        Amount(0),
        PRICE,
        core_free_usd=Decimal(0),
        margin_usd=Decimal(0),
        margin_leverage=1,
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
    )
    assert targets.spot_target_usd == 60
    assert targets.margin_target_usd == 60


def test_the_spot_target_is_exact_and_the_ubtc_target_floored() -> None:
    # $100: S = $83.33..., 0.00083333... BTC, floored to 83,333 units.
    targets = targets_of(idle_usd=100)
    assert targets.spot_target_usd == Fraction(250, 3)
    assert targets.margin_target_usd == Fraction(50, 3)
    assert int(targets.spot_target_ubtc) == 83_333


def test_an_account_below_zero_cannot_make_the_targets_negative() -> None:
    # `vault-admin status` passes an unfunded account's value as it is.
    targets = targets_of(idle_usd=10, margin_usd="-100")
    assert targets.deployable_usd == -90
    assert targets.spot_target_usd == 0
    assert targets.margin_target_usd == 0
    assert int(targets.spot_target_ubtc) == 0


# A fixed $10, independent of the config's floors, so that the scenarios
# below read in dollars.
MARGIN_FLOOR_USD = Decimal(10)


def step_of(
    margin: str, core_free: str, idle: str, target: Fraction = Fraction(100)
) -> MarginStep:
    """The margin move at `margin`, free Core spot USDC `core_free` and idle
    USDC `idle` (USD strings), towards `target` ($100 unless given)."""
    return margin_step(
        target,
        Decimal(margin),
        Decimal(core_free),
        Fraction(Decimal(idle)),
        MARGIN_FLOOR_USD,
    )


# Scenarios, tick by tick: margin / free Core spot / idle USDC before each
# tick. Every transfer ends its tick; a "none" with a shortfall leaves the
# spot leg above its target by `margin_shortfall - core_free - idle`, which
# it sells when that reaches its floor, and the next tick moves the
# proceeds.
MARGIN_SCENARIOS = [
    # A fresh vault. The first transfer to Core pays the $1 activation
    # fee, so D, and M = D / 6 with it, drops by $1/6.
    pytest.param("0", "0", "600", Fraction(100), "to_core", "100", id="fresh-refill"),
    pytest.param("0", "99", "500", Fraction(599, 6), "to_perp", "99", id="fresh-move"),
    pytest.param("99", "0", "500", Fraction(599, 6), "none", "0", id="fresh-done"),
    # Part of the shortfall already on Core spot: refilled to all of it.
    pytest.param(
        "0", "40", "560", Fraction(100), "to_core", "60", id="part-on-core-refill"
    ),
    pytest.param(
        "0", "100", "500", Fraction(100), "to_perp", "100", id="part-on-core-move"
    ),
    pytest.param("100", "0", "500", Fraction(100), "none", "0", id="part-on-core-done"),
    pytest.param(
        "0", "5", "595", Fraction(100), "to_core", "95", id="little-on-core-refill"
    ),
    # Nothing idle: the spot leg sells $30, which then tops the margin up.
    pytest.param(
        "70", "0", "0", Fraction(100), "none", "0", id="no-idle-waits-for-sale"
    ),
    pytest.param("70", "0", "30", Fraction(100), "to_core", "30", id="no-idle-refill"),
    pytest.param("70", "30", "0", Fraction(100), "to_perp", "30", id="no-idle-move"),
    pytest.param("100", "0", "0", Fraction(100), "none", "0", id="no-idle-done"),
    # Core spot holds what perp lacks.
    pytest.param(
        "60", "40", "0", Fraction(100), "to_perp", "40", id="core-holds-it-move"
    ),
    # Core spot holds more than perp lacks.
    pytest.param(
        "60", "80", "0", Fraction(100), "to_perp", "40", id="core-holds-more-move"
    ),
    # A shortfall under the floor.
    pytest.param(
        "95", "0", "500", Fraction(100), "none", "0", id="shortfall-under-floor"
    ),
    # Idle covers half; then the rest comes from the spot leg, as with no
    # idle above.
    pytest.param(
        "40", "0", "30", Fraction(100), "to_core", "30", id="half-idle-refill"
    ),
    pytest.param("40", "30", "0", Fraction(100), "to_perp", "30", id="half-idle-move"),
    # Idle under the floor waits for the spot leg's $12.
    pytest.param("40", "40", "8", Fraction(100), "to_perp", "40", id="small-idle-move"),
    pytest.param(
        "80", "0", "8", Fraction(100), "none", "0", id="small-idle-waits-for-sale"
    ),
    pytest.param(
        "80", "0", "20", Fraction(100), "to_core", "20", id="small-idle-refill"
    ),
    pytest.param(
        "80", "20", "0", Fraction(100), "to_perp", "20", id="small-idle-move-rest"
    ),
]
SCENARIO_COLUMNS = ("margin", "core_free", "idle", "target", "direction", "usd")


@pytest.mark.parametrize(SCENARIO_COLUMNS, MARGIN_SCENARIOS)
def test_the_margin_step_walks_the_scenarios(
    margin: str,
    core_free: str,
    idle: str,
    target: Fraction,
    direction: MarginDirection,
    usd: str,
) -> None:
    assert step_of(margin, core_free, idle, target) == MarginStep(
        direction, Decimal(usd)
    )


@pytest.mark.parametrize(
    ("margin", "core_free", "idle", "direction"),
    [
        # A refill of exactly the floor, then one a millionth under it, each
        # limited by the shortfall...
        ("90", "0", "500", "to_core"),
        ("90.000001", "0", "500", "none"),
        # ... and by idle USDC.
        ("0", "0", "10", "to_core"),
        ("0", "0", "9.999999", "none"),
        # The same for a move to perp.
        ("90", "10", "0", "to_perp"),
        ("90.000001", "9.999999", "0", "none"),
        # A $15 shortfall split into an $8 refill and a $5 move, each under
        # the floor, with the spot leg $2 above its target: it stays.
        ("85", "5", "8", "none"),
        # The same split with plenty of idle USDC: the refill needed is $8.
        ("85", "7", "500", "none"),
    ],
)
def test_the_margin_step_never_moves_less_than_the_floor(
    margin: str, core_free: str, idle: str, direction: MarginDirection
) -> None:
    assert step_of(margin, core_free, idle).direction == direction


@pytest.mark.parametrize(
    ("core_free", "step"),
    [
        ("10.0000009", MarginStep("to_perp", Decimal(10))),
        ("9.9999999", MarginStep("none", Decimal(0))),
    ],
)
def test_the_floor_applies_to_the_floored_move(
    core_free: str, step: MarginStep
) -> None:
    # Core spot USDC has 8 decimals; the move has 6.
    assert step_of("50", core_free, "0") == step


@pytest.mark.parametrize(
    ("margin", "core_free", "idle"),
    [("150", "50", "500"), ("150", "50", "0"), ("1000", "0", "0")],
)
def test_excess_margin_moves_nothing(margin: str, core_free: str, idle: str) -> None:
    assert step_of(margin, core_free, idle) == MarginStep("none", Decimal(0))


@pytest.mark.parametrize(
    ("core_free", "idle", "direction"),
    [("0", "500", "to_core"), ("90", "0", "to_perp")],
)
def test_the_margin_step_floors_to_six_decimals(
    core_free: str, idle: str, direction: MarginDirection
) -> None:
    # M = $83.333..., as for $100 deployable.
    step = step_of("0", core_free, idle, target=Fraction(250, 3))
    assert step == MarginStep(direction, Decimal("83.333333"))


@pytest.mark.parametrize(
    ("direction", "usd"),
    [("none", "1"), ("to_core", "0"), ("to_perp", "0"), ("to_core", "-1")],
)
def test_a_margin_step_is_positive_exactly_when_it_moves(
    direction: MarginDirection, usd: str
) -> None:
    with pytest.raises(ValueError, match="exactly when the direction"):
        MarginStep(direction, Decimal(usd))


# --- the margin stage's reports -----------------------------------------------

NO_MOVE = MarginStepReport(
    step=MarginStep("none", Decimal(0)), sent=None, error=None, uncertain=False
)
TO_CORE = MarginStep("to_core", Decimal("12.5"))
SENT_TO_CORE = MarginStepReport(
    step=TO_CORE,
    sent=SentMove(usd=Decimal("12.5"), tx=TRANSFER_TX),
    error=None,
    uncertain=False,
)
REFUSED_TO_CORE = MarginStepReport(
    step=TO_CORE, sent=None, error="refused", uncertain=False
)
UNCERTAIN_TO_CORE = MarginStepReport(
    step=TO_CORE, sent=None, error="gateway 502", uncertain=True
)


@pytest.mark.parametrize("usd", ["0", "-1"])
def test_a_sent_move_moved_something(usd: str) -> None:
    with pytest.raises(ValueError, match="must be > 0"):
        SentMove(usd=Decimal(usd), tx=TRANSFER_TX)


NONE_RULE = "'none' sends nothing and fails at nothing"
MOVE_RULE = "a move is either sent or failed"
UNCERTAIN_RULE = "only a failure can be uncertain"


@pytest.mark.parametrize(
    ("step", "sent", "error", "uncertain", "rule"),
    [
        (NO_MOVE.step, SENT_TO_CORE.sent, None, False, NONE_RULE),
        (NO_MOVE.step, None, "refused", False, NONE_RULE),
        (TO_CORE, None, None, False, MOVE_RULE),
        (TO_CORE, SENT_TO_CORE.sent, "refused", False, MOVE_RULE),
        (NO_MOVE.step, None, None, True, UNCERTAIN_RULE),
        (TO_CORE, SENT_TO_CORE.sent, None, True, UNCERTAIN_RULE),
    ],
    ids=[
        "none-sent",
        "none-error",
        "move-neither",
        "move-both",
        "none-uncertain",
        "sent-uncertain",
    ],
)
def test_a_margin_report_refuses_an_inconsistent_outcome(
    step: MarginStep,
    sent: SentMove | None,
    error: str | None,
    uncertain: bool,
    rule: str,
) -> None:
    """Each row breaks one rule, and the error names that rule."""
    with pytest.raises(ValueError, match=re.escape(rule)):
        MarginStepReport(step=step, sent=sent, error=error, uncertain=uncertain)


@pytest.mark.parametrize(
    ("report", "may_be_pending"),
    [
        (NO_MOVE, False),
        (REFUSED_TO_CORE, False),
        (SENT_TO_CORE, True),
        (UNCERTAIN_TO_CORE, True),
    ],
    ids=["none", "refused", "sent", "uncertain"],
)
def test_a_sent_or_uncertain_move_may_be_pending(
    report: MarginStepReport, may_be_pending: bool
) -> None:
    assert report.may_be_pending is may_be_pending


@pytest.mark.parametrize(
    "margin", [SENT_TO_CORE, UNCERTAIN_TO_CORE], ids=["sent", "uncertain"]
)
def test_a_tick_report_refuses_a_move_that_may_be_pending(
    margin: MarginStepReport,
) -> None:
    with pytest.raises(ValueError, match="ends the tick"):
        tick_report(perp_report(), margin=margin)


@pytest.mark.parametrize("margin", [NO_MOVE, REFUSED_TO_CORE], ids=["none", "refused"])
def test_a_move_tick_refuses_a_move_that_cannot_be_pending(
    margin: MarginStepReport,
) -> None:
    with pytest.raises(ValueError, match="goes on to the legs"):
        MarginMoveTick(reads=tick_report(perp_report()).reads, margin=margin)


# --- the margin stage in the tick ---------------------------------------------

# What `StubSpotLeg` records for stages 2-5's reads: a tick its margin stage
# ended calls nothing else.
SPOT_READS = ["read_idle_usdc", "read_position_ubtc", "usdc_per_ubtc"]


def margin_setup(
    margin: str,
    core_free: str,
    idle: str,
    target: Fraction = Fraction(100),
    hedged: bool = False,
    hold: str = "0",
    transfer_raises: Exception | None = None,
    to_core_sends: Amount | None = None,
) -> tuple[AlphaBot, StubSpotLeg, StubVenue, StubCoreAccount]:
    """A tick whose margin stage sees `margin`, free Core spot USDC
    `core_free` and idle USDC `idle` (USD strings), with UBTC making
    `D` = 6 x `target`, so that `M` = `target`. Whole dollars of UBTC are
    exact units at `PRICE`. `hedged`: a short as large as the UBTC, so the
    perp leg has nothing to send. `hold`: Core spot USDC an open order
    holds, on top of `core_free` (`D` counts only the free part).
    `transfer_raises` and `to_core_sends` go to `StubCoreAccount`."""
    held_usd = 6 * target - Fraction(
        Decimal(margin) + Decimal(core_free) + Decimal(idle)
    )
    assert held_usd >= 0, "premise: the row's balances fit in D"
    held = ubtc_worth(held_usd)
    assert Fraction(held, _UBTC) * PRICE == held_usd, "premise: the UBTC is exact"
    short = Decimal(held).scaleb(-hyperevm.UBTC_DECIMALS)
    venue = StubVenue(
        account_value=Decimal(margin),
        position=short_position(str(short)) if hedged and held else None,
    )
    spot = StubSpotLeg(idle_usdc=int(Decimal(idle) * _USDC), position=held)
    core_usdc = CoreSpotUsdc(
        total=Decimal(core_free) + Decimal(hold), hold=Decimal(hold)
    )
    core_account = StubCoreAccount(
        core_usdc=core_usdc,
        transfer_raises=transfer_raises,
        to_core_sends=to_core_sends,
    )
    return bot(spot, venue, core_account), spot, venue, core_account


# One move of each direction: the table's `no-idle-refill` and
# `no-idle-move` rows (`MARGIN_SCENARIOS`), with `margin_setup`'s columns.
ONE_MOVE_COLUMNS = ("margin", "core_free", "idle", "direction", "usd")
ONE_MOVE_ROWS = [
    pytest.param("70", "0", "30", "to_core", "30", id="to-core"),
    pytest.param("70", "30", "0", "to_perp", "30", id="to-perp"),
]


@pytest.mark.parametrize(ONE_MOVE_COLUMNS, ONE_MOVE_ROWS)
def test_a_sent_move_ends_the_tick_before_the_legs(
    margin: str, core_free: str, idle: str, direction: MarginDirection, usd: str
) -> None:
    """The move makes a Core action pending; until it settles, the vault's
    `execute` reverts for everyone, so a swap, an order or a refresh would
    only fail."""
    strategy, spot, venue, core = margin_setup(margin, core_free, idle)
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    assert core.transfers == [(direction, Decimal(usd))]
    assert report.margin.sent == SentMove(usd=Decimal(usd), tx=TRANSFER_TX)
    assert spot.calls == SPOT_READS
    assert venue.orders == []
    assert core.refreshes == 0


@pytest.mark.parametrize(SCENARIO_COLUMNS, MARGIN_SCENARIOS)
def test_the_tick_walks_the_scenarios(
    margin: str,
    core_free: str,
    idle: str,
    target: Fraction,
    direction: MarginDirection,
    usd: str,
) -> None:
    """The pure step's scenarios through the real tick: the tick hands
    `margin_step` its own reads. The rows with no margin are a fresh vault,
    which the tick funds."""
    strategy, _, _, core = margin_setup(margin, core_free, idle, target)
    report = strategy.tick()
    assert not isinstance(report, SkippedTick)
    assert report.margin.step == MarginStep(direction, Decimal(usd))
    if direction == "none":
        assert isinstance(report, FullTick)
        assert core.transfers == []
    else:
        assert isinstance(report, MarginMoveTick)
        assert core.transfers == [(direction, Decimal(usd))]


@pytest.mark.parametrize(
    SCENARIO_COLUMNS,
    [row for row in MARGIN_SCENARIOS if str(row.id).endswith("waits-for-sale")],
)
def test_a_shortfall_with_no_move_sells_spot_for_it(
    margin: str,
    core_free: str,
    idle: str,
    target: Fraction,
    direction: MarginDirection,
    usd: str,
) -> None:
    """No move reaches the floor, so the spot leg's target, which leaves
    room for the margin in `D`, lies below the UBTC held: the sale that
    clears the shortfall on later ticks."""
    assert (direction, usd) == ("none", "0"), "premise: the row moves nothing"
    strategy, spot, _, _ = margin_setup(margin, core_free, idle, target)
    report = ran(strategy)
    assert report.margin.step.direction == "none"
    [(target_ubtc, _)] = spot.targets
    assert int(target_ubtc) < int(report.reads.held_ubtc)


# --- funding a fresh vault --------------------------------------------------


def fresh_vault(
    margin: str | Decimal, core_free: str | Decimal, idle: str | Decimal
) -> tuple[AlphaBot, StubSpotLeg, StubVenue, StubCoreAccount]:
    """A vault holding no UBTC and no short, with `margin`, free Core spot
    USDC `core_free` and idle USDC `idle` (USD)."""
    spot = StubSpotLeg(idle_usdc=int(Decimal(idle) * _USDC), position=0)
    venue = StubVenue(account_value=Decimal(margin))
    core = StubCoreAccount(
        core_usdc=CoreSpotUsdc(total=Decimal(core_free), hold=Decimal(0))
    )
    return bot(spot, venue, core), spot, venue, core


def test_a_freshly_funded_vault_trades() -> None:
    """The `fresh-done` row of `MARGIN_SCENARIOS`: after the two moves (and
    Core's $1 activation fee) the margin stage has nothing to do, and the legs
    run on the funded account, the spot leg buying."""
    strategy, spot, _, _ = fresh_vault("99", "0", "500")
    report = ran(strategy)
    assert report.margin.step.direction == "none"
    assert report.spot_held_by is None
    [(target_ubtc, _)] = spot.targets
    assert int(target_ubtc) > 0


MOVE_FLOOR_USD = config().min_trade_usd
SMALLEST_FUNDABLE_USD = smallest_fundable_usd(
    MOVE_FLOOR_USD, MARGIN_LEVERAGE, Decimal(0)
)
CENT = Decimal("0.01")


def hint_figure(core_free: Decimal) -> str:
    """The capital `unfunded_hint` names for `core_free` on Core spot, as a
    regex."""
    usd = smallest_fundable_usd(MOVE_FLOOR_USD, MARGIN_LEVERAGE, core_free)
    return re.escape(f"reaches ${usd_to_str(usd)}")


@pytest.mark.parametrize(
    ("idle", "funded"),
    [(SMALLEST_FUNDABLE_USD, True), (SMALLEST_FUNDABLE_USD - CENT, False)],
    ids=["smallest", "a-cent-less"],
)
def test_the_smallest_vault_the_tick_funds(idle: Decimal, funded: bool) -> None:
    """At `smallest_fundable_usd` the move to perp, the refill less the
    activation fee, reaches the floor. A cent below, the refill goes, the
    move does not, and the tick stops at the unfunded account, naming the
    capital it needs now that USDC waits on Core spot."""
    strategy, _, _, core = fresh_vault("0", "0", idle)
    assert isinstance(strategy.tick(), MarginMoveTick)
    [(direction, refill)] = core.transfers
    assert direction == "to_core"

    parked = refill - CORE_ACTIVATION_FEE_USD
    strategy, _, _, core = fresh_vault("0", parked, idle - refill)
    if funded:
        assert isinstance(strategy.tick(), MarginMoveTick)
        assert core.transfers == [("to_perp", parked)]
    else:
        with pytest.raises(CoreVenueError, match=hint_figure(parked)):
            strategy.tick()
        assert core.transfers == []


@pytest.mark.parametrize(
    ("idle", "funded"),
    [(Decimal(85), True), (Decimal(85) - CENT, False)],
    ids=["named-figure", "a-cent-less"],
)
def test_usdc_left_on_core_spot_raises_the_capital_needed(
    idle: Decimal, funded: bool
) -> None:
    """With $5 waiting on Core spot, the refill is `M` less those $5, so the
    vault needs (L + 1) x (floor + $5) = $90: the figure the error names.
    At $90 the refill goes; a cent below, nothing moves."""
    parked = Decimal(5)
    strategy, _, _, core = fresh_vault("0", parked, idle)
    if funded:
        assert isinstance(strategy.tick(), MarginMoveTick)
        assert core.transfers == [("to_core", MOVE_FLOOR_USD)]
    else:
        with pytest.raises(CoreVenueError, match=hint_figure(parked)):
            strategy.tick()
        assert core.transfers == []


@pytest.mark.parametrize(
    ("idle", "refills"),
    [
        ((MARGIN_LEVERAGE + 1) * MOVE_FLOOR_USD, True),
        ((MARGIN_LEVERAGE + 1) * MOVE_FLOOR_USD - CENT, False),
    ],
    ids=["floor-refill", "a-cent-less"],
)
def test_a_fresh_vault_refills_once_its_margin_target_reaches_the_floor(
    idle: Decimal, refills: bool
) -> None:
    """The refill is `M` = `D` / (`MARGIN_LEVERAGE` + 1), so it reaches the
    floor from (`MARGIN_LEVERAGE` + 1) floors of capital; below, nothing
    moves and the tick stops at once."""
    strategy, _, _, core = fresh_vault("0", "0", idle)
    if refills:
        assert isinstance(strategy.tick(), MarginMoveTick)
        assert core.transfers == [("to_core", MOVE_FLOOR_USD)]
    else:
        with pytest.raises(CoreVenueError, match="moves nothing"):
            strategy.tick()
        assert core.transfers == []


def test_negative_equity_refills_the_whole_shortfall() -> None:
    """A liquidation can leave the account below zero: the refill covers
    `M` and the deficit, and the tick does not stop."""
    strategy, _, _, core = fresh_vault("-1", "0", "600")
    assert isinstance(strategy.tick(), MarginMoveTick)
    # D = $599, M = $599 / 6, the shortfall M + $1, floored to 6 decimals.
    assert core.transfers == [("to_core", Decimal("100.833333"))]


@pytest.mark.parametrize(
    ("margin", "idle"),
    [("0", "0"), ("0", "5"), ("-1", "0")],
    ids=["empty", "idle-under-floor", "negative-equity"],
)
def test_an_unfunded_account_with_nothing_to_move_stops_before_the_legs(
    margin: str, idle: str
) -> None:
    """An order on an unfunded account fails on Core a block later, where
    nothing on HyperEVM reports it: the tick raises after its reads."""
    strategy, spot, venue, core = fresh_vault(margin, "0", idle)
    with pytest.raises(CoreVenueError, match="no funded margin"):
        strategy.tick()
    assert spot.calls == SPOT_READS
    assert venue.orders == []
    assert core.transfers == []
    assert core.refreshes == 0


def test_an_unfunded_account_holding_ubtc_stops_with_a_deposit_hint() -> None:
    """A liquidated short: $600 of UBTC, no USDC to move. The tick stops
    before the spot leg could sell, and the error asks for one move's worth
    of USDC (the $10 floor + the $1 activation fee), not for a larger vault."""
    strategy, spot, venue, core = margin_setup("0", "0", "0")
    with pytest.raises(
        CoreVenueError, match=r"does not sell the vault's .* UBTC.* at least \$11\.00"
    ):
        strategy.tick()
    assert spot.calls == SPOT_READS
    assert venue.orders == []
    assert core.transfers == []


@pytest.mark.parametrize(
    ("core_free", "idle", "target", "direction", "usd"),
    [
        ("0", "600", Fraction(100), "to_core", "100"),
        ("99", "500", Fraction(599, 6), "to_perp", "99"),
    ],
    ids=["fresh-refill", "fresh-move"],
)
def test_a_refused_move_on_an_unfunded_account_stops_before_the_legs(
    core_free: str,
    idle: str,
    target: Fraction,
    direction: MarginDirection,
    usd: str,
) -> None:
    """With nothing funded, the legs cannot run as they do after a refused
    move on a funded account. `do_fusion` raises, and the one event is the
    tick's own, with its reads and the refused move: the raise comes before
    `do_fusion` could log the tick."""
    strategy, spot, venue, core = margin_setup(
        "0",
        core_free,
        idle,
        target,
        transfer_raises=CoreVenueError("guard says no"),
    )
    with (
        capture_logs() as logs,
        pytest.raises(
            CoreVenueError, match="refused: guard says no. The next tick tries it"
        ),
    ):
        strategy.do_fusion()
    [entry] = logs
    assert entry["event"] == "tick stopped: unfunded Core account"
    assert entry["log_level"] == "error"
    assert entry["margin_usd"] == "0.00"
    assert entry["margin_direction"] == direction
    assert entry["margin_error"] == "guard says no"
    assert core.transfers == [(direction, Decimal(usd))]
    assert spot.calls == SPOT_READS
    assert venue.orders == []
    assert core.refreshes == 0


def test_an_uncertain_move_on_an_unfunded_account_ends_the_tick() -> None:
    """The move may still land and fund the account: no raise, and the
    next ticks skip while it is pending."""
    strategy, _, _, _ = margin_setup(
        "0", "0", "600", transfer_raises=CoreVenueUncertainError("gateway 502")
    )
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    assert report.margin.uncertain


@pytest.mark.parametrize(
    ("hold", "moved"), [(0, "50"), (4, "46"), (10, "40"), (20, "30")]
)
def test_the_tick_moves_only_the_free_core_spot_usdc(hold: int, moved: str) -> None:
    """USDC an open Core spot order holds cannot reach perp. With $1 of
    margin and $600 of UBTC, `D` = 651 - hold and the shortfall is above
    $90: the move is all the free USDC."""
    venue = StubVenue(account_value=Decimal(1))
    spot = StubSpotLeg(idle_usdc=0, position=ubtc_worth(600))
    core = StubCoreAccount(
        core_usdc=CoreSpotUsdc(total=Decimal(50), hold=Decimal(hold))
    )
    report = bot(spot, venue, core).tick()
    assert isinstance(report, MarginMoveTick)
    assert core.transfers == [("to_perp", Decimal(moved))]


def test_a_refill_counts_only_the_free_core_spot_usdc() -> None:
    """A $60 shortfall with $20 free on Core spot and $10 more held: the
    refill is the $40 the free USDC lacks. Counting the total would refill
    $30 and leave the margin short by the hold."""
    strategy, _, _, core = margin_setup("40", "20", "100", hold="10")
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    assert core.transfers == [("to_core", Decimal(40))]


def test_a_move_of_six_decimals_reaches_the_venue_exactly() -> None:
    """`M` = $83.333..., margin $1: the refill is $82.333333, floored to
    six decimals, and sent as that many USDC units."""
    strategy, _, _, core = margin_setup("1", "0", "200", target=Fraction(250, 3))
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    assert core.transfers == [("to_core", Decimal("82.333333"))]
    assert report.margin.sent == SentMove(usd=Decimal("82.333333"), tx=TRANSFER_TX)


def test_usdc_units_are_exact_or_refused() -> None:
    """Six decimals fit USDC's six exactly; fewer decimals than the amount
    has would round the move, so that raises."""
    assert _usdc_units(Decimal("82.333333"), 6) == Amount(82_333_333)
    with pytest.raises(ValueError, match="not a whole number"):
        _usdc_units(Decimal("82.333333"), 5)


@pytest.mark.parametrize("hedged", [False, True], ids=["unhedged", "hedged"])
@pytest.mark.parametrize(ONE_MOVE_COLUMNS, ONE_MOVE_ROWS)
def test_a_refused_move_is_reported_and_the_legs_run(
    margin: str,
    core_free: str,
    idle: str,
    direction: MarginDirection,
    usd: str,
    hedged: bool,
) -> None:
    """A move refused every tick must not freeze the hedge: unhedged, the
    perp leg still sends its order; hedged, it sends none, and the tick
    refreshes market 55."""
    strategy, spot, venue, core = margin_setup(
        margin, core_free, idle, hedged=hedged, transfer_raises=CoreVenueError("no")
    )
    report = strategy.tick()
    assert isinstance(report, FullTick)
    assert report.margin.step == MarginStep(direction, Decimal(usd))
    assert (report.margin.error, report.margin.uncertain) == ("no", False)
    assert report.margin.sent is None
    assert "step_towards" in spot.calls
    if hedged:
        assert venue.orders == []
        assert core.refreshes == 1
    else:
        assert len(venue.orders) == 1
        assert report.perp.sent is not None
        assert core.refreshes == 0


# A refused move of each direction with the spot leg below `S` = $500, so
# that it would increase: these rows leave $400-$440 of UBTC (`D` = $600
# minus the row's USDC). In `refill-first`, both moves reach the floor and
# the refill wins: the tick must not fall back to the $20 `to_perp`.
REFUSED_INCREASE_ROWS = [
    pytest.param("70", "0", "130", "to_core", "30", id="to-core"),
    pytest.param("70", "30", "100", "to_perp", "30", id="to-perp"),
    pytest.param("40", "20", "100", "to_core", "40", id="refill-first"),
]


@pytest.mark.parametrize("hedged", [False, True], ids=["unhedged", "hedged"])
@pytest.mark.parametrize(ONE_MOVE_COLUMNS, REFUSED_INCREASE_ROWS)
def test_a_refused_move_holds_a_spot_increase_back(
    margin: str,
    core_free: str,
    idle: str,
    direction: MarginDirection,
    usd: str,
    hedged: bool,
) -> None:
    """While the shortfall stays, a spot increase would grow the short
    against a margin that cannot grow. Unhedged, the hedge lags too, and the
    refused move is the reason given; the perp leg still hedges the spot
    already held."""
    strategy, spot, venue, core = margin_setup(
        margin, core_free, idle, hedged=hedged, transfer_raises=CoreVenueError("no")
    )
    report = ran(strategy)
    assert report.margin.step == MarginStep(direction, Decimal(usd))
    assert report.margin.error == "no"
    assert core.transfers == [(direction, Decimal(usd))]
    held = report.reads.held_ubtc
    assert int(report.reads.targets.spot_target_ubtc) > int(held), (
        "premise: the spot leg would increase"
    )
    lags = PerpLeg(venue, config().perp).would_trade(report.reads.spot_ahead_btc)
    assert lags is not hedged, "premise: the hedge lags exactly when unhedged"
    assert report.spot_held_by == "margin_refused"
    assert spot.targets[0][0] == held
    assert report.spot.direction == "none"
    assert len(venue.orders) == (0 if hedged else 1)


def test_a_refused_move_does_not_hold_a_spot_decrease_back() -> None:
    """$70 margin, $20 idle, $510 of UBTC: `S` = $500, below the UBTC, and
    the refill is all of idle, $20."""
    strategy, spot, _, _ = margin_setup(
        "70", "0", "20", hedged=True, transfer_raises=CoreVenueError("no")
    )
    report = ran(strategy)
    assert report.margin.step == MarginStep("to_core", Decimal(20))
    assert report.margin.error == "no"
    assert report.spot_held_by is None
    assert int(spot.targets[0][0]) < int(report.reads.held_ubtc)


@pytest.mark.parametrize(ONE_MOVE_COLUMNS, ONE_MOVE_ROWS)
def test_an_uncertain_move_ends_the_tick_before_the_legs(
    margin: str, core_free: str, idle: str, direction: MarginDirection, usd: str
) -> None:
    """It may still land, and then the action is pending: as a sent move."""
    strategy, spot, venue, core = margin_setup(
        margin,
        core_free,
        idle,
        transfer_raises=CoreVenueUncertainError("gateway 502"),
    )
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    assert report.margin.step == MarginStep(direction, Decimal(usd))
    assert (report.margin.error, report.margin.uncertain) == ("gateway 502", True)
    assert spot.calls == SPOT_READS
    assert venue.orders == []
    assert core.refreshes == 0


def test_any_other_failure_of_a_move_raises() -> None:
    """Only a `CoreVenueError` is reported; anything else is a bug or an
    outage the tick was not designed for, and stops the process."""
    strategy, _, _, core = margin_setup(
        "70", "0", "30", transfer_raises=RuntimeError("bug")
    )
    with pytest.raises(RuntimeError, match="bug"):
        strategy.tick()
    assert core.transfers == [("to_core", Decimal(30))]


def test_a_move_that_sent_less_than_asked_shows_in_the_event() -> None:
    """The deposit fuse sends the smaller of the amount and the vault's
    USDC: a redeem between the read and the send leaves less."""
    strategy, _, _, _ = margin_setup("70", "0", "30", to_core_sends=Amount(25 * _USDC))
    report = strategy.tick()
    assert isinstance(report, MarginMoveTick)
    logged = fields(report)
    assert (logged["margin_step_usd"], logged["margin_sent_usd"]) == (
        "30.000000",
        "25.000000",
    )


@pytest.mark.parametrize(
    ("margin", "direction", "usd"),
    [("90.01", "none", "0"), ("90", "to_core", "10")],
    ids=["9.99-short", "10-short"],
)
def test_the_tick_moves_from_the_config_floor(
    margin: str, direction: MarginDirection, usd: str
) -> None:
    """The tick passes `config.min_trade_usd` ($10, the larger of the two
    legs' floors) to `margin_step`: not the spot leg's $5, not another
    value. A shortfall of $9.99 moves nothing and the legs run; one of
    $10.00 moves exactly $10."""
    assert config().min_trade_usd == Decimal(10)
    strategy, spot, _, core = margin_setup(margin, "0", "500")
    report = strategy.tick()
    assert not isinstance(report, SkippedTick)
    assert report.margin.step == MarginStep(direction, Decimal(usd))
    if direction == "none":
        assert isinstance(report, FullTick)
        assert "step_towards" in spot.calls
    else:
        assert isinstance(report, MarginMoveTick)
        assert core.transfers == [("to_core", Decimal(usd))]
        assert spot.calls == SPOT_READS


def test_a_tick_with_a_move_logs_one_tick_event() -> None:
    strategy, _, _, _ = margin_setup("70", "0", "30")
    with capture_logs() as logs:
        strategy.do_fusion()
    [entry] = logs
    assert entry["event"] == "tick"
    assert entry["margin_direction"] == "to_core"
    assert entry["spot_direction"] is None


def test_the_tick_aims_the_spot_leg_at_that_target() -> None:
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=0)
    report = ran(bot(spot, StubVenue(account_value=Decimal(20))))
    target, cap = spot.targets[0]
    assert report.reads.targets == targets_of(idle_usd=100, margin_usd="20")
    assert int(target) == ubtc_worth(100)
    assert cap == Decimal(25)


@pytest.mark.parametrize(("hold", "deployable"), [(0, 120), (4, 116), (10, 110)])
def test_the_tick_counts_the_free_core_spot_usdc(hold: int, deployable: int) -> None:
    """Of $10 on Core spot, `D` counts only what the hold leaves free."""
    spot = StubSpotLeg(idle_usdc=90 * _USDC, position=0)
    core = StubCoreAccount(
        core_usdc=CoreSpotUsdc(total=Decimal(10), hold=Decimal(hold))
    )
    report = ran(bot(spot, StubVenue(account_value=Decimal(20)), core))
    assert report.reads.targets.deployable_usd == deployable


# --- ordering ---------------------------------------------------------------


def test_a_pending_core_action_stops_the_tick_before_the_legs() -> None:
    """While the vault has a Core action pending, its `execute` reverts for
    everyone: a step would only fail, so the legs are not even read."""
    venue = StubVenue()
    spot = StubSpotLeg(idle_usdc=100 * _USDC)
    core = StubCoreAccount(PENDING_TRANSFER)
    report = bot(spot, venue, core).tick()
    assert report == SkippedTick(pending=PENDING_TRANSFER)
    assert spot.calls == []
    assert venue.reads == []
    assert venue.orders == []
    assert core.transfers == []


def test_an_unreadable_pending_state_stops_the_tick() -> None:
    """Unknown is not "not pending": the tick raises, before the legs."""
    venue = StubVenue()
    spot = StubSpotLeg(idle_usdc=100 * _USDC)
    core = StubCoreAccount(read_raises=CoreVenueError("pendingState() failed"))
    with pytest.raises(CoreVenueError, match="pendingState"):
        bot(spot, venue, core).tick()
    assert spot.calls == []
    assert venue.reads == []


def test_the_pending_state_is_read_on_every_tick() -> None:
    core = StubCoreAccount()
    strategy = bot(StubSpotLeg(idle_usdc=100 * _USDC), core=core)
    ran(strategy)
    ran(strategy)
    assert core.read_methods.count("pending_state") == 2


def test_the_tick_reports_the_core_spot_usdc() -> None:
    core_usdc = CoreSpotUsdc(total=Decimal("7.5"), hold=Decimal("0.5"))
    core = StubCoreAccount(core_usdc=core_usdc)
    report = ran(bot(StubSpotLeg(idle_usdc=100 * _USDC), core=core))
    assert report.reads.core_usdc == core_usdc
    assert core.read_methods == ["pending_state", "core_usdc"]


def test_an_unreadable_core_spot_usdc_stops_the_tick_before_the_hedge() -> None:
    """As an unreadable pending state does: nothing is sent, and the hedge is
    not read."""
    venue = StubVenue()
    spot = StubSpotLeg(idle_usdc=100 * _USDC)
    core = StubCoreAccount(core_usdc_raises=CoreVenueError("spotBalance failed"))
    with pytest.raises(CoreVenueError, match="spotBalance"):
        bot(spot, venue, core).tick()
    assert "venue_position" not in venue.read_methods
    assert spot.calls == []
    assert venue.orders == []
    assert core.transfers == []
    assert core.refreshes == 0


def test_a_skipped_tick_reads_no_core_spot_usdc() -> None:
    core = StubCoreAccount(PENDING_TRANSFER)
    bot(StubSpotLeg(), core=core).tick()
    assert core.read_methods == ["pending_state"]


def test_an_account_drained_between_ticks_stops_the_next_tick() -> None:
    """The funded check runs every tick, so it also catches an account
    drained mid-run. The $5 idle is under the floor of one move, so nothing
    can refund it."""
    venue = StubVenue()
    strategy = bot(StubSpotLeg(idle_usdc=5 * _USDC), venue)
    ran(strategy)
    orders = len(venue.orders)
    venue.account_value_usd = Decimal(0)
    with pytest.raises(CoreVenueError, match="no funded margin"):
        strategy.tick()
    assert len(venue.orders) == orders


def test_the_hedge_is_sized_from_the_realized_spot_position() -> None:
    """An increase buys a little less than its USD estimate, and that
    shortfall is exactly the delta the hedge exists to remove -- so the perp
    target comes from a read *after* the swap, not from the step requested."""
    wanted = int(Fraction(50, 100_000) * _UBTC)
    realized = wanted - 137  # the swap undershot by a few satoshis
    venue = StubVenue()
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=0, position_after=realized)
    report = ran(bot(spot, venue))
    assert report.perp.target_btc == Decimal(realized).scaleb(-hyperevm.UBTC_DECIMALS)
    assert spot.calls.count("read_position_ubtc") == 2


def test_the_hedge_sells_to_open_the_short() -> None:
    venue = StubVenue()
    spot = StubSpotLeg(
        idle_usdc=100 * _USDC,
        position=0,
        position_after=int(Fraction(50, 100_000) * _UBTC),
    )
    report = ran(bot(spot, venue))
    assert len(venue.orders) == 1
    assert venue.orders[0].is_buy is False
    assert venue.orders[0].reduce_only is False
    # The size too, not only the side: a $50 gap against the $25 cap must come
    # out capped. Asserting the side alone left dropping `max_step_usd` from
    # the perp call invisible, which is the one control that bounds how much
    # the hedge moves in a tick.
    assert venue.orders[0].size == Decimal("0.00025")
    assert report.perp.clamped_by == "max_step"


def test_a_converged_tick_trades_nothing() -> None:
    held = ubtc_worth(50)
    # $50 of UBTC and $10 of margin: S = $50, M = $10, both at target.
    venue = StubVenue(
        position=short_position(str(Decimal(held).scaleb(-8))),
        account_value=Decimal(10),
    )
    spot = StubSpotLeg(idle_usdc=0, position=held)
    report = ran(bot(spot, venue))
    assert int(report.reads.targets.spot_target_ubtc) == held
    assert report.spot.direction == "none"
    assert report.perp.direction == "none"
    assert venue.orders == []


# --- the market-55 refresh ---------------------------------------------------


def test_a_tick_with_no_order_refreshes_market_55() -> None:
    core = StubCoreAccount()
    report = ran(bot(StubSpotLeg(), core=core))
    assert report.perp.sent is None
    assert core.refreshes == 1
    assert report.refresh == REFRESHED


def test_a_sent_order_refreshes_market_55_itself() -> None:
    core = StubCoreAccount()
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position_after=50_000)
    report = ran(bot(spot, core=core))
    assert report.perp.sent is not None
    assert core.refreshes == 0
    assert report.refresh is None


def test_a_refused_order_still_refreshes_market_55() -> None:
    core = StubCoreAccount()
    venue = StubVenue(order_raises=CoreVenueError("order refused"))
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position_after=50_000)
    report = ran(bot(spot, venue, core))
    assert report.perp.sent is None
    assert core.refreshes == 1
    # The event carries both: the order's failure and the refresh.
    logged = fields(report)
    assert logged["perp_error"] == "order refused"
    assert logged["perp_uncertain"] is False
    assert logged["refresh_tx_hash"] == REFRESH_TX.tx_hash


def test_an_uncertain_order_skips_the_refresh() -> None:
    # The order may still be unmined, and the refresh would take its nonce.
    core = StubCoreAccount()
    venue = StubVenue(order_raises=CoreVenueUncertainError("gateway 502"))
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position_after=50_000)
    report = ran(bot(spot, venue, core))
    assert report.perp.uncertain is True
    assert core.refreshes == 0
    assert report.refresh is None
    logged = fields(report)
    assert logged["perp_uncertain"] is True
    assert logged["refresh_tx_hash"] is None
    assert logged["refresh_error"] is None


def test_a_swap_only_tick_refreshes_market_55() -> None:
    # The swap's `execute` refreshes the spot markets, not market 55.
    core = StubCoreAccount()
    report = ran(bot(StubSpotLeg(report=SWAPPED), core=core))
    assert report.perp.direction == "none"
    assert core.refreshes == 1


def test_a_skipped_tick_does_not_refresh() -> None:
    # Pending, `updateMarketsBalances` reverts like `execute`.
    core = StubCoreAccount(PENDING_TRANSFER)
    assert isinstance(bot(StubSpotLeg(), core=core).tick(), SkippedTick)
    assert core.refreshes == 0


@pytest.mark.parametrize(
    "failure",
    [CoreVenueError("refresh reverts"), CoreVenueUncertainError("gateway 502")],
    ids=["refused", "uncertain"],
)
def test_a_failed_refresh_is_reported_not_raised(failure: Exception) -> None:
    # A raise would lose the tick's event, the swap's hash and the order's
    # cloid included.
    core = StubCoreAccount(refresh_raises=failure)
    with capture_logs() as logs:
        bot(StubSpotLeg(report=SWAPPED), core=core).do_fusion()
    [entry] = logs
    assert entry["event"] == "tick"
    assert entry["spot_tx_hash"] == SWAP_TX.tx_hash
    assert entry["refresh_error"] == str(failure)
    assert entry["refresh_uncertain"] is isinstance(failure, CoreVenueUncertainError)
    assert entry["refresh_tx_hash"] is None
    assert entry["refresh_gas_used"] is None


def test_the_next_tick_retries_a_failed_refresh() -> None:
    core = StubCoreAccount(refresh_raises=CoreVenueError("refresh reverts"))
    strategy = bot(StubSpotLeg(), core=core)
    ran(strategy)
    ran(strategy)
    assert core.refreshes == 2


# --- the spot leg may not outrun the hedge ----------------------------------


def margin_at_target(idle_usd: int, held_ubtc: int) -> Decimal:
    """A margin at the margin rule's target `M` (`alpha_bot`'s module
    docstring), so that the margin stage moves nothing in these tests about
    the legs.

    For `idle_usd` and `held_ubtc` with no Core spot USDC, it is
    (idle + UBTC) / MARGIN_LEVERAGE, so that margin = (idle + UBTC + margin)
    / (MARGIN_LEVERAGE + 1). Rounded up to the cent, so the margin is never
    below `M`."""
    held_usd = Fraction(held_ubtc, _UBTC) * PRICE
    margin = (idle_usd + held_usd) / MARGIN_LEVERAGE
    return Decimal(math.ceil(margin * 100)) / 100


def test_the_spot_leg_is_held_back_when_the_hedge_trails_too_far() -> None:
    """The unbounded-naked-long guard.

    `max_step_usd` bounds one tick, never the running total, so a hedge that
    keeps failing while the spot leg keeps buying leaves the vault long BTC
    with nothing against it -- and the only symptom is a repeated FAILED in a
    log nobody is reading. Here the vault already holds 0.0005 BTC ($50) with
    a flat hedge, which is two full $25 steps of exposure."""
    held = ubtc_worth(50)
    # Flat: no short at all. $100 idle + $50 held: margin $30, D $180, S $150.
    venue = StubVenue(account_value=margin_at_target(100, held))
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))

    assert int(report.reads.targets.spot_target_ubtc) > held  # an increase, held back
    assert report.spot_held_by == "hedge_lag"
    # The leg was still called, with a target equal to what it already holds,
    # so it converges honestly instead of being skipped.
    assert int(spot.targets[0][0]) == held
    assert report.spot.direction == "none"


def test_a_held_back_tick_still_lets_the_hedge_catch_up() -> None:
    held = ubtc_worth(50)
    venue = StubVenue(account_value=margin_at_target(100, held))
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))
    # Holding the spot back is pointless if the perp does not then close it.
    assert report.perp.direction == "increase"
    assert len(venue.orders) == 1
    assert venue.orders[0].is_buy is False


def test_a_decrease_is_never_held_back() -> None:
    """Selling spot shrinks the very exposure the guard protects, so the
    guard must not block it -- otherwise an unhedged position can never be
    unwound."""
    held = ubtc_worth(50)
    # $50 held and $1 of margin, no idle USDC: S = $42.50, a decrease.
    venue = StubVenue(account_value=Decimal(1))
    spot = StubSpotLeg(idle_usdc=0, position=held)
    report = ran(bot(spot, venue))
    assert report.spot_held_by is None
    assert int(spot.targets[0][0]) < held


def test_a_hedge_lag_under_the_perp_floor_does_not_hold_the_spot_back() -> None:
    # The perp leg will not send below its own dust floor, so a residual under
    # that floor is the resting state rather than a failure.
    held = ubtc_worth(50)
    short = Decimal("0.00045")  # $45 hedged against $50 held: $5 lag
    venue = StubVenue(
        position=short_position(str(short)), account_value=margin_at_target(100, held)
    )
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))
    assert report.spot_held_by is None
    assert int(spot.targets[0][0]) > held


def test_the_unhedged_delta_is_measured_before_either_leg_moves() -> None:
    held = int(Fraction(50, 100_000) * _UBTC)
    venue = StubVenue(position=short_position("0.0002"))
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))
    # 0.0005 held - 0.0002 short = 0.0003 BTC at $100k = $30.
    assert report.reads.spot_ahead_usd == Fraction(30)


# --- the tick event --------------------------------------------------------


def tick_report(
    perp: PerpStepReport,
    spot: StepReport | None = None,
    spot_ahead_btc: Decimal = Decimal(0),
    spot_held_by: SpotHeldBy = None,
    refresh: RefreshReport | None = None,
    held_ubtc: Amount = Amount(0),
    short_btc: Decimal = Decimal(0),
    margin: MarginStepReport = NO_MOVE,
) -> FullTick:
    margin_usd = "43.07"
    core_usdc = CoreSpotUsdc(total=Decimal("12.34567800"), hold=Decimal("2.5"))
    targets = targets_of(
        idle_usd=100, core_free_usd=core_usdc.free, margin_usd=margin_usd
    )
    return FullTick(
        reads=TickReads(
            idle_usdc=Amount(100 * _USDC),
            held_ubtc=held_ubtc,
            usdc_per_ubtc=PRICE,
            margin_usd=Decimal(margin_usd),
            core_usdc=core_usdc,
            short_btc=short_btc,
            targets=targets,
            spot_ahead_btc=spot_ahead_btc,
        ),
        margin=margin,
        spot_held_by=spot_held_by,
        spot=spot or no_spot_trade(targets.spot_target_ubtc, Amount(0)),
        perp=perp,
        refresh=refresh,
    )


SENT = SentOrder(cloid=STUB_CLOID, tx=STUB_TX)
# The same order sent off-chain: no transaction, as on the Hyperliquid API.
SENT_OFF_CHAIN = SentOrder(cloid=STUB_CLOID, tx=None)
# A swap's transaction, distinct from the perp order's so a test can tell
# which one a field came from.
SWAP_TX = SentTx(tx_hash="0x" + "ab" * 32, gas_used=1_200_000)
# A spot step that swapped, for ticks that trade spot and send no order.
SWAPPED = replace(
    no_spot_trade(Amount(50_000), Amount(0)), direction="increase", tx=SWAP_TX
)


def perp_report(**overrides) -> PerpStepReport:
    fields = {
        "target_btc": Decimal("0.0005"),
        "short_btc_before": Decimal(0),
        "gap_btc_before": Decimal("0.0005"),
        "direction": "increase",
        "step_btc": Decimal("0.0005"),
        "limit_px": Decimal("99950"),
        "cloid": SENT.cloid,
        "sent": SENT,
        "clamped_by": None,
        "error": None,
        "uncertain": False,
    }
    fields.update(overrides)
    return PerpStepReport(**fields)  # type: ignore[arg-type]


NO_PERP_TRADE = {
    "direction": "none",
    "step_btc": Decimal(0),
    "cloid": None,
    "sent": None,
    "limit_px": None,
    "clamped_by": "dust",
}


def fields(report: FullTick | MarginMoveTick) -> dict[str, object]:
    return tick_fields(
        report,
        spot_decimals=hyperevm.UBTC_DECIMALS,
        usdc_decimals=hyperevm.USDC_DECIMALS,
    )


def move_tick(margin: MarginStepReport) -> MarginMoveTick:
    """A tick ended by its margin stage, with `tick_report`'s reads."""
    return MarginMoveTick(reads=tick_report(perp_report()).reads, margin=margin)


def test_the_event_carries_a_perp_rejection() -> None:
    """The leg reports a rejected order instead of raising, so a failed send
    costs one tick rather than the run. The price of that is that an unlogged
    rejection is indistinguishable from a quiet tick."""
    logged = fields(
        tick_report(perp_report(error="order rejected: bad price", sent=None))
    )
    assert logged["perp_error"] == "order rejected: bad price"
    assert logged["perp_uncertain"] is False
    assert logged["perp_cloid"] == cloid_hex(STUB_CLOID)
    assert logged["perp_tx_hash"] is None
    assert logged["perp_gas_used"] is None


def test_the_event_marks_an_uncertain_send_differently() -> None:
    # A refusal means nothing applied; an uncertain send may have.
    logged = fields(
        tick_report(perp_report(error="502 from gateway", sent=None, uncertain=True))
    )
    assert logged["perp_error"] == "502 from gateway"
    assert logged["perp_uncertain"] is True
    # The order may have applied, and the cloid is how to find it.
    assert logged["perp_cloid"] == cloid_hex(STUB_CLOID)
    assert logged["perp_tx_hash"] is None
    assert logged["perp_gas_used"] is None


def test_the_event_carries_what_was_sent() -> None:
    logged = fields(tick_report(perp_report()))
    assert logged["perp_step_btc"] == "0.00050000"
    assert logged["perp_cloid"] == cloid_hex(STUB_CLOID)
    assert logged["perp_tx_hash"] == STUB_TX.tx_hash
    assert logged["perp_gas_used"] == STUB_TX.gas_used


def test_the_event_carries_an_off_chain_send() -> None:
    logged = fields(tick_report(perp_report(sent=SENT_OFF_CHAIN)))
    assert logged["perp_cloid"] == cloid_hex(STUB_CLOID)
    assert logged["perp_tx_hash"] is None
    assert logged["perp_gas_used"] is None


def test_the_event_carries_no_order_when_none_was_sent() -> None:
    logged = fields(tick_report(perp_report(**NO_PERP_TRADE)))
    assert logged["perp_cloid"] is None
    assert logged["perp_tx_hash"] is None
    assert logged["perp_gas_used"] is None


def test_the_event_carries_the_refresh() -> None:
    logged = fields(tick_report(perp_report(**NO_PERP_TRADE), refresh=REFRESHED))
    assert logged["refresh_tx_hash"] == REFRESH_TX.tx_hash
    assert logged["refresh_gas_used"] == REFRESH_TX.gas_used
    assert logged["refresh_error"] is None
    assert logged["refresh_uncertain"] is None


def test_the_event_carries_no_refresh_after_an_order() -> None:
    logged = fields(tick_report(perp_report()))
    assert logged["refresh_tx_hash"] is None
    assert logged["refresh_gas_used"] is None
    assert logged["refresh_error"] is None
    assert logged["refresh_uncertain"] is None


def test_the_event_names_what_capped_a_step() -> None:
    logged = fields(tick_report(perp_report(clamped_by="max_step")))
    assert logged["perp_clamped_by"] == "max_step"


def test_the_event_names_why_nothing_traded() -> None:
    logged = fields(tick_report(perp_report(**NO_PERP_TRADE)))
    assert logged["perp_direction"] == "none"
    assert logged["perp_clamped_by"] == "dust"
    assert logged["perp_step_btc"] is None


def test_the_event_carries_the_money() -> None:
    logged = fields(tick_report(perp_report()))
    assert logged["idle_usdc"] == "100.000000"
    assert logged["margin_usd"] == "43.07"
    # Exact, as `idle_usdc`: not rounded to the cent.
    assert logged["core_usdc"] == "12.34567800"
    assert logged["core_usdc_free"] == "9.84567800"
    # Idle + free Core spot USDC + margin: $100 + $9.85 + $43.07.
    assert logged["deployable_usd"] == "152.92"
    assert logged["margin_target_usd"] == "25.49"
    assert logged["btc_usd"] == "100000.00"
    assert logged["spot_ahead_usd"] == "0.00"


def test_the_event_carries_the_legs_as_the_tick_read_them() -> None:
    # The step reports read each leg again, just after; on a venue that
    # moved in between they differ, and the event shows the tick's reads.
    logged = fields(
        tick_report(
            perp_report(short_btc_before=Decimal("0.0004")),
            spot=no_spot_trade(Amount(50_000), Amount(40_000)),
            held_ubtc=Amount(30_000),
            short_btc=Decimal("0.0003"),
        )
    )
    assert logged["spot_ubtc"] == "0.00030000"
    assert logged["perp_short_btc"] == "0.00030000"


@pytest.mark.parametrize("held_by", ["hedge_lag", "margin_refused", None])
def test_the_event_says_why_the_spot_leg_was_held(held_by: SpotHeldBy) -> None:
    # The condition that stops the bot deploying capital must not be inferable
    # only from the absence of a spot step.
    logged = fields(tick_report(perp_report(), spot_held_by=held_by))
    assert logged["spot_held_by"] == held_by


@pytest.mark.parametrize(
    "perp",
    [
        {},
        {"error": "order rejected: bad price", "sent": None},
        {"sent": SENT_OFF_CHAIN},
        NO_PERP_TRADE,
    ],
    ids=["sent", "rejected", "off-chain", "no trade"],
)
def test_the_event_is_flat(perp: dict[str, object]) -> None:
    # Log stores flatten nesting into a_b_c when they parse JSON, and a value
    # the JSON renderer cannot serialize comes out as its repr.
    for value in fields(tick_report(perp_report(**perp))).values():
        assert value is None or isinstance(value, (str, int, bool))


def test_without_an_error_uncertain_is_not_a_claim() -> None:
    logged = fields(tick_report(perp_report()))
    assert logged["perp_error"] is None
    assert logged["perp_uncertain"] is None


# --- the margin stage in the event -------------------------------------------

MARGIN_KEYS = (
    "margin_direction",
    "margin_step_usd",
    "margin_sent_usd",
    "margin_error",
    "margin_uncertain",
    "margin_tx_hash",
    "margin_gas_used",
)
TO_PERP = MarginStep("to_perp", Decimal("7.000001"))
SENT_TO_PERP = MarginStepReport(
    step=TO_PERP,
    sent=SentMove(usd=TO_PERP.usd, tx=TRANSFER_TX),
    error=None,
    uncertain=False,
)


def margin_logged(report: FullTick | MarginMoveTick) -> tuple[object, ...]:
    logged = fields(report)
    return tuple(logged[key] for key in MARGIN_KEYS)


@pytest.mark.parametrize(
    ("report", "logged"),
    [
        (
            tick_report(perp_report()),
            ("none", None, None, None, None, None, None),
        ),
        (
            move_tick(SENT_TO_CORE),
            ("to_core", "12.5", "12.5", None, None, TRANSFER_TX.tx_hash, 250_000),
        ),
        (
            move_tick(SENT_TO_PERP),
            (
                "to_perp",
                "7.000001",
                "7.000001",
                None,
                None,
                TRANSFER_TX.tx_hash,
                250_000,
            ),
        ),
        (
            tick_report(perp_report(), margin=REFUSED_TO_CORE),
            ("to_core", "12.5", None, "refused", False, None, None),
        ),
        (
            move_tick(UNCERTAIN_TO_CORE),
            ("to_core", "12.5", None, "gateway 502", True, None, None),
        ),
    ],
    ids=["none", "to-core", "to-perp", "refused", "uncertain"],
)
def test_the_event_carries_the_margin_step(
    report: FullTick | MarginMoveTick, logged: tuple[object, ...]
) -> None:
    assert margin_logged(report) == logged


def test_a_move_tick_logs_the_reads_and_no_steps() -> None:
    """Nothing ran after the margin stage in a tick it ended, so the leg and
    refresh fields are None; what it read is what a full tick reads."""
    full = tick_report(perp_report())
    ran_on = fields(full)
    ended = fields(move_tick(SENT_TO_CORE))
    read_keys = read_fields(
        full.reads, hyperevm.UBTC_DECIMALS, hyperevm.USDC_DECIMALS
    ).keys()
    step_keys = ran_on.keys() - read_keys - set(MARGIN_KEYS)
    assert {"spot_target_ubtc", "perp_direction", "refresh_tx_hash"} <= step_keys
    for key in read_keys:
        assert ended[key] == ran_on[key], key
    assert {key: ended[key] for key in step_keys} == dict.fromkeys(step_keys)


def test_both_kinds_of_tick_log_the_same_keys() -> None:
    """One event, one schema: a filter or a dashboard on `tick` works on
    either kind."""
    assert list(fields(move_tick(SENT_TO_CORE))) == list(
        fields(tick_report(perp_report()))
    )


def test_a_spot_no_trade_carries_no_step() -> None:
    logged = fields(tick_report(perp_report()))
    assert logged["spot_direction"] == "none"
    assert logged["spot_clamped_by"] is None  # at target
    assert logged["spot_step_ubtc"] is None
    assert logged["spot_step_usd"] is None
    assert logged["spot_tx_hash"] is None
    assert logged["spot_gas_used"] is None


def test_a_spot_swap_shows_its_notional_and_transaction() -> None:
    swapped = StepReport(
        target_ubtc=Amount(50_000),
        position_ubtc_before=Amount(0),
        gap_ubtc_before=50_000,
        direction="increase",
        step_ubtc=Amount(25_000),
        amount_in=Amount(25 * _USDC),
        min_amount_out=Amount(0),
        clamped_by="max_step",
        tx=SWAP_TX,
    )
    logged = fields(tick_report(perp_report(), spot=swapped))
    assert logged["spot_direction"] == "increase"
    assert logged["spot_clamped_by"] == "max_step"
    assert logged["spot_step_ubtc"] == "0.00025000"
    assert logged["spot_step_usd"] == "25.00"
    assert logged["spot_tx_hash"] == SWAP_TX.tx_hash
    assert logged["spot_gas_used"] == SWAP_TX.gas_used


def test_an_uncertain_perp_error_does_not_kill_the_tick() -> None:
    # The whole reason the leg reports instead of raising.
    venue = StubVenue(order_raises=CoreVenueUncertainError("gateway 502"))
    spot = StubSpotLeg(
        idle_usdc=100 * _USDC,
        position=0,
        position_after=int(Fraction(50, 100_000) * _UBTC),
    )
    report = ran(bot(spot, venue))
    assert report.perp.uncertain is True
    assert "gateway 502" in str(fields(report)["perp_error"])


def test_a_large_step_cap_does_not_loosen_the_hold_back() -> None:
    """The guard must not grow with the cap, or it stops firing as the cap
    grows.

    A hold that tolerated a gap up to `max_step_usd` would let a delta
    settle just under the cap and park there: the guard would never fire,
    and the spot leg would keep buying while carrying an unhedged position
    that scales with the cap. The hold follows what the perp leg would
    trade, which does not depend on the cap."""
    app = load_config(env(MAX_STEP_USD="5000"))
    # Just under the cap, and far above the dust floors.
    held = ubtc_worth(4950)
    # Flat hedge, so the whole $4,950 is unhedged.
    venue = StubVenue(account_value=margin_at_target(100_000, held))
    spot = StubSpotLeg(idle_usdc=100_000 * _USDC, position=held)
    report = ran(bot(spot, venue, app=app))

    assert int(report.reads.targets.spot_target_ubtc) > held  # an increase, held back
    assert app.max_step_usd == Decimal(5000)
    assert report.reads.spot_ahead_usd == Fraction(4950)
    assert report.spot_held_by == "hedge_lag"
    assert int(spot.targets[0][0]) == held


def test_a_lag_the_perp_leg_leaves_as_dust_does_not_hold_the_spot_back() -> None:
    """Over the perp floor at the oracle, but dust to the perp leg: floored
    to the lot grid at the mark, it is under the floor. The perp leg never
    closes such a gap, so holding the spot leg back for it would hold it
    back every tick."""
    held = ubtc_worth(Fraction("50.6"))  # 0.000506 BTC
    venue = StubVenue(
        mark_px=Decimal(95_000),
        position=short_position("0.0004"),
        account_value=margin_at_target(100, held),
    )
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))

    # 0.000106 BTC: $10.60 at the oracle, $9.50 once floored at the mark.
    assert report.reads.spot_ahead_usd == Fraction("10.6")
    assert report.reads.spot_ahead_usd > config().perp.min_trade_usd
    assert report.spot_held_by is None
    assert int(spot.targets[0][0]) > held
    assert report.perp.direction == "none"
    assert report.perp.clamped_by == "dust"


def test_an_over_hedged_position_does_not_hold_the_spot_leg_back() -> None:
    """The guard is about the spot leg outrunning the hedge, not about the
    two differing.

    When the short exceeds the spot position the vault is net *short*, and
    growing spot closes that gap rather than widening it -- so blocking the
    increase would block the one trade that fixes it. Comparing magnitudes
    rather than the signed difference gets this backwards."""
    held = ubtc_worth(20)  # $20 of spot
    # $50 short; $100 idle + $20 held: margin $24, D $144, S $120.
    venue = StubVenue(
        position=short_position("0.0005"), account_value=margin_at_target(100, held)
    )
    spot = StubSpotLeg(idle_usdc=100 * _USDC, position=held)
    report = ran(bot(spot, venue))

    # Signed: the hedge is ahead, which is a different risk from being behind.
    assert report.reads.spot_ahead_usd == Fraction(-30)
    assert report.spot_held_by is None
    assert int(spot.targets[0][0]) > held  # the increase went through


def test_the_event_says_which_way_the_delta_runs() -> None:
    """Net long and net short are different risks, so the event must not
    collapse them into one magnitude."""
    # 0.0003 BTC at $100k.
    ahead = fields(tick_report(perp_report(), spot_ahead_btc=Decimal("0.0003")))
    behind = fields(tick_report(perp_report(), spot_ahead_btc=Decimal("-0.0003")))
    assert ahead["spot_ahead_usd"] == "30.00"
    assert behind["spot_ahead_usd"] == "-30.00"


@pytest.mark.parametrize("action_class", list(HyperCoreActionClass))
def test_a_skipped_tick_says_what_is_pending_and_until_when(
    action_class: HyperCoreActionClass,
) -> None:
    pending = replace(PENDING_TRANSFER, action_class=action_class)
    assert skipped_tick_fields(SkippedTick(pending=pending)) == {
        "action_class": action_class.name.lower(),
        "action_nonce": 3,
        "pending_until": "2026-10-26T07:33:20Z",
        "timeout_at": "2026-10-26T07:43:20Z",
        "core_l1_block": 900_000_123,
    }


def test_a_transfer_with_no_effect_logs_no_timeout() -> None:
    """A margin transfer waits for no balance effect, so it has a window and
    no timeout."""
    pending = replace(PENDING_TRANSFER, timeout_at=None)
    logged = skipped_tick_fields(SkippedTick(pending=pending))
    assert (logged["pending_until"], logged["timeout_at"]) == (
        "2026-10-26T07:33:20Z",
        None,
    )


def test_a_skipped_tick_logs_its_own_event_not_a_tick() -> None:
    """A filter on `tick` sees only ticks that ran."""
    strategy = bot(StubSpotLeg(), core=StubCoreAccount(PENDING_TRANSFER))
    with capture_logs() as logs:
        strategy.do_fusion()
    [entry] = logs
    assert entry["event"] == "tick skipped: Core action pending"
    assert entry["action_nonce"] == 3


def test_a_tick_that_ran_logs_the_tick_event() -> None:
    with capture_logs() as logs:
        bot(StubSpotLeg(idle_usdc=100 * _USDC)).do_fusion()
    [entry] = logs
    assert entry["event"] == "tick"


# --- startup ------------------------------------------------------------------


def started(venue: StubVenue) -> EventDict:
    with capture_logs() as logs:
        bot(StubSpotLeg(), venue).start()
    [entry] = logs
    return entry


def test_the_venue_is_the_vault_s_own_core_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[tuple[object, str, list[str]]] = []

    def from_vault(ctx: object, vault: str, coins: list[str]) -> StubVenue:
        built.append((ctx, vault, coins))
        return StubVenue(account_address=vault)

    monkeypatch.setattr(
        "delta_neutral_alpha.alpha_bot.CoreVenueVault.from_vault", from_vault
    )
    ctx = cast(Web3Context, object())
    app = config()
    core_venue_from_config(ctx, app)
    assert built == [(ctx, app.plasma_vault, [app.perp.coin])]


class StubVenueWithPending(StubVenue):
    """One object as both the perp leg's venue and the bot's Core account,
    as `CoreVenueVault` is."""

    def __init__(self) -> None:
        super().__init__()
        self.core = StubCoreAccount(PENDING_TRANSFER)

    def pending_state(self) -> CorePendingState:
        return self.core.pending_state()

    def core_usdc(self) -> CoreSpotUsdc:
        return self.core.core_usdc()

    def refresh_core_market(self) -> SentTx:
        return self.core.refresh_core_market()


def test_from_config_uses_one_venue_for_the_hedge_and_the_core_account(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spot = StubSpotLeg(idle_usdc=100 * _USDC)
    monkeypatch.setattr(
        "delta_neutral_alpha.alpha_bot.spot_leg_from_config", lambda *_: spot
    )
    venue = StubVenueWithPending()
    ctx = cast(Web3Context, object())
    strategy = AlphaBot.from_config(ctx, cast(CoreVenueVault, venue), config())

    assert isinstance(strategy.tick(), SkippedTick)  # it asked this venue
    venue.core.pending = NOT_PENDING
    report = ran(strategy)
    assert any(read.method == "venue_position" for read in venue.reads)
    assert report.perp.sent is None
    assert venue.core.refreshes == 1  # the refresh went to this venue too


def test_start_logs_the_hedge_account() -> None:
    entry = started(StubVenue())
    assert entry["account"].lower() == ACCOUNT_ADDRESS


def test_start_logs_the_leverage_of_the_short() -> None:
    venue = StubVenue(position=short_position("0.0005", leverage=20))
    entry = started(venue)
    assert (entry["event"], entry["leverage"]) == ("bot started", 20)


def test_start_logs_no_leverage_while_flat() -> None:
    assert started(StubVenue(position=None))["leverage"] is None


def test_start_logs_the_short() -> None:
    venue = StubVenue(position=short_position("0.0005"))
    assert started(venue)["short_btc"] == "0.00050000"


@pytest.mark.parametrize(
    "position, match",
    [
        (short_position("0.0005", is_cross=False), "isolated margin"),
        (short_position("-0.0005"), "LONG"),
    ],
    ids=["isolated", "long"],
)
def test_start_refuses_a_hedge_the_leg_will_not_trade(
    position: VenuePerpPosition, match: str
) -> None:
    with capture_logs() as logs, pytest.raises(CoreVenueError, match=match):
        bot(StubSpotLeg(), StubVenue(position=position)).start()
    assert logs == []


def test_an_isolated_short_stops_the_tick_before_the_spot_leg_trades() -> None:
    spot = StubSpotLeg(idle_usdc=100 * _USDC)
    venue = StubVenue(position=short_position("0.0005", is_cross=False))
    with pytest.raises(CoreVenueError, match="isolated margin"):
        bot(spot, venue).tick()
    assert "step_towards" not in spot.calls
    assert venue.orders == []


@pytest.mark.parametrize(("value", "logged"), [("0", "0.00"), ("-1", "-1.00")])
def test_start_logs_an_unfunded_account(value: str, logged: str) -> None:
    """The tick funds it; startup only shows it."""
    entry = started(StubVenue(account_value=Decimal(value)))
    assert entry["margin_usd"] == logged


# --- the signer's gas, checked once at startup -------------------------------

GWEI = 10**9


def gas_ctx(balance: int, gas_price: int, signer: str | None = TEST_WALLET):
    eth = SimpleNamespace(get_balance=lambda _address: balance, gas_price=gas_price)
    return cast(
        Web3Context, SimpleNamespace(signer=signer, web3=SimpleNamespace(eth=eth))
    )


def signer_gas(balance: int, gas_price: int = GWEI) -> EventDict:
    with capture_logs() as logs:
        check_signer_gas(gas_ctx(balance, gas_price), get_logger("test"))
    [entry] = logs
    return entry


def test_enough_gas_is_reported_at_info() -> None:
    entry = signer_gas(MIN_BATCHES_OF_GAS * GAS_PER_BATCH * GWEI)
    assert (entry["log_level"], entry["batches_left"]) == ("info", MIN_BATCHES_OF_GAS)


def test_one_batch_short_is_a_warning() -> None:
    entry = signer_gas(MIN_BATCHES_OF_GAS * GAS_PER_BATCH * GWEI - 1)
    assert entry["log_level"] == "warning"
    assert entry["batches_left"] == MIN_BATCHES_OF_GAS - 1


def test_a_zero_gas_price_is_floored() -> None:
    # A node answering 0 would otherwise make every balance look sufficient.
    entry = signer_gas(GAS_PER_BATCH * MIN_GAS_PRICE_WEI, gas_price=0)
    assert entry["batches_left"] == 1


def test_no_signer_is_refused() -> None:
    with pytest.raises(RuntimeError, match="no signer"):
        check_signer_gas(gas_ctx(0, GWEI, signer=None), get_logger("test"))
