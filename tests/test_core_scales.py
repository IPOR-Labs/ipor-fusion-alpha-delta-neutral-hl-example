"""Hyper Core's fixed-point scales. The raw values are mainnet precompile reads
checked against Hyperliquid's `/info` (2026-10-28): HLP child vaults' BTC
positions and the BTC mark.

Pure functions -- no fork, no Core, no Docker."""

from collections.abc import Callable
from decimal import Decimal
from fractions import Fraction

import pytest
from ipor_fusion.hypercore import ORDER_DECIMALS

from delta_neutral_alpha.core_scales import (
    entry_px_from_raw,
    order_px_int,
    order_sz_int,
    perp_px_from_raw,
    spot_from_raw,
    szi_from_raw,
    usd6_floor,
    usd_from_raw,
)
from delta_neutral_alpha.hl_precision import normalize_px, normalize_sz
from delta_neutral_alpha.logging_config import decimal_to_str
from tests.core_stubs import BTC_SZ_DECIMALS


# --- to the order fuse: 8 decimals, exact or raise --------------------------


@pytest.mark.parametrize(
    "sz, expected",
    [
        ("0.77193", 77_193_000),
        ("0.00001", 1_000),  # one BTC lot
        ("2.000", 200_000_000),  # trailing zeros are harmless here
        ("0.00000001", 1),
        ("1E+3", 100_000_000_000),  # exponent form
    ],
)
def test_order_sz_int(sz: str, expected: int) -> None:
    assert order_sz_int(Decimal(sz)) == expected


@pytest.mark.parametrize(
    "px, expected",
    [
        ("80458", 8_045_800_000_000),
        ("80458.7", 8_045_870_000_000),
    ],
)
def test_order_px_int(px: str, expected: int) -> None:
    assert order_px_int(Decimal(px)) == expected


@pytest.mark.parametrize("convert", [order_sz_int, order_px_int])
@pytest.mark.parametrize(
    "value",
    [
        "0.000000001",
        "1E-9",
        "1.00000001E-8",
        # Over 28 significant digits: Decimal's default context would round it
        # onto the scale.
        "1.0000000000000000000000000000001",
        "0",
        "-0",
        "-1",
        "NaN",
        "Infinity",
        "sNaN",
    ],
)
def test_order_int_rejects(convert: Callable[[Decimal], int], value: str) -> None:
    # Off the 8-decimal scale, non-positive or not a number: raise, never round.
    with pytest.raises(ValueError):
        convert(Decimal(value))


# A value on the venue's grid converts exactly: the perp tick grid and the lot
# grid have at most 6 decimals (sz_decimals <= 6).


@pytest.mark.parametrize("sz_decimals", range(7))
@pytest.mark.parametrize("raw", ["123456", "1.23456789", "0.000123456"])
def test_order_sz_int_takes_every_lot_grid_value(sz_decimals: int, raw: str) -> None:
    sz = normalize_sz(Decimal(raw), sz_decimals)
    if sz == 0:
        # Below one lot floors to 0, which is not an order.
        with pytest.raises(ValueError):
            order_sz_int(sz)
    else:
        assert Decimal(order_sz_int(sz)).scaleb(-ORDER_DECIMALS) == sz


@pytest.mark.parametrize("sz_decimals", range(7))
@pytest.mark.parametrize("raw", ["123456", "12345.6789", "1.23456789"])
def test_order_px_int_takes_every_tick_grid_value(sz_decimals: int, raw: str) -> None:
    px = normalize_px(Decimal(raw), sz_decimals)
    assert Decimal(order_px_int(px)).scaleb(-ORDER_DECIMALS) == px


@pytest.mark.parametrize(
    "sz_decimals, px, expected",
    [
        (0, "0.000123", 12_300),  # 6 decimals, the finest perp tick
        (1, "0.00012", 12_000),  # 5 decimals
    ],
)
def test_order_px_int_takes_the_finest_ticks(
    sz_decimals: int, px: str, expected: int
) -> None:
    assert normalize_px(Decimal("0.0001234567"), sz_decimals) == Decimal(px)
    assert order_px_int(Decimal(px)) == expected


# --- from the precompiles ---------------------------------------------------


def test_perp_px_from_raw_btc_mark() -> None:
    # BTC: 6 - 5 = 1 decimal.
    assert perp_px_from_raw(806_240, BTC_SZ_DECIMALS) == Decimal("80624.0")


@pytest.mark.parametrize(
    "raw, sz_decimals, expected",
    [
        (1_234_567, 0, "1.234567"),  # whole-coin asset: 6 price decimals
        (5, 6, "5"),  # the finest lot: integer prices
    ],
)
def test_perp_px_from_raw_sz_decimals_bounds(
    raw: int, sz_decimals: int, expected: str
) -> None:
    assert perp_px_from_raw(raw, sz_decimals) == Decimal(expected)


@pytest.mark.parametrize("raw", [0, -1])
def test_perp_px_from_raw_rejects_non_positive(raw: int) -> None:
    # An empty or unknown market reads as 0: never a price.
    with pytest.raises(ValueError):
        perp_px_from_raw(raw, BTC_SZ_DECIMALS)


@pytest.mark.parametrize("convert", [perp_px_from_raw, szi_from_raw])
@pytest.mark.parametrize("sz_decimals", [-1, 7])
def test_rejects_out_of_range_sz_decimals(
    convert: Callable[[int, int], Decimal], sz_decimals: int
) -> None:
    with pytest.raises(ValueError):
        convert(1, sz_decimals)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (77_193, "0.77193"),  # long
        (-77_009, "-0.77009"),  # short
        (0, "0"),  # flat
    ],
)
def test_szi_from_raw(raw: int, expected: str) -> None:
    assert szi_from_raw(raw, BTC_SZ_DECIMALS) == Decimal(expected)


@pytest.mark.parametrize("sz_decimals, expected", [(0, "-1"), (6, "-0.000001")])
def test_szi_from_raw_sz_decimals_bounds(sz_decimals: int, expected: str) -> None:
    assert szi_from_raw(-1, sz_decimals) == Decimal(expected)


@pytest.mark.parametrize(
    "raw, expected",
    [
        (62_108_510_943, "62108.510943"),  # entryNtl
        (477_867_397, "477.867397"),  # marginUsed
        (-1_500_000, "-1.5"),  # accountValue is signed
        (0, "0"),
    ],
)
def test_usd_from_raw(raw: int, expected: str) -> None:
    assert usd_from_raw(raw) == Decimal(expected)


@pytest.mark.parametrize(
    "usd, expected",
    [
        ("100", 100_000_000),
        ("123.456789", 123_456_789),
        ("123.45678999", 123_456_789),  # Core spot's 8 decimals: floored
        ("0.0000009", 0),
        ("0", 0),
        ("-0", 0),
        ("1E+2", 100_000_000),
        # Over 28 significant digits: Decimal's default context would round
        # it up to 1.000001.
        ("1.0000009999999999999999999999999", 1_000_000),
    ],
)
def test_usd6_floor(usd: str, expected: int) -> None:
    assert usd6_floor(Decimal(usd)) == expected


def test_usd6_floor_takes_an_exact_fraction() -> None:
    assert usd6_floor(Fraction(250, 3)) == 83_333_333


@pytest.mark.parametrize("usd", ["-0.000001", "-1", "NaN", "Infinity", "sNaN"])
def test_usd6_floor_rejects(usd: str) -> None:
    with pytest.raises(ValueError, match="non-negative and finite"):
        usd6_floor(Decimal(usd))


def test_usd6_floor_rejects_a_negative_fraction() -> None:
    with pytest.raises(ValueError, match="non-negative and finite"):
        usd6_floor(Fraction(-1, 3))


@pytest.mark.parametrize(
    "raw, wei_decimals, logged",
    [
        (12_345_678_900, 8, "123.45678900"),  # USDC
        (1, 8, "0.00000001"),  # one Core wei
        (0, 8, "0.00000000"),
        (5, 0, "5"),
    ],
)
def test_spot_from_raw(raw: int, wei_decimals: int, logged: str) -> None:
    # The log shows every wei digit: a value equal to the expected one but
    # at another exponent would render differently.
    value = spot_from_raw(raw, wei_decimals)
    assert value == Decimal(logged)
    assert decimal_to_str(value) == logged


@pytest.mark.parametrize("szi_raw", [77_193, -77_193])
def test_entry_px_from_probed_position(szi_raw: int) -> None:
    # entry px = entryNtl / |szi|; /info gave entryPx 80458.7 for this one.
    entry_px = entry_px_from_raw(62_108_510_943, szi_raw, BTC_SZ_DECIMALS)
    assert entry_px.quantize(Decimal("0.1")) == Decimal("80458.7")


def test_entry_px_of_a_flat_position_raises() -> None:
    with pytest.raises(ValueError, match="flat"):
        entry_px_from_raw(0, 0, BTC_SZ_DECIMALS)
