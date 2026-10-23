"""The Hyper Core precompile stubs, read back through the SDK."""

from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

import pytest
from ipor_fusion import Call, Decimals, Multicall3, Web3Context
from ipor_fusion.hypercore import (
    USDC_TOKEN_INDEX,
    HyperCoreAccountMarginSummary,
    HyperCorePerpAssetInfo,
    HyperCorePosition,
    HyperCoreReader,
    HyperCoreSpotBalance,
    HyperCoreTokenIndex,
    HyperCoreTokenInfo,
    MarginTableId,
)
from web3 import Web3

from delta_neutral_alpha import hyperevm
from tests import core_precompiles
from tests.anvil import AnvilForkContainer
from tests.constants import TEST_WALLET

READER = HyperCoreReader()
# A stub ignores its input; any valid one will do.
ANY_PERP_INDEX = 0
NATIVE_PERP_DEX = 0
USDC_TOKEN = HyperCoreTokenIndex(USDC_TOKEN_INDEX)


@dataclass(frozen=True, slots=True)
class Case:
    """One stub: what to install, and the SDK read that must return it."""

    id: str
    install: Callable[[AnvilForkContainer, Any], None]
    value: Any
    read: Call[Any]


# Every field nonzero and distinct (bools True), so the fork's empty answer, a
# dropped field or two swapped fields cannot pass for the stubbed value.
POSITION = HyperCorePosition(
    szi=-12_345,
    entry_ntl=8_000_000_000,
    isolated_raw_usd=-7_000_000,
    leverage=5,
    is_isolated=True,
)
CASES = [
    Case(
        "position (0x800)",
        core_precompiles.install_position,
        POSITION,
        replace(
            READER.position(TEST_WALLET, ANY_PERP_INDEX),
            to=core_precompiles.POSITION_PRECOMPILE,
        ),
    ),
    Case(
        "position2 (0x813)",
        core_precompiles.install_position,
        POSITION,
        READER.position(TEST_WALLET, ANY_PERP_INDEX),
    ),
    Case(
        "spotBalance",
        core_precompiles.install_spot_balance,
        HyperCoreSpotBalance(total=160_000_000, hold=2_000_000, entry_ntl=3),
        READER.spot_balance(TEST_WALLET, USDC_TOKEN),
    ),
    Case(
        "withdrawable",
        core_precompiles.install_withdrawable,
        42_000_000,
        READER.withdrawable(TEST_WALLET),
    ),
    Case(
        "markPx",
        core_precompiles.install_mark_px,
        108_123,
        READER.mark_px(ANY_PERP_INDEX),
    ),
    Case(
        "oraclePx",
        core_precompiles.install_oracle_px,
        108_456,
        READER.oracle_px(ANY_PERP_INDEX),
    ),
    Case(
        "l1BlockNumber",
        core_precompiles.install_l1_block_number,
        777_888_999,
        READER.l1_block_number(),
    ),
    Case(
        "perpAssetInfo",
        core_precompiles.install_perp_asset_info,
        HyperCorePerpAssetInfo(
            coin="BTC",
            margin_table_id=MarginTableId(56),
            sz_decimals=Decimals(5),
            max_leverage=40,
            only_isolated=True,
        ),
        READER.perp_asset_info(ANY_PERP_INDEX),
    ),
    Case(
        "tokenInfo",
        core_precompiles.install_token_info,
        HyperCoreTokenInfo(
            name="USDC",
            spots=(1, 7),
            deployer_trading_fee_share=3,
            deployer=Web3.to_checksum_address("0x" + "12" * 20),
            evm_contract=hyperevm.USDC,
            sz_decimals=Decimals(6),
            wei_decimals=Decimals(8),
            evm_extra_wei_decimals=Decimals(-2),
        ),
        READER.token_info(USDC_TOKEN),
    ),
    Case(
        "accountMarginSummary",
        core_precompiles.install_account_margin_summary,
        HyperCoreAccountMarginSummary(
            account_value=-150_000_000,
            margin_used=30_000_000,
            ntl_pos=900_000_000,
            raw_usd=-1_000_000,
        ),
        READER.account_margin_summary(NATIVE_PERP_DEX, TEST_WALLET),
    ),
    Case(
        "coreUserExists",
        core_precompiles.install_core_user_exists,
        True,
        READER.core_user_exists(TEST_WALLET),
    ),
]
# The bools False and the fields at their types' bounds, which CASES avoids: a
# uint64 above the int64 range catches a signed decode, and as every SDK read
# declares its own output types, every read gets a case. Each shares a
# precompile with a CASES entry, so they stay out of the one-shot aggregate3
# test.
BOUND_CASES = [
    Case(
        "position2 (0x813), at the bounds",
        core_precompiles.install_position,
        HyperCorePosition(
            szi=2**63 - 1,
            entry_ntl=2**64 - 1,
            isolated_raw_usd=-(2**63),
            leverage=2**32 - 1,
            is_isolated=False,
        ),
        READER.position(TEST_WALLET, ANY_PERP_INDEX),
    ),
    Case(
        "spotBalance, at the bounds",
        core_precompiles.install_spot_balance,
        HyperCoreSpotBalance(total=2**64 - 1, hold=2**64 - 2, entry_ntl=2**64 - 3),
        READER.spot_balance(TEST_WALLET, USDC_TOKEN),
    ),
    Case(
        "withdrawable, at the bound",
        core_precompiles.install_withdrawable,
        2**64 - 1,
        READER.withdrawable(TEST_WALLET),
    ),
    Case(
        "markPx, at the bound",
        core_precompiles.install_mark_px,
        2**64 - 1,
        READER.mark_px(ANY_PERP_INDEX),
    ),
    Case(
        "oraclePx, at the bound",
        core_precompiles.install_oracle_px,
        2**64 - 1,
        READER.oracle_px(ANY_PERP_INDEX),
    ),
    Case(
        "l1BlockNumber, at the bound",
        core_precompiles.install_l1_block_number,
        2**64 - 1,
        READER.l1_block_number(),
    ),
    Case(
        "perpAssetInfo, at the bounds",
        core_precompiles.install_perp_asset_info,
        HyperCorePerpAssetInfo(
            coin="BTC",
            margin_table_id=MarginTableId(2**32 - 1),
            sz_decimals=Decimals(255),
            max_leverage=254,
            only_isolated=False,
        ),
        READER.perp_asset_info(ANY_PERP_INDEX),
    ),
    Case(
        "tokenInfo, at the bounds",
        core_precompiles.install_token_info,
        HyperCoreTokenInfo(
            name="USDC",
            spots=(2**64 - 1,),
            deployer_trading_fee_share=2**64 - 2,
            deployer=Web3.to_checksum_address("0x" + "12" * 20),
            evm_contract=hyperevm.USDC,
            sz_decimals=Decimals(255),
            wei_decimals=Decimals(254),
            evm_extra_wei_decimals=Decimals(-128),
        ),
        READER.token_info(USDC_TOKEN),
    ),
    Case(
        "accountMarginSummary, at the bounds",
        core_precompiles.install_account_margin_summary,
        HyperCoreAccountMarginSummary(
            account_value=-(2**63),
            margin_used=2**64 - 1,
            ntl_pos=2**64 - 2,
            raw_usd=2**63 - 1,
        ),
        READER.account_margin_summary(NATIVE_PERP_DEX, TEST_WALLET),
    ),
    Case(
        "coreUserExists, False",
        core_precompiles.install_core_user_exists,
        False,
        READER.core_user_exists(TEST_WALLET),
    ),
]


@pytest.mark.parametrize("size", [1, 0xFF, 0x100, 0xFFFF])
def test_the_prologue_operands_match_the_payload(size: int):
    payload = bytes([0xAB]) * size
    code = core_precompiles.constant_returner_code(payload)
    length = size.to_bytes(2, "big")
    assert code[1:3] == length, "CODECOPY length"
    assert code[9:11] == length, "RETURN size"
    assert code[4] == len(code) - size, "CODECOPY offset is not the payload's"
    assert code.endswith(payload)


def test_a_payload_too_long_for_push2_is_refused():
    with pytest.raises(ValueError, match="payload"):
        core_precompiles.constant_returner_code(b"\x00" * 0x10000)


def test_an_empty_payload_is_refused():
    # An empty return is what the fork gives without a stub.
    with pytest.raises(ValueError, match="payload"):
        core_precompiles.constant_returner_code(b"")


@pytest.mark.parametrize("case", CASES + BOUND_CASES, ids=lambda case: case.id)
def test_a_stub_answers_an_eth_call(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, restore_chain: None, case: Case
):
    case.install(anvil, case.value)
    assert case.read.call(alpha_ctx) == case.value


def test_the_stubs_answer_a_contract_call(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, restore_chain: None
):
    # The fuses STATICCALL the precompiles and Multicall3 CALLs them, which a
    # stub cannot tell apart: it writes no state. Raw aggregate3, not
    # Multicall3.aggregate: that one falls back to a plain eth_call per read
    # whose sub-call fails or returns nothing.
    for case in CASES:
        case.install(anvil, case.value)
    results = Multicall3(alpha_ctx).aggregate3([case.read for case in CASES])
    for case, (ok, data) in zip(CASES, results.call(alpha_ctx), strict=True):
        assert ok and data, f"{case.id}: the call failed or returned nothing"
        assert case.read.decode(data) == case.value, case.id


def test_reinstalling_a_stub_changes_its_answer(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, restore_chain: None
):
    read = READER.position(TEST_WALLET, ANY_PERP_INDEX)
    core_precompiles.install_position(anvil, POSITION)
    flat = replace(POSITION, szi=0, entry_ntl=0)
    core_precompiles.install_position(anvil, flat)
    for to in (
        core_precompiles.POSITION_PRECOMPILE,
        core_precompiles.POSITION2_PRECOMPILE,
    ):
        assert replace(read, to=to).call(alpha_ctx) == flat, to
