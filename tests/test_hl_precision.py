"""Order-precision rounding, checked against the examples in the HL docs
(https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size).

These are pure functions -- no fork, no Core, no Docker."""

from decimal import Decimal

import pytest

from delta_neutral_alpha.hl_precision import (
    lot_step,
    normalize_px,
    normalize_sz,
    require_on_grid,
)

# BTC's real metadata value, the asset we actually trade.
BTC_SZ_DECIMALS = 5


def D(x: str) -> Decimal:
    return Decimal(x)


# --- size: floor-truncate to sz_decimals ------------------------------------


@pytest.mark.parametrize(
    "size, sz_decimals, expected",
    [
        # docs: szDecimals=3 -> 1.001 valid, 1.0001 not
        ("1.001", 3, "1.001"),
        ("1.0001", 3, "1.000"),
        # docs: BTC (szDecimals=5) formatSize("0.00123456789") -> "0.00123"
        ("0.00123456789", BTC_SZ_DECIMALS, "0.00123"),
        # floor, never round up: 0.001296 has more decimals than the lot grid,
        # so it truncates DOWN to 0.00129 (not rounded up to 0.00130)
        ("0.001296", BTC_SZ_DECIMALS, "0.00129"),
        # whole-unit asset (PURR, szDecimals=0)
        ("1.9", 0, "1"),
        # exactly one lot passes through unchanged (boundary above dust)
        ("0.00001", BTC_SZ_DECIMALS, "0.00001"),
        # below one lot floors to zero -- the leg treats this as dust
        ("0.000009", BTC_SZ_DECIMALS, "0.00000"),
    ],
)
def test_normalize_sz(size: str, sz_decimals: int, expected: str) -> None:
    assert normalize_sz(D(size), sz_decimals) == D(expected)


def test_normalize_sz_rejects_out_of_range_decimals() -> None:
    # Both bounds: negative, and above the loosest cap (8). A huge value would
    # otherwise crash quantize with decimal.InvalidOperation, not a clean error.
    with pytest.raises(ValueError):
        normalize_sz(D("1"), -1)
    with pytest.raises(ValueError):
        normalize_sz(D("1"), 9)
    # ...but the valid upper boundary (the loosest cap, 8) passes.
    assert normalize_sz(D("1"), 8) == D("1")


def test_normalize_sz_rejects_negative_size() -> None:
    # Size is a magnitude; a negative means an upstream sign bug (e.g. a signed
    # szi). Must fail loud, not floor toward zero.
    with pytest.raises(ValueError):
        normalize_sz(D("-0.01"), BTC_SZ_DECIMALS)


def test_normalize_sz_rejects_non_finite() -> None:
    # NaN/Infinity must raise our ValueError, not decimal.InvalidOperation.
    for bad in (D("Infinity"), D("NaN"), float("inf"), float("nan")):
        with pytest.raises(ValueError):
            normalize_sz(bad, BTC_SZ_DECIMALS)


def test_lot_step() -> None:
    assert lot_step(BTC_SZ_DECIMALS) == D("0.00001")
    assert lot_step(0) == D("1")


def test_normalize_sz_is_idempotent() -> None:
    # An already-floored size must survive a second pass (the wrapper may
    # re-round a size a caller already floored).
    for raw, szd in [("0.00123456789", 5), ("1.0001", 3), ("1.9", 0)]:
        once = normalize_sz(D(raw), szd)
        assert normalize_sz(once, szd) == once


# --- price: 5 sig figs, then MAX_DECIMALS - sz_decimals decimals -------------


@pytest.mark.parametrize(
    "price, sz_decimals, expected",
    [
        # docs: 1234.5 valid (unchanged), 1234.56 -> 5 sig figs -> 1234.6
        ("1234.5", 0, "1234.5"),
        ("1234.56", 0, "1234.6"),
        # integer exception: 6 sig figs but integer -> unchanged (NOT 123460)
        ("123456", 0, "123456"),
        # 12345.6 is not an integer -> 5 sig figs -> 12346 (then integer, valid)
        ("12345.6", 0, "12346"),
        # docs decimals rule (szDecimals=0, perp -> max 6 decimals): 0.001234 valid
        ("0.001234", 0, "0.001234"),
        # szDecimals=1 -> max 5 decimals: 0.01234 valid unchanged
        ("0.01234", 1, "0.01234"),
        # BTC (szDecimals=5): formatPrice("97123.456789") -> "97123"
        ("97123.456789", BTC_SZ_DECIMALS, "97123"),
        # decimals cap overrides the sig-fig result: 12.345 is a valid 5 sig
        # figs, but the perp decimal cap (MAX_DECIMALS 6 - sz_decimals 4 = 2)
        # rounds it to 12.34
        ("12.345", 4, "12.34"),
        # sub-1 price keeps 5 sig figs: 2.462258 -> 2.4623
        ("2.462258", 0, "2.4623"),
        # ROUND_HALF_EVEN ties: the 5th figure rounds to the even neighbor
        ("12344.5", 0, "12344"),  # 4 is even -> stays
        ("12345.5", 0, "12346"),  # 5 is odd -> up to even 6
        # 5-sig-fig rounding that crosses a power-of-ten boundary
        ("99999.6", 0, "100000"),
    ],
)
def test_normalize_px(price: str, sz_decimals: int, expected: str) -> None:
    assert normalize_px(D(price), sz_decimals) == D(expected)


def test_normalize_px_rejects_out_of_range_sz_decimals() -> None:
    # sz_decimals above MAX_DECIMALS or below 0 is a bad meta read / wrong
    # is_spot flag -- must raise, not clamp to a whole-dollar price. Exercise
    # both bounds for both perp (max 6) and spot (max 8).
    with pytest.raises(ValueError):
        normalize_px(D("100"), 7)  # perp over upper
    with pytest.raises(ValueError):
        normalize_px(D("100"), 9, is_spot=True)  # spot over upper
    with pytest.raises(ValueError):
        normalize_px(D("100"), -1)  # under lower (perp)
    with pytest.raises(ValueError):
        normalize_px(D("100"), -1, is_spot=True)  # under lower (spot)
    assert normalize_px(D("100"), 6) == D("100")  # perp exact upper bound
    assert normalize_px(D("100"), 8, is_spot=True) == D("100")  # spot exact upper


def test_normalize_px_rejects_sub_tick_price() -> None:
    # A price below the tick grid rounds to 0; a zero limit price must fail loud,
    # not reach the venue. Both grids: perp (6-decimal) and spot (finer 8-decimal).
    with pytest.raises(ValueError):
        normalize_px(D("0.0000003"), 0)  # perp
    with pytest.raises(ValueError):
        normalize_px(D("1E-9"), 0, is_spot=True)  # spot


def test_normalize_accepts_float_int_str() -> None:
    # The Number alias is Decimal | int | str | float; _dec coerces via str so a
    # float keeps its printed value (no Decimal(0.1) binary drift).
    assert normalize_px(97123.4, BTC_SZ_DECIMALS) == D("97123")  # float
    assert normalize_px(100, 0) == D("100")  # int
    assert normalize_px("1234.5", 0) == D("1234.5")  # str
    assert normalize_sz(0.00123456, BTC_SZ_DECIMALS) == D("0.00123")  # float
    assert normalize_sz(2, 3) == D("2.000")  # int
    assert normalize_sz("1.001", 3) == D("1.001")  # str


def test_normalize_px_is_idempotent() -> None:
    # A price that came out of normalize_px must survive a second pass unchanged;
    # the wrapper may round a value that a caller already rounded.
    for raw, szd in [("97123.456789", 5), ("1234.56", 0), ("0.012345", 1)]:
        once = normalize_px(D(raw), szd)
        assert normalize_px(once, szd) == once


def test_normalize_px_btc_price_is_whole_dollars() -> None:
    # At ~$97k the 5-sig-fig rule already forces BTC prices to whole dollars; the
    # 1-decimal cap (6 - 5) only adds further constraint at lower prices where
    # sig-figs still allow a fraction.
    assert normalize_px(D("97123.4"), BTC_SZ_DECIMALS) == D("97123")


def test_normalize_px_rejects_non_positive() -> None:
    with pytest.raises(ValueError):
        normalize_px(D("0"), BTC_SZ_DECIMALS)
    with pytest.raises(ValueError):
        normalize_px(D("-1"), BTC_SZ_DECIMALS)


def test_normalize_px_rejects_non_finite() -> None:
    # Infinity slips past `<= 0` and the integer exception (inf == its own
    # to_integral_value); NaN would raise InvalidOperation. Reject both loudly.
    for bad in (D("Infinity"), D("-Infinity"), D("NaN"), float("inf"), float("nan")):
        with pytest.raises(ValueError):
            normalize_px(bad, BTC_SZ_DECIMALS)


def test_normalize_px_spot_allows_more_decimals() -> None:
    # is_spot raises MAX_DECIMALS to 8, so with szDecimals=0 a price may carry
    # up to 8 decimals where a perp caps at 6.
    assert normalize_px(D("0.00012345"), 0, is_spot=True) == D("0.00012345")
    assert normalize_px(D("0.00012345"), 0, is_spot=False) == D("0.000123")


# --- the grid check a venue runs before it sends an order --------------------


def test_require_on_grid_accepts_values_on_the_grid() -> None:
    # Trailing zeros are on the grid: the comparison is by value.
    require_on_grid("BTC", D("0.00030"), D("97123"), BTC_SZ_DECIMALS)


@pytest.mark.parametrize(
    "size, limit_px, match",
    [
        ("0.000301", "97123", "size 0.000301 is off the lot grid for BTC"),
        ("0.0003", "97123.4", "limit_px 97123.4 is off the tick grid for BTC"),
        # Both off: the size is named.
        ("0.000301", "97123.4", "size 0.000301 is off the lot grid for BTC"),
    ],
)
def test_require_on_grid_refuses_an_off_grid_value(
    size: str, limit_px: str, match: str
) -> None:
    with pytest.raises(ValueError, match=match):
        require_on_grid("BTC", D(size), D(limit_px), BTC_SZ_DECIMALS)
