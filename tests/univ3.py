"""Minimal Uniswap V3 pool reads (Project X is a V3 fork).

Used to derive the sandbox's UBTC price feed from the very pools a swap
executes against. The fork tracks HEAD, so a hardcoded BTC price would drift
out of every tolerance within days, and a feed disagreeing with the pools
would make the vault's on-chain 1% value cap fire on healthy swaps.

Test-only — never import outside ``tests/``.
"""

from __future__ import annotations

from fractions import Fraction

from eth_typing import ChecksumAddress
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.contract import Call, ContractWrapper
from web3 import Web3

ZERO_ADDRESS = Web3.to_checksum_address("0x" + "00" * 20)

# slot0() packs price, tick and observation/protocol-fee bookkeeping.
_SLOT0_TYPES = ["uint160", "int24", "uint16", "uint16", "uint16", "uint8", "bool"]


class UniswapV3Factory(ContractWrapper):
    def get_pool(
        self, token_a: ChecksumAddress, token_b: ChecksumAddress, fee: int
    ) -> Call[ChecksumAddress]:
        return self._view(
            "getPool(address,address,uint24)",
            token_a,
            token_b,
            fee,
            output_types=["address"],
            decoder=Web3.to_checksum_address,
        )


class UniswapV3Pool(ContractWrapper):
    def token0(self) -> Call[ChecksumAddress]:
        return self._view(
            "token0()", output_types=["address"], decoder=Web3.to_checksum_address
        )

    def sqrt_price_x96(self) -> Call[int]:
        return self._view(
            "slot0()", output_types=_SLOT0_TYPES, decoder=lambda values: values[0]
        )


class UniswapV3Router(ContractWrapper):
    """SwapRouter V1 (deadline-in-struct) — Project X's dialect, confirmed by
    its bytecode: exactInput/exactInputSingle selectors present, the
    deadline-less Router02 selectors absent."""

    def exact_input(
        self,
        path: bytes,
        recipient: ChecksumAddress,
        deadline: int,
        amount_in: int,
        amount_out_minimum: int,
    ) -> Call[None]:
        return self._write(
            "exactInput((bytes,address,uint256,uint256,uint256))",
            (path, recipient, deadline, amount_in, amount_out_minimum),
        )


def encode_path(tokens: list[ChecksumAddress], fees: list[int]) -> bytes:
    """Uniswap V3 multi-hop path: token(20) | fee(3) | token(20) | ... .

    `fees[i]` is the pool between `tokens[i]` and `tokens[i+1]`.
    """
    if len(tokens) != len(fees) + 1:
        raise ValueError(
            f"{len(tokens)} tokens need {len(tokens) - 1} fees (one per hop), "
            f"got {len(fees)}"
        )
    parts = [bytes.fromhex(tokens[0].removeprefix("0x"))]
    for fee, token in zip(fees, tokens[1:]):
        parts.append(fee.to_bytes(3, "big"))
        parts.append(bytes.fromhex(token.removeprefix("0x")))
    return b"".join(parts)


def spot_price(
    ctx: Web3Context,
    factory: ChecksumAddress,
    base: ChecksumAddress,
    quote: ChecksumAddress,
    fee: int,
    base_decimals: int,
    quote_decimals: int,
) -> Fraction:
    """Pool mid price: `quote` per one `base`, both in human units.

    Exact rather than float — the result is scaled into a price feed, where a
    rounding artifact is indistinguishable from a real misconfiguration. Mid
    price ignores depth, so it values holdings but must NOT be used as a quote
    when sizing a trade.
    """
    pool_address = UniswapV3Factory(ctx, factory).get_pool(base, quote, fee).call()
    if pool_address == ZERO_ADDRESS:
        raise LookupError(f"no pool for {base}/{quote} at fee {fee} on {factory}")

    pool = UniswapV3Pool(ctx, pool_address)
    sqrt_price = pool.sqrt_price_x96().call()
    # sqrtPriceX96^2 / 2^192 = token1 raw units per one token0 raw unit
    raw = Fraction(sqrt_price * sqrt_price, 1 << 192)
    if pool.token0().call() != base:
        raw = 1 / raw
    return raw * Fraction(10**base_decimals, 10**quote_decimals)
