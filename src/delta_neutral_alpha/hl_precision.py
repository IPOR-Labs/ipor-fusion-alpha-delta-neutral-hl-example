"""Hyper Core order precision — tick/lot rounding.

Hyperliquid rejects an order whose price or size is off its grid ("Order has
invalid price" / invalid size), and the official SDK does NOT round for us:
`Exchange.order` passes values straight to `float_to_wire`, which only rejects
>8 decimal places -- looser than the venue's actual rule. So we round before
sending.

Canonical rules (https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size):

- price: at most 5 significant figures AND at most `MAX_DECIMALS - sz_decimals`
  decimal places, where `MAX_DECIMALS` is 6 for perps (`PERP_MAX_DECIMALS`)
  and 8 for spot;
  **integer prices are always valid** regardless of significant figures
  (123456 is valid, 12345.6 is not). Round significant figures FIRST, then
  decimals -- reversing the order is a shipped bug for prices in 1..10
  (CCXT #26132).
- size: floor-truncated to `sz_decimals` places (floor, never round up -- the
  safe direction, so a step never grows past the gap or available margin).

`sz_decimals` is per-asset and read from the `meta` info endpoint; it is a
caller argument here so this module stays pure and offline-testable.

The returned `Decimal` may carry trailing zeros (`2.000`). Do NOT serialize it
directly into a signed Hyperliquid action -- trailing zeros hash differently and
the exchange reports a misleading "account does not exist". Pass it through the
SDK's own float conversion (`float_to_wire` strips them), which is what the
wrapper's order path does.
"""

from __future__ import annotations

from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal

from ipor_fusion.hypercore import PERP_MAX_DECIMALS

Number = Decimal | int | str | float

_SPOT_MAX_DECIMALS = 8
_PRICE_SIG_FIGS = 5


def to_decimal(x: Number) -> Decimal:
    """Coerce to Decimal via str, so a float keeps its printed value rather than
    its binary approximation (`Decimal(0.1) != Decimal("0.1")`)."""
    return x if isinstance(x, Decimal) else Decimal(str(x))


def lot_step(sz_decimals: int) -> Decimal:
    """The smallest size increment for an asset: ``10 ** -sz_decimals``."""
    return Decimal(1).scaleb(-sz_decimals)


def check_sz_decimals(sz_decimals: int, upper: int) -> None:
    """Reject an out-of-range `sz_decimals` (a bad meta read) loudly, rather than
    let it drive `quantize` into a decimal.InvalidOperation or a wrong grid."""
    if not 0 <= sz_decimals <= upper:
        raise ValueError(f"sz_decimals must be in 0..{upper}; got {sz_decimals}")


def normalize_sz(size: Number, sz_decimals: int) -> Decimal:
    """Floor-truncate `size` to the asset's lot grid (`sz_decimals` places).

    Floor, not round: a size rounded UP could exceed the gap it is closing or
    the margin backing it. A size below one lot floors to 0 -- the caller treats
    that as dust."""
    # size takes no is_spot, so bound by the looser of the two caps (spot's 8).
    check_sz_decimals(sz_decimals, _SPOT_MAX_DECIMALS)
    size = to_decimal(size)
    if not size.is_finite():
        # NaN/Infinity would otherwise raise decimal.InvalidOperation from
        # quantize, not our clean ValueError.
        raise ValueError(f"size must be finite; got {size}")
    if size < 0:
        # Size is a magnitude here (side is carried separately); a negative means
        # an upstream sign bug, e.g. a signed szi passed in. Fail loud rather
        # than floor it toward zero into a plausible-but-wrong value.
        raise ValueError(f"size must be non-negative; got {size}")
    return size.quantize(lot_step(sz_decimals), rounding=ROUND_DOWN)


def normalize_px(price: Number, sz_decimals: int, is_spot: bool = False) -> Decimal:
    """Round `price` to Hyperliquid's tick grid: 5 significant figures, then at
    most ``MAX_DECIMALS - sz_decimals`` decimals. Integer prices pass through
    unchanged (always valid). Idempotent on an already-valid price.

    `sz_decimals` really is the *size* decimals, even for a price: HL has no
    separate price-decimals metadata, so a price's allowed decimals are derived
    from it (``MAX_DECIMALS - sz_decimals``).

    Rounds to the *nearest* tick, not toward either order side. A caller using
    the result as a marketable limit price should keep a slippage buffer wider
    than one tick, so the half-tick rounding can't land on the wrong side of the
    market."""
    max_total_decimals = _SPOT_MAX_DECIMALS if is_spot else PERP_MAX_DECIMALS
    check_sz_decimals(sz_decimals, max_total_decimals)
    px = to_decimal(price)
    if not px.is_finite():
        # Infinity would slip past the checks below (inf > 0, and
        # inf == inf.to_integral_value() takes the integer-exception branch);
        # NaN would raise decimal.InvalidOperation instead of our ValueError.
        raise ValueError(f"price must be finite; got {price}")
    if px <= 0:
        raise ValueError(f"price must be positive; got {px}")
    # Integer exception: always valid, and rounding to 5 sig figs would corrupt
    # it (123456 -> 123460). Must come before the sig-fig step.
    integral = px.to_integral_value()
    if px == integral:
        return integral

    # 5 significant figures: quantize to the place of the least significant
    # figure. adjusted() is the exponent of the most significant digit.
    sig_quant = Decimal(1).scaleb(px.adjusted() - (_PRICE_SIG_FIGS - 1))
    px = px.quantize(sig_quant, rounding=ROUND_HALF_EVEN)

    # price tick = 10**-(MAX_DECIMALS - sz_decimals) -- same 10**-n shape as a
    # lot step, so lot_step computes it (its argument here is price decimals).
    result = px.quantize(
        lot_step(max_total_decimals - sz_decimals), rounding=ROUND_HALF_EVEN
    )
    if result <= 0:
        # A price below the tick grid rounds to 0; a zero limit price would be
        # rejected by the venue (and is meaningless). Fail loud rather than emit
        # it. Unreachable at BTC prices, latent for a low-priced asset.
        raise ValueError(f"price {price} rounds below the tick grid to {result}")
    return result


def require_on_grid(
    coin: str, size: Decimal, limit_px: Decimal, sz_decimals: int
) -> None:
    """Raise `ValueError` unless a perp order's `size` and `limit_px` are
    already on the venue grid, i.e. `normalize_sz` / `normalize_px` leave them
    unchanged. A venue calls this before it sends an order, so an off-grid
    value is refused, never floored into an order the caller did not ask
    for."""
    rounded_size = normalize_sz(size, sz_decimals)
    rounded_px = normalize_px(limit_px, sz_decimals)
    if rounded_size != size:
        raise ValueError(
            f"size {size} is off the lot grid for {coin} "
            f"(szDecimals={sz_decimals}); normalize_sz gives {rounded_size}"
        )
    if rounded_px != limit_px:
        raise ValueError(
            f"limit_px {limit_px} is off the tick grid for {coin} "
            f"(szDecimals={sz_decimals}); normalize_px gives {rounded_px}"
        )
