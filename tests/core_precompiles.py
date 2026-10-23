"""Hyper Core read precompiles, stubbed with ``anvil_setCode``.

On mainnet, the addresses ``0x800``-``0x813`` answer reads of Core state; on
the fork they are empty accounts, so a read returns no data. Each stub is
hand-assembled runtime bytecode, as in ``tests/price_feed.py``, that answers
EVERY call with one constant ABI-encoded payload, whatever the input. So a
stub reports the same value for every user, token or market, and a test
changes it by installing the stub again (e.g. a position after an order).

Layouts and names are those of ``HyperCoreLib`` in the market-55 contracts,
which decodes the same bytes inside the fuses. They are written out here
rather than taken from the SDK, so that ``tests/test_core_precompiles.py``,
which reads the stubs back through the SDK's ``HyperCoreReader``, checks the
SDK against them.

Test-only – never import outside ``tests/``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from eth_abi.abi import encode
from eth_typing import ChecksumAddress
from ipor_fusion.hypercore import (
    HyperCoreAccountMarginSummary,
    HyperCorePerpAssetInfo,
    HyperCorePosition,
    HyperCoreSpotBalance,
    HyperCoreTokenInfo,
)
from web3 import Web3

from tests.anvil import AnvilForkContainer


def _precompile(index: int) -> ChecksumAddress:
    return Web3.to_checksum_address(f"0x{index:040x}")


# The contracts read a native perp market's position from 0x800 and a HIP-3
# one from 0x813; the SDK reads every position from 0x813.
POSITION_PRECOMPILE = _precompile(0x800)
POSITION2_PRECOMPILE = _precompile(0x813)
SPOT_BALANCE_PRECOMPILE = _precompile(0x801)
WITHDRAWABLE_PRECOMPILE = _precompile(0x803)
MARK_PX_PRECOMPILE = _precompile(0x806)
ORACLE_PX_PRECOMPILE = _precompile(0x807)
L1_BLOCK_NUMBER_PRECOMPILE = _precompile(0x809)
PERP_ASSET_INFO_PRECOMPILE = _precompile(0x80A)
TOKEN_INFO_PRECOMPILE = _precompile(0x80C)
ACCOUNT_MARGIN_SUMMARY_PRECOMPILE = _precompile(0x80F)
CORE_USER_EXISTS_PRECOMPILE = _precompile(0x810)

_POSITION_TYPES = ["int64", "uint64", "int64", "uint32", "bool"]
_SPOT_BALANCE_TYPES = ["uint64", "uint64", "uint64"]
_ACCOUNT_MARGIN_SUMMARY_TYPES = ["int64", "uint64", "uint64", "int64"]
# Structs with dynamic members: Solidity decodes them as one tuple, with a
# leading offset word.
_PERP_ASSET_INFO_TYPES = ["(string,uint32,uint8,uint8,bool)"]
_TOKEN_INFO_TYPES = ["(string,uint64[],uint64,address,address,uint8,uint8,int8)"]

_MAX_PAYLOAD_SIZE = 0xFFFF  # PUSH2 operands below

# Return the trailing payload verbatim, whatever the calldata. As in
# tests/price_feed.py, but with PUSH2 lengths: tokenInfo's payload can exceed
# 255 bytes.
_PROLOGUE_LENGTH = 14  # asserted below; it is also the payload's code offset


def _prologue(size: int) -> bytes:
    hi, lo = divmod(size, 0x100)
    return bytes(
        [
            0x61, hi, lo,            # PUSH2  length
            0x60, _PROLOGUE_LENGTH,  # PUSH1  code offset of the payload
            0x60, 0x00,              # PUSH1  memory destination
            0x39,                    # CODECOPY  payload -> memory[0:size]
            0x61, hi, lo,            # PUSH2  size
            0x60, 0x00,              # PUSH1   memory offset
            0xF3,                    # RETURN   memory[0:size]
        ]
    )  # fmt: skip


assert len(_prologue(0)) == _PROLOGUE_LENGTH, "payload code offset is wrong"


def constant_returner_code(payload: bytes) -> bytes:
    """Runtime bytecode that returns ``payload`` to every call."""
    if not 0 < len(payload) <= _MAX_PAYLOAD_SIZE:
        raise ValueError(
            f"payload must be 1 to {_MAX_PAYLOAD_SIZE} bytes, got {len(payload)}"
        )
    return _prologue(len(payload)) + payload


def _install(
    anvil: AnvilForkContainer,
    precompile: ChecksumAddress,
    types: list[str],
    values: Sequence[Any],
) -> None:
    anvil.set_code(precompile, constant_returner_code(encode(types, list(values))))


def install_position(anvil: AnvilForkContainer, position: HyperCorePosition) -> None:
    """Stub both position precompiles with ``position``: the contracts read
    a native market's from 0x800, the SDK reads every one from 0x813."""
    values = (
        position.szi,
        position.entry_ntl,
        position.isolated_raw_usd,
        position.leverage,
        position.is_isolated,
    )
    for precompile in (POSITION_PRECOMPILE, POSITION2_PRECOMPILE):
        _install(anvil, precompile, _POSITION_TYPES, values)


def install_spot_balance(
    anvil: AnvilForkContainer, balance: HyperCoreSpotBalance
) -> None:
    _install(
        anvil,
        SPOT_BALANCE_PRECOMPILE,
        _SPOT_BALANCE_TYPES,
        (balance.total, balance.hold, balance.entry_ntl),
    )


def install_withdrawable(anvil: AnvilForkContainer, raw_usd: int) -> None:
    """``raw_usd`` has 6 decimals, as on Core."""
    _install(anvil, WITHDRAWABLE_PRECOMPILE, ["uint64"], (raw_usd,))


def install_mark_px(anvil: AnvilForkContainer, raw_px: int) -> None:
    """``raw_px`` has ``6 - szDecimals`` decimals, as on Core."""
    _install(anvil, MARK_PX_PRECOMPILE, ["uint64"], (raw_px,))


def install_oracle_px(anvil: AnvilForkContainer, raw_px: int) -> None:
    """``raw_px`` has ``6 - szDecimals`` decimals, as on Core."""
    _install(anvil, ORACLE_PX_PRECOMPILE, ["uint64"], (raw_px,))


def install_l1_block_number(anvil: AnvilForkContainer, block: int) -> None:
    _install(anvil, L1_BLOCK_NUMBER_PRECOMPILE, ["uint64"], (block,))


def install_perp_asset_info(
    anvil: AnvilForkContainer, info: HyperCorePerpAssetInfo
) -> None:
    struct = (
        info.coin,
        info.margin_table_id,
        info.sz_decimals,
        info.max_leverage,
        info.only_isolated,
    )
    _install(anvil, PERP_ASSET_INFO_PRECOMPILE, _PERP_ASSET_INFO_TYPES, (struct,))


def install_token_info(anvil: AnvilForkContainer, info: HyperCoreTokenInfo) -> None:
    struct = (
        info.name,
        list(info.spots),
        info.deployer_trading_fee_share,
        info.deployer,
        info.evm_contract,
        info.sz_decimals,
        info.wei_decimals,
        info.evm_extra_wei_decimals,
    )
    _install(anvil, TOKEN_INFO_PRECOMPILE, _TOKEN_INFO_TYPES, (struct,))


def install_account_margin_summary(
    anvil: AnvilForkContainer, summary: HyperCoreAccountMarginSummary
) -> None:
    _install(
        anvil,
        ACCOUNT_MARGIN_SUMMARY_PRECOMPILE,
        _ACCOUNT_MARGIN_SUMMARY_TYPES,
        (summary.account_value, summary.margin_used, summary.ntl_pos, summary.raw_usd),
    )


def install_core_user_exists(anvil: AnvilForkContainer, exists: bool) -> None:
    _install(anvil, CORE_USER_EXISTS_PRECOMPILE, ["bool"], (exists,))
