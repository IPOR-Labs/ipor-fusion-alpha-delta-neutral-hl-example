"""What `provision` sets up for market 55: `HyperCoreGuards` (the limits and
their read-back) and the pre-hook wiring."""

from decimal import Decimal

import pytest
from eth_utils.abi import function_signature_to_4byte_selector
from ipor_fusion.hypercore import (
    USDC_TOKEN_INDEX,
    HyperCoreAsset,
    HyperCoreConfigKey,
    HyperCoreSubstrates,
)

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.provisioning import (
    HYPERCORE_PRE_HOOKS,
    HyperCoreGuards,
    order_cap_usd6,
)

CAPITAL_FLOW = hyperevm.HYPERCORE_CAPITAL_FLOW_PRE_HOOK
PENDING_ACTION = hyperevm.HYPERCORE_PENDING_ACTION_PRE_HOOK
# Each PlasmaVault function the market-55 pre-hooks guard, with its hook.
EXPECTED_PRE_HOOKS = (
    ("execute((address,bytes)[])", PENDING_ACTION),
    ("updateMarketsBalances(uint256[])", PENDING_ACTION),
    ("deposit(uint256,address)", CAPITAL_FLOW),
    ("depositWithPermit(uint256,address,uint256,uint8,bytes32,bytes32)", CAPITAL_FLOW),
    ("mint(uint256,address)", CAPITAL_FLOW),
    ("withdraw(uint256,address,address)", CAPITAL_FLOW),
    ("redeem(uint256,address,address)", CAPITAL_FLOW),
    ("redeemFromRequest(uint256,address,address)", CAPITAL_FLOW),
)

GUARDS = HyperCoreGuards(expected_tvl_usd6=160_000_000, max_order_usd6=50_000_000)
BTC = hyperevm.BTC_PERP_ASSET


def test_pre_hooks_guard_each_function_with_its_hook():
    """Pinned to signatures: `provision` wires, and `verify` checks, whatever
    the SDK's wiring lists, so a selector it dropped or swapped would pass
    both."""
    wired = dict(
        zip(HYPERCORE_PRE_HOOKS.selectors, HYPERCORE_PRE_HOOKS.implementations)
    )
    assert wired == {
        function_signature_to_4byte_selector(signature): hook
        for signature, hook in EXPECTED_PRE_HOOKS
    }
    # No selector listed twice, which the dict above would hide.
    assert len(HYPERCORE_PRE_HOOKS.selectors) == len(EXPECTED_PRE_HOOKS)


def test_order_cap_is_two_steps():
    assert order_cap_usd6(Decimal(25)) == 50_000_000


def test_order_cap_rounds_up():
    # Rounded down, the cap would refuse a full step by a micro-dollar.
    assert order_cap_usd6(Decimal("25.0000001")) == 50_000_001


def test_nav_jump_floor_is_one_percent_of_v():
    assert GUARDS.nav_jump_floor_usd6 == 1_600_000


def test_substrates_encode_each_guard_from_its_own_number():
    """Pinned to literals: `verify` compares a vault with the set this
    builds, so a guard fed from the wrong number would pass it."""
    assert set(GUARDS.substrates()) == {
        HyperCoreSubstrates.spot_token(USDC_TOKEN_INDEX, hyperevm.USDC),
        HyperCoreSubstrates.perp_market(BTC, 50_000_000),
        HyperCoreSubstrates.perp_position_cap(BTC, 160_000_000),
        HyperCoreSubstrates.config(
            HyperCoreConfigKey.MAX_USD_CLASS_TRANSFER_USD6, 160_000_000
        ),
        HyperCoreSubstrates.config(HyperCoreConfigKey.NAV_JUMP_FLOOR_USD6, 1_600_000),
    }
    assert len(GUARDS.substrates()) == 5


@pytest.mark.parametrize(
    ("expected_tvl_usd6", "max_order_usd6", "message"),
    [
        (999_999, 1, "at least \\$1"),
        (1_000_000, 0, "must be positive"),
        (10_000_000, 10_000_001, "above the position cap"),
        # The SDK's 88-bit cap field, checked at construction.
        (1 << 88, 50_000_000, "max_position_notional_usd6"),
    ],
)
def test_guards_refuse(expected_tvl_usd6: int, max_order_usd6: int, message: str):
    with pytest.raises(ValueError, match=message):
        HyperCoreGuards(
            expected_tvl_usd6=expected_tvl_usd6, max_order_usd6=max_order_usd6
        )


def test_guards_read_back_from_their_substrates():
    assert HyperCoreGuards.read_back(GUARDS.substrates()) == GUARDS


def test_read_back_ignores_the_order():
    assert HyperCoreGuards.read_back(GUARDS.substrates()[::-1]) == GUARDS


def test_read_back_ignores_another_asset():
    eth = HyperCoreSubstrates.perp_market(HyperCoreAsset(1), 1_000_000)
    assert HyperCoreGuards.read_back([*GUARDS.substrates(), eth]) == GUARDS


def test_read_back_skips_an_undecodable_substrate():
    # Type tag 0xFF is no HyperCore substrate; the fuses reject it, so it
    # cannot stand in for a cap.
    garbage = b"\xff" + b"\x00" * 31
    assert HyperCoreGuards.read_back([*GUARDS.substrates(), garbage]) == GUARDS


ORDER_CAP = HyperCoreSubstrates.perp_market(BTC, 50_000_000)
POSITION_CAP = HyperCoreSubstrates.perp_position_cap(BTC, 160_000_000)


@pytest.mark.parametrize(
    ("granted", "message"),
    [
        (
            [s for s in GUARDS.substrates() if s != ORDER_CAP],
            "expected one BTC PerpMarket, found 0",
        ),
        (
            [*GUARDS.substrates(), HyperCoreSubstrates.perp_market(BTC, 1_000_000)],
            "expected one BTC PerpMarket, found 2",
        ),
        (
            [s for s in GUARDS.substrates() if s != POSITION_CAP],
            "expected one BTC PerpPositionCap, found 0",
        ),
        (
            [*GUARDS.substrates(), HyperCoreSubstrates.perp_position_cap(BTC, 1)],
            "expected one BTC PerpPositionCap, found 2",
        ),
        (
            [
                HyperCoreSubstrates.perp_market(BTC, 1),
                HyperCoreSubstrates.perp_position_cap(BTC, 999_999),
            ],
            "at least \\$1",
        ),
        (
            [
                HyperCoreSubstrates.perp_market(BTC, 10_000_001),
                HyperCoreSubstrates.perp_position_cap(BTC, 10_000_000),
            ],
            "above the position cap",
        ),
    ],
)
def test_read_back_says_why_it_refuses(granted: list[bytes], message: str):
    with pytest.raises(ValueError, match=message):
        HyperCoreGuards.read_back(granted)
