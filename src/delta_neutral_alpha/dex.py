"""Uniswap-V3-style DEX calldata encoders -- swap-path packing and `exactInput`
calldata -- plus `read_executor`, which reads the universal swapper fuse's
executor address.
"""

from __future__ import annotations

from eth_abi.abi import encode
from eth_typing import ChecksumAddress
from eth_utils.abi import function_signature_to_4byte_selector
from ipor_fusion import Call, Web3Context
from ipor_fusion.core.contract import ContractWrapper
from web3 import Web3

_EXACT_INPUT_SIGNATURE = "exactInput((bytes,address,uint256,uint256,uint256))"


def encode_path(tokens: list[ChecksumAddress], fees: list[int]) -> bytes:
    """Uniswap V3 multi-hop path: token(20) | fee(3) | token(20) | ... .

    `fees[i]` is the pool between `tokens[i]` and `tokens[i+1]`. Requires at
    least two tokens (one hop) -- a single-token "path" would silently encode
    as a valid-looking 20-byte no-op, and each token must be a real 20-byte
    address -- a bad address constant otherwise fails deep in the router with
    an opaque revert instead of here.
    """
    if len(tokens) < 2:
        raise ValueError(f"path needs at least 2 tokens (1 hop), got {len(tokens)}")
    if len(tokens) != len(fees) + 1:
        raise ValueError(
            f"{len(tokens)} tokens need {len(tokens) - 1} fees (one per hop), "
            f"got {len(fees)}"
        )
    token_bytes = []
    for token in tokens:
        raw = bytes.fromhex(token.removeprefix("0x"))
        if len(raw) != 20:
            raise ValueError(f"not a 20-byte address: {token}")
        token_bytes.append(raw)
    parts = [token_bytes[0]]
    for fee, raw in zip(fees, token_bytes[1:]):
        parts.append(fee.to_bytes(3, "big"))
        parts.append(raw)
    return b"".join(parts)


def exact_input_calldata(
    path: bytes,
    recipient: ChecksumAddress,
    deadline: int,
    amount_in: int,
    amount_out_minimum: int,
) -> bytes:
    """`exactInput((bytes,address,uint256,uint256,uint256))` calldata.

    Project X = SwapRouter V1 dialect (deadline-in-struct), confirmed by
    bytecode. Returns raw calldata bytes, not a `Call` -- a calldata-only
    builder has no unsent `Call` object to mis-`.send()`.
    """
    selector = function_signature_to_4byte_selector(_EXACT_INPUT_SIGNATURE)
    encoded = encode(
        ["(bytes,address,uint256,uint256,uint256)"],
        [(path, recipient, deadline, amount_in, amount_out_minimum)],
    )
    return selector + encoded


class _UniversalTokenSwapperFuseView(ContractWrapper):
    """The one contract read outside the SDK (AGENTS.md, "Implementation
    policy"): the pinned `ipor_fusion` has no getter for the fuse's
    `EXECUTOR()`. Once a release has one, use it instead."""

    def executor(self) -> Call[ChecksumAddress]:
        # public immutable EXECUTOR, set in the fuse's constructor -- one per
        # fuse deployment, shared by every vault using it.
        return self._view(
            "EXECUTOR()", output_types=["address"], decoder=Web3.to_checksum_address
        )


def read_executor(ctx: Web3Context, fuse: ChecksumAddress) -> ChecksumAddress:
    """The swap's `recipient` must be this address, which then sweeps
    proceeds back to the vault."""
    return _UniversalTokenSwapperFuseView(fuse).executor().call(ctx)
