"""Branch tests for the convergent perp-leg module (perp_leg.py), driven
against stubbed `CoreVenue` reads -- no Core, no network.

What is asserted throughout: the order the leg *sent*. Side, size, limit price
and `reduce_only` are the four ways a hedge goes wrong quietly, and the stub is
the only place they can be read back without a live account.
"""

from decimal import Decimal

import pytest

from delta_neutral_alpha.core_venue import (
    CoreVenue,
    CoreVenueError,
    CoreVenueUncertainError,
    Fill,
)
from delta_neutral_alpha.hl_precision import normalize_px, normalize_sz
from delta_neutral_alpha.perp_leg import PerpLeg, PerpLegConfig
from tests.core_stubs import (
    BTC_SZ_DECIMALS,
    MASTER_ADDRESS,
    StubVenue,
    funding_entry,
    short_position,
)

MID = Decimal("100000")
SLIPPAGE_BPS = 50
# one lot is 0.00001 BTC = $1 at MID, so the floor is ten lots
DEFAULT_MIN_TRADE_USD = Decimal(10)


def _config(
    min_trade_usd: Decimal = DEFAULT_MIN_TRADE_USD,
    leverage: int = 3,
    coin: str = "BTC",
    address: str = MASTER_ADDRESS,
    perp_slippage_bps: int = SLIPPAGE_BPS,
) -> PerpLegConfig:
    return PerpLegConfig(
        coin=coin,
        address=address,
        leverage=leverage,
        perp_slippage_bps=perp_slippage_bps,
        min_trade_usd=min_trade_usd,
    )


def _leg(venue: StubVenue, **config_kwargs: object) -> PerpLeg:
    return PerpLeg(venue, _config(**config_kwargs))  # type: ignore[arg-type]


def test_stub_satisfies_the_protocol() -> None:
    # Two checks of one thing, and neither is redundant. The annotation is
    # pyright's: it catches a changed *signature*, which is the quiet drift.
    # The isinstance is names-only and so strictly weaker -- but it runs under
    # pytest, while pyright runs when someone remembers.
    venue: CoreVenue = StubVenue()
    assert isinstance(venue, CoreVenue)


# increasing the short


def test_increase_from_flat_sells_the_whole_gap() -> None:
    venue = StubVenue(position=None)
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.direction == "increase"
    assert report.short_btc_before == 0
    assert report.gap_btc_before == Decimal("0.001")
    assert report.clamped_by is None
    assert not report.uncertain

    (sent,) = venue.orders
    assert sent.is_buy is False  # sell to open a short
    assert sent.reduce_only is False  # nothing to reduce
    assert sent.size == Decimal("0.001")
    # cross the bid: below mid by the configured offset
    assert sent.limit_px == Decimal("99500")
    assert sent.limit_px < MID


def test_increase_from_an_existing_short() -> None:
    venue = StubVenue(position=short_position("0.0006"))
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.short_btc_before == Decimal("0.0006")
    assert report.direction == "increase"
    (sent,) = venue.orders
    assert sent.size == Decimal("0.0004")


def test_limit_price_is_pre_rounded_to_the_tick_grid() -> None:
    # The wrapper refuses an off-grid price (it raises rather than rounding for
    # us), so the leg must land on the grid itself.
    mid = Decimal("97321.5")
    venue = StubVenue(mid=mid, position=None)
    _leg(venue).step_towards(Decimal("0.001"))

    (sent,) = venue.orders
    expected = normalize_px(mid * (10_000 - SLIPPAGE_BPS) / 10_000, BTC_SZ_DECIMALS)
    assert sent.limit_px == expected
    assert normalize_px(sent.limit_px, BTC_SZ_DECIMALS) == sent.limit_px


# reducing the short


def test_reduce_buys_back_reduce_only() -> None:
    venue = StubVenue(position=short_position("0.001"))
    report = _leg(venue).step_towards(Decimal("0.0004"))

    assert report.direction == "decrease"
    assert report.gap_btc_before == Decimal("-0.0006")

    (sent,) = venue.orders
    assert sent.is_buy is True  # buy back to shrink the short
    assert sent.reduce_only is True  # venue-enforced: never flips net long
    assert sent.size == Decimal("0.0006")
    # cross the ask: above mid by the configured offset
    assert sent.limit_px == Decimal("100500")
    assert sent.limit_px > MID


def test_reduce_to_flat() -> None:
    venue = StubVenue(position=short_position("0.0005"))
    report = _leg(venue).step_towards(Decimal(0))

    assert report.direction == "decrease"
    (sent,) = venue.orders
    assert sent.size == Decimal("0.0005")
    assert sent.reduce_only is True


# nothing to do


def test_at_target_sends_nothing() -> None:
    venue = StubVenue(position=short_position("0.001"))
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.direction == "none"
    assert report.clamped_by is None
    assert report.fill is None
    assert report.limit_px is None
    assert venue.orders == []


def test_dust_gap_self_terminates() -> None:
    # $9 of gap against a $10 floor: the venue would reject it for being under
    # its own minimum notional, and a caller looping until "none" would spin.
    venue = StubVenue(position=short_position("0.00091"))
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.direction == "none"
    assert report.clamped_by == "dust"
    assert venue.orders == []


def test_sub_lot_step_floors_to_dust() -> None:
    # Floor rounding, not the notional check, is what starves this one: $0.60 of
    # gap clears a $0.50 floor but is less than one 0.00001 BTC lot.
    venue = StubVenue(position=None)
    report = _leg(venue, min_trade_usd=Decimal("0.5")).step_towards(Decimal("0.000006"))

    assert report.direction == "none"
    assert report.clamped_by == "dust"
    assert venue.orders == []


# clamping


def test_max_step_clamps_the_gap() -> None:
    venue = StubVenue(position=None)
    report = _leg(venue).step_towards(Decimal("0.001"), max_step_usd=Decimal(25))

    assert report.clamped_by == "max_step"
    assert report.gap_btc_before == Decimal("0.001")  # the gap is reported unclamped
    (sent,) = venue.orders
    assert sent.size == Decimal("0.00025")  # $25 / $100000


def test_clamped_step_is_floored_to_the_lot_grid() -> None:
    # $23.70 is 0.000237 BTC, which is not on the grid: the sent size must be
    # the floored one, not a silently re-rounded value the venue picks.
    venue = StubVenue(position=None)
    report = _leg(venue).step_towards(Decimal("0.001"), max_step_usd=Decimal("23.7"))

    (sent,) = venue.orders
    assert sent.size == normalize_sz(Decimal("0.000237"), BTC_SZ_DECIMALS)
    assert sent.size == Decimal("0.00023")
    assert report.step_btc == sent.size


def test_clamp_that_starves_the_step_reports_the_clamp_not_dust() -> None:
    # $5 against a $10 floor: nothing is sent, and the report names what
    # actually limited it, so a caller can tell "at target" from "step too
    # small to be worth sending".
    venue = StubVenue(position=None)
    report = _leg(venue).step_towards(Decimal("0.001"), max_step_usd=Decimal(5))

    assert report.direction == "none"
    assert report.clamped_by == "max_step"
    assert venue.orders == []


@pytest.mark.parametrize("max_step", [Decimal("Infinity"), Decimal("NaN")])
def test_step_towards_rejects_a_cap_that_cannot_bound(max_step: Decimal) -> None:
    # Infinity clamps nothing and sends the whole gap; NaN answers False to
    # every comparison rather than raising where the caller would see it. Both
    # look like a bounded step to the caller. The target is incidental -- the
    # cap is validated before it is even parsed.
    venue = StubVenue(position=None)
    with pytest.raises(ValueError, match="positive and finite"):
        _leg(venue).step_towards(Decimal("0.001"), max_step_usd=max_step)
    assert venue.orders == []


# fills and failures


def test_partial_fill_is_reported_and_nothing_is_re_sent() -> None:
    # The residue is left to the next tick, which re-reads the venue; the leg
    # never chases a fill within one call.
    venue = StubVenue(
        position=None,
        fill=Fill(avg_px=Decimal("99500"), size=Decimal("0.0004"), ref_id=7),
    )
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.step_btc == Decimal("0.001")
    assert report.fill is not None
    assert report.fill.size == Decimal("0.0004")
    assert report.fill.ref_id == 7
    assert len(venue.orders) == 1


def test_no_cross_is_a_zero_fill_not_an_error() -> None:
    # An IOC that crossed nothing is the venue's routine answer, not a failure:
    # the report is clean and the next tick tries again from a fresh mid.
    venue = StubVenue(
        position=None, fill=Fill(avg_px=Decimal(0), size=Decimal(0), ref_id=None)
    )
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert not report.uncertain
    assert report.fill is not None
    assert report.fill.size == 0


def test_order_rejection_is_reported_but_not_uncertain() -> None:
    # A raise here would kill the tick; the convergent loop instead re-reads the
    # venue next tick and steps from whatever it finds. The message is carried
    # so the caller can log it -- a repeated `error` is a real failure. The
    # venue answered, so the outcome is known: nothing applied.
    venue = StubVenue(
        position=None, order_raises=CoreVenueError("Hyper Core rejected the order: x")
    )
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.error is not None and "rejected" in report.error
    assert not report.uncertain  # a refusal is a certainty
    assert report.fill is None
    assert report.direction == "increase"  # what was attempted stays visible
    assert report.step_btc == Decimal("0.001")
    assert len(venue.orders) == 1  # attempted once, never re-sent blind


def test_unreported_outcome_is_flagged_uncertain() -> None:
    # A 5xx or a dead socket after the POST left: the order may or may not have
    # landed, and only the next read settles it. This is the case the flag
    # exists for -- a venue refusal (above) is not it.
    venue = StubVenue(
        position=None,
        order_raises=CoreVenueUncertainError("Hyper Core did not report: timeout"),
    )
    report = _leg(venue).step_towards(Decimal("0.001"))

    assert report.uncertain
    assert report.error is not None and "did not report" in report.error
    assert report.fill is None


def test_reduce_only_race_is_reported_not_raised() -> None:
    # A buy-back that arrives after the short shrank is rejected with "reduce
    # only order would increase position". That is the belt working, not a bug:
    # it must cost one tick, not the run -- and the venue said no, so nothing
    # is uncertain about it.
    venue = StubVenue(
        position=short_position("0.001"),
        order_raises=CoreVenueError(
            "Hyper Core rejected the order: Reduce only order would increase position"
        ),
    )
    report = _leg(venue).step_towards(Decimal(0))

    assert report.direction == "decrease"
    assert report.error is not None
    assert not report.uncertain
    assert venue.orders[0].reduce_only is True


def test_long_position_refuses_to_step() -> None:
    # The hedge only ever holds a short. A long means the wrong account, or
    # someone else trading this one -- either way, do not trade on top of it.
    venue = StubVenue(position=short_position("-0.001"))  # negated: a long
    with pytest.raises(CoreVenueError, match="LONG"):
        _leg(venue).step_towards(Decimal("0.001"))
    assert venue.orders == []


def test_non_positive_mid_raises() -> None:
    # A zero mid would collapse every notional under the dust floor and read as
    # "converged" forever.
    venue = StubVenue(mid=Decimal(0), position=None)
    with pytest.raises(CoreVenueError, match="mid"):
        _leg(venue).step_towards(Decimal("0.001"))


# arguments and configuration


def test_negative_target_raises() -> None:
    with pytest.raises(ValueError, match="non-negative"):
        _leg(StubVenue()).step_towards(Decimal("-0.001"))


def test_non_positive_max_step_raises() -> None:
    # None means unlimited; 0 or less is a caller bug, not "send nothing".
    with pytest.raises(ValueError, match="positive"):
        _leg(StubVenue()).step_towards(Decimal("0.001"), max_step_usd=Decimal(0))


def test_apply_leverage_uses_the_config() -> None:
    venue = StubVenue()
    _leg(venue, leverage=3).apply_leverage()
    assert venue.leverages == [("BTC", 3, True)]  # cross, per the protocol default


def test_apply_leverage_refuses_an_unfunded_account() -> None:
    # An unfunded account answers a leverage write with "does not exist", which
    # reads as a signing bug; the funded check turns it into a clear failure.
    venue = StubVenue(account_value=Decimal(0))
    with pytest.raises(CoreVenueError, match="no funded Core account"):
        _leg(venue).apply_leverage()
    assert venue.leverages == []  # nothing signed


# which account, which coin


def test_construction_refuses_an_account_the_venue_does_not_trade() -> None:
    # Reads on one account and orders on another: the read comes back flat, so
    # every tick sells the full gap again and the short grows without bound.
    venue = StubVenue(account_address="0x" + "cd" * 20)
    with pytest.raises(CoreVenueError, match="not the account this venue writes on"):
        PerpLeg(venue, _config())


def test_construction_accepts_a_differently_cased_address() -> None:
    # The two sides come from different places (config file, SDK) and need not
    # agree on checksum casing; only the bytes matter.
    venue = StubVenue(account_address=MASTER_ADDRESS.upper().replace("0X", "0x"))
    PerpLeg(venue, _config())  # does not raise


def test_reads_and_orders_use_the_configured_account_and_coin() -> None:
    # The stub answers every read the same way, so without this a leg that
    # hardcoded "BTC", or read the agent wallet instead of the master, would
    # pass every other test in this file.
    address = "0x" + "12" * 20
    venue = StubVenue(account_address=address, position=None)
    leg = PerpLeg(venue, _config(coin="ETH", address=address))

    leg.step_towards(Decimal("0.01"))

    assert {read.address for read in venue.reads if read.address is not None} == {
        address
    }
    assert {read.coin for read in venue.reads if read.coin is not None} == {"ETH"}
    (sent,) = venue.orders
    assert sent.coin == "ETH"


def test_a_non_crossing_limit_price_raises() -> None:
    # One tick can be wider than the slippage offset for a low-priced coin: at
    # $2.50 with szDecimals=4 the tick is $0.01 and 1 bps is $0.00025, so the
    # rounded limit lands back on mid and the IOC would cross nothing, silently,
    # every tick.
    venue = StubVenue(mid=Decimal("2.5"), sz_decimals=4, position=None)
    leg = PerpLeg(venue, _config(coin="TOKEN", perp_slippage_bps=1))
    with pytest.raises(ValueError, match="does not cross"):
        leg.step_towards(Decimal(100))
    assert venue.orders == []


@pytest.mark.parametrize("leverage", [3.0, True, "3"])
def test_config_rejects_a_non_int_leverage(leverage: object) -> None:
    # A float 3.0 is msgpack-hashed as a float while the venue hashes its own
    # integer parse: the signature then recovers to the wrong address and the
    # exchange answers "account does not exist".
    with pytest.raises(ValueError, match="plain int"):
        _config(leverage=leverage)  # type: ignore[arg-type]


def test_config_rejects_leverage_below_one() -> None:
    with pytest.raises(ValueError, match=">= 1"):
        _config(leverage=0)


@pytest.mark.parametrize("bps", [0, 10_000, 20_000])
def test_config_rejects_an_out_of_range_slippage(bps: int) -> None:
    # 0 never crosses; >= 10000 drives the sell-side limit to or below zero.
    with pytest.raises(ValueError, match="perp_slippage_bps"):
        _config(perp_slippage_bps=bps)


@pytest.mark.parametrize("floor", [Decimal(0), Decimal(-1), Decimal("NaN")])
def test_config_rejects_a_bad_dust_floor(floor: Decimal) -> None:
    # A non-positive floor disables the dust check and reintroduces the livelock
    # it exists to prevent; a NaN compares false against everything.
    with pytest.raises(ValueError, match="min_trade_usd"):
        _config(min_trade_usd=floor)


def test_config_rejects_a_malformed_address() -> None:
    with pytest.raises(ValueError, match="address"):
        _config(address="not-an-address")


# funding


def test_funding_received_is_this_leg_s_coin_on_this_leg_s_account() -> None:
    venue = StubVenue(
        funding=[
            funding_entry(1_000, "0.000091"),
            funding_entry(1_000, "0.5", coin="ETH"),
            funding_entry(2_000, "-0.000445"),
        ]
    )
    received = _leg(venue).funding_received(500)
    assert [(e.time_ms, e.usdc) for e in received] == [
        (1_000, Decimal("0.000091")),
        (2_000, Decimal("-0.000445")),
    ]
    assert [(r.method, r.address) for r in venue.reads] == [
        ("funding_since", MASTER_ADDRESS)
    ]
