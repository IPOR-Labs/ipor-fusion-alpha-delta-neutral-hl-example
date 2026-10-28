"""The Core venue protocol's value objects and network config -- pure, no Core."""

from decimal import Decimal

import pytest

from delta_neutral_alpha.core_venue import (
    MAINNET_API_URL,
    TESTNET_API_URL,
    NetworkConfig,
    SentOrder,
    VenuePerpPosition,
    cloid_hex,
)


def test_network_config_constructors() -> None:
    main = NetworkConfig.mainnet()
    test = NetworkConfig.testnet()
    assert main.is_mainnet is True
    assert main.api_url == MAINNET_API_URL
    assert test.is_mainnet is False
    assert test.api_url == TESTNET_API_URL


def test_network_config_rejects_mismatch() -> None:
    # is_mainnet out of step with api_url is the documented footgun (signs to
    # the wrong address); a raw pair must match a known endpoint.
    with pytest.raises(ValueError):
        NetworkConfig(api_url=MAINNET_API_URL, is_mainnet=False)
    with pytest.raises(ValueError):
        NetworkConfig(api_url=TESTNET_API_URL, is_mainnet=True)
    with pytest.raises(ValueError):
        NetworkConfig(api_url="http://api.hyperliquid.xyz", is_mainnet=True)


def _position(
    szi: str,
    liquidation_px: Decimal | None = Decimal("120000"),
    entry_px: Decimal = Decimal("97000"),
    margin_used: Decimal = Decimal("100"),
    position_value: Decimal = Decimal("970"),
    leverage: int = 20,
) -> VenuePerpPosition:
    return VenuePerpPosition(
        coin="BTC",
        szi=Decimal(szi),
        entry_px=entry_px,
        margin_used=margin_used,
        position_value=position_value,
        liquidation_px=liquidation_px,
        leverage=leverage,
        is_cross=True,
    )


def test_venue_perp_position_short_and_long() -> None:
    short = _position("-0.01")
    assert short.is_short
    assert short.size_abs == Decimal("0.01")
    long = _position("0.01")
    assert not long.is_short
    assert long.size_abs == Decimal("0.01")


def test_venue_perp_position_allows_none_liquidation_px() -> None:
    assert _position("-0.01", liquidation_px=None).liquidation_px is None


def test_venue_perp_position_rejects_flat() -> None:
    # A flat position is represented as None, never a zero-size VenuePerpPosition.
    with pytest.raises(ValueError):
        _position("0")


def test_venue_perp_position_rejects_negative_value_or_margin() -> None:
    # position_value / margin_used are non-negative magnitudes; a negative is a
    # wrapper parse bug and must fail loud.
    with pytest.raises(ValueError):
        _position("-0.01", position_value=Decimal("-1"))
    with pytest.raises(ValueError):
        _position("-0.01", margin_used=Decimal("-1"))


def test_venue_perp_position_rejects_bad_prices() -> None:
    # entry_px and liquidation_px are strictly positive on the venue; reject
    # both bounds (zero and negative) of each -- a non-positive is a parse bug.
    with pytest.raises(ValueError):
        _position("-0.01", entry_px=Decimal("0"))
    with pytest.raises(ValueError):
        _position("-0.01", entry_px=Decimal("-1"))
    with pytest.raises(ValueError):
        _position("-0.01", liquidation_px=Decimal("0"))
    with pytest.raises(ValueError):
        _position("-0.01", liquidation_px=Decimal("-1"))


def test_venue_perp_position_accepts_leverage_one() -> None:
    # The valid side of the boundary: 1x is the lowest real leverage.
    assert _position("-0.01", leverage=1).leverage == 1


@pytest.mark.parametrize("leverage", [0, -1, 20.0, True])
def test_venue_perp_position_rejects_a_bad_leverage(leverage: object) -> None:
    # A position on the venue is held at 1x or more, as a plain integer; anything
    # else is a wrapper parse bug.
    with pytest.raises(ValueError, match="leverage"):
        _position("-0.01", leverage=leverage)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("cloid", "expected"),
    [(1, "0x" + "0" * 31 + "1"), (2**128 - 1, "0x" + "f" * 32)],
)
def test_cloid_hex_is_how_core_shows_a_cloid(cloid: int, expected: str) -> None:
    assert cloid_hex(cloid) == expected


@pytest.mark.parametrize("cloid", [0, -1, 2**128, 1.0, True])
def test_sent_order_rejects_a_cloid_the_fuse_refuses(cloid: object) -> None:
    # The fuse takes a uint128 and reads 0 as "no cloid".
    with pytest.raises(ValueError, match="cloid"):
        SentOrder(cloid=cloid, tx_hash=None, gas_used=None)  # type: ignore[arg-type]


def test_sent_order_rejects_a_float_gas() -> None:
    with pytest.raises(ValueError, match="gas_used"):
        SentOrder(cloid=1, tx_hash="0x01", gas_used=400_000.0)  # type: ignore[arg-type]
