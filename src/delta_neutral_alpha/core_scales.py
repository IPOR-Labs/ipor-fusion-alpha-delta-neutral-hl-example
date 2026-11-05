"""Hyper Core's fixed-point scales as seen from HyperEVM -- `Decimal` to `int`
and back.

The Core read precompiles (`ipor_fusion.readers.hypercore.HyperCoreReader`)
and the order fuse (`ipor_fusion.fuses.hypercore.HyperCoreOrderFuse.enter`)
take and return integers, each on its own scale (the constants are the
SDK's, from `ipor_fusion.hypercore`):

- order `sz` and `limit_px`: 8 decimals (`ORDER_DECIMALS`);
- perp mark and oracle price: ``PERP_MAX_DECIMALS - sz_decimals`` (6 -
  `sz_decimals`) decimals (`perp_px_decimals`; BTC: 1);
- position `szi`: `sz_decimals` decimals, signed (negative for a short);
- USD (`accountValue`, `marginUsed`, `entryNtl`): 6 decimals (`USD6_DECIMALS`);
- spot balance (`spotBalance`'s `total`): the token's `weiDecimals`, from
  `tokenInfo` (USDC: 8).

Converting an order value to an integer raises on a value off the scale,
never rounds: rounding to the venue's grid is `hl_precision`'s job, and every
value on that grid fits the order scale exactly. A USD amount to move
(`usd6_floor`) is floored instead, so the move asks for at most what the
source holds (Core spot USDC has 8 decimals).
"""

from __future__ import annotations

from decimal import Decimal
from fractions import Fraction

from ipor_fusion import Decimals
from ipor_fusion.hypercore import (
    ORDER_DECIMALS,
    PERP_MAX_DECIMALS,
    USD6_DECIMALS,
    perp_px_decimals,
)

from delta_neutral_alpha.hl_precision import check_sz_decimals


def _to_order_int(value: Decimal, what: str) -> int:
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{what} must be positive and finite; got {value}")
    # Fraction is exact; Decimal.scaleb would round to the context's precision.
    scaled = Fraction(value) * 10**ORDER_DECIMALS
    if scaled.denominator != 1:
        raise ValueError(
            f"{what} {value} has more than {ORDER_DECIMALS} decimals; "
            "round it with hl_precision first"
        )
    return int(scaled)


def order_sz_int(sz: Decimal) -> int:
    """An order size (coin units, on the lot grid) as the order fuse's `sz`."""
    return _to_order_int(sz, "order size")


def order_px_int(px: Decimal) -> int:
    """An order limit price (on the tick grid) as the order fuse's `limit_px`."""
    return _to_order_int(px, "limit price")


def perp_px_from_raw(raw: int, sz_decimals: int) -> Decimal:
    """A perp mark or oracle price from its precompile integer.

    A non-positive price raises: an empty or unknown market reads as 0, which
    must not pass for a price."""
    decimals = perp_px_decimals(Decimals(sz_decimals))
    if raw <= 0:
        raise ValueError(f"price must be positive; got raw {raw}")
    return Decimal(raw).scaleb(-decimals)


def szi_from_raw(raw: int, sz_decimals: int) -> Decimal:
    """A perp position's signed size (coin units) from the precompile's `szi`."""
    check_sz_decimals(sz_decimals, PERP_MAX_DECIMALS)
    return Decimal(raw).scaleb(-sz_decimals)


def usd_from_raw(raw: int) -> Decimal:
    """A USD amount from a precompile integer (`USD6_DECIMALS`); keeps the
    sign."""
    return Decimal(raw).scaleb(-USD6_DECIMALS)


def usd6_floor(usd: Decimal | Fraction) -> int:
    """A USD amount as an integer at `USD6_DECIMALS`, floored. 0 is a valid
    result: whether it may be sent is the caller's (or the fuse's) call."""
    if (isinstance(usd, Decimal) and not usd.is_finite()) or usd < 0:
        raise ValueError(f"USD amount must be non-negative and finite; got {usd}")
    # Fraction is exact; Decimal.scaleb would round to the context's precision.
    return int(Fraction(usd) * 10**USD6_DECIMALS)


def spot_from_raw(raw: int, wei_decimals: int) -> Decimal:
    """A Core spot balance in token units, from its precompile integer in the
    token's Core wei (`weiDecimals`)."""
    return Decimal(raw).scaleb(-wei_decimals)


def entry_px_from_raw(entry_ntl: int, szi_raw: int, sz_decimals: int) -> Decimal:
    """A perp position's entry price from the position precompile: its
    `entryNtl` (USD) over the size it was entered at. A flat position has no
    entry price, so a zero `szi_raw` raises."""
    if szi_raw == 0:
        raise ValueError("a flat position has no entry price")
    return usd_from_raw(entry_ntl) / abs(szi_from_raw(szi_raw, sz_decimals))
