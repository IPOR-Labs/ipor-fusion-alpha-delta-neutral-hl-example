"""First end-to-end swap through the universal token swapper (market 1202):
USDC -> UBTC, routed USDC -0.05%-> WHYPE -0.3%-> UBTC on Project X."""

from fractions import Fraction

import pytest
from ipor_fusion import (
    Amount,
    UniversalTokenSwapperAbi,
    UniversalTokenSwapperFuse,
    Web3Context,
)

from tests import hyperevm, swapper_fuse, univ3
from tests.conftest import Sandbox, latest_timestamp, usdc_per_ubtc

AMOUNT_IN = Amount(10_000 * 10**hyperevm.USDC_DECIMALS)
DEADLINE_BUFFER_SECONDS = 1200

# No real quote yet (needs Project X's QuoterV2, address not scouted), so the
# off-chain floor is 0 here. The vault's on-chain USD value cap
# (hyperevm.SLIPPAGE_WAD, 1%) is *expected* to guard the swap, but this test
# does not exercise it firing -- a negative test for that is deferred. This
# proves the path end-to-end, not the cap.
MIN_AMOUNT_OUT = Amount(0)

# Fork runs at 30M gas; HyperEVM small blocks cap near 2M. Ceiling set below
# 2M so a regression is caught with room to react.
GAS_CEILING = 1_600_000

# Realized fill vs the pool mid price. A swap always pays fee + impact, so it
# fills a little under mid (measured ~0.4% at this size); the band is wide
# enough to absorb that plus fork-block-to-block liquidity drift, yet tight
# enough to catch a wrong pool or fee tier, which miss by tens of percent.
MID_PRICE_BAND = Fraction(5, 100)


@pytest.mark.usefixtures("restore_chain")  # revert the swap; keep the sandbox pristine
def test_swap_usdc_to_ubtc(funded_sandbox: Sandbox, alpha_ctx: Web3Context):
    vault = funded_sandbox.vault
    vault_address = funded_sandbox.instance.plasma_vault

    executor = swapper_fuse.read_executor(alpha_ctx, hyperevm.SWAPPER_FUSE)
    path = univ3.encode_path(
        [hyperevm.USDC, hyperevm.WHYPE, hyperevm.UBTC],
        [hyperevm.FEE_USDC_WHYPE, hyperevm.FEE_WHYPE_UBTC],
    )
    router = univ3.UniswapV3Router(alpha_ctx, hyperevm.PROJECTX_ROUTER)
    swap_calldata = router.exact_input(
        path=path,
        recipient=executor,  # the executor sweeps proceeds back to the vault
        deadline=latest_timestamp(alpha_ctx) + DEADLINE_BUFFER_SECONDS,
        amount_in=AMOUNT_IN,
        amount_out_minimum=MIN_AMOUNT_OUT,
    ).calldata

    fuse = UniversalTokenSwapperFuse(
        hyperevm.SWAPPER_FUSE, abi=UniversalTokenSwapperAbi.MIN_AMOUNT_OUT
    )
    action = fuse.swap(
        token_in=hyperevm.USDC,
        token_out=hyperevm.UBTC,
        amount_in=AMOUNT_IN,
        targets=[hyperevm.USDC, hyperevm.PROJECTX_ROUTER],
        data=[
            funded_sandbox.usdc.approve(hyperevm.PROJECTX_ROUTER, AMOUNT_IN).calldata,
            swap_calldata,
        ],
        min_amount_out=MIN_AMOUNT_OUT,
    )

    usdc_before = funded_sandbox.usdc.balance_of(vault_address).call()
    ubtc_before = funded_sandbox.ubtc.balance_of(vault_address).call()
    total_before = vault.total_assets().call()
    # Mid read before the swap, so our own impact doesn't bias the expectation.
    mid_usdc_per_ubtc = usdc_per_ubtc(alpha_ctx)

    # restore_chain reverts this mutation after the test, so the shared
    # session-scoped sandbox stays pristine for order-independent reuse.
    receipt = vault.execute([action]).send()

    assert receipt["gasUsed"] < GAS_CEILING, (
        f"batch used {receipt['gasUsed']} gas, near the ~2M small-block cap"
    )

    usdc_after = funded_sandbox.usdc.balance_of(vault_address).call()
    ubtc_after = funded_sandbox.ubtc.balance_of(vault_address).call()
    assert usdc_before - usdc_after == AMOUNT_IN

    received = ubtc_after - ubtc_before
    assert received > 0  # strict increase (the band check below subsumes it)

    # Output bound independent of the vault's registered feed: compare the
    # realized fill to the pool mid read straight from the pools. The feed is
    # derived from these same pools, so on its own it can't flag a bad fill
    # from them; this can. Caveat: the mid is composed from the SAME route/fee
    # constants as the swap path, so this catches path-vs-mid divergence, feed
    # staleness and gross execution failure -- but NOT a wrong shared FEE_*
    # constant, which moves fill and mid together.
    expected = (
        Fraction(AMOUNT_IN, 10**hyperevm.USDC_DECIMALS)
        / mid_usdc_per_ubtc
        * 10**hyperevm.UBTC_DECIMALS
    )
    assert abs(received - expected) <= MID_PRICE_BAND * expected, (
        f"received {received} UBTC base units vs {float(expected):.0f} at mid, "
        f"more than {float(MID_PRICE_BAND) * 100:.0f}% off"
    )

    total_after = vault.total_assets().call()
    # totalAssets should barely move: a swap only costs fee + impact, which
    # scale with AMOUNT_IN (measured ~0.4% of it), not with the position -- so
    # bound relative to AMOUNT_IN, keeping the check valid if the swap size
    # changes. Still catches the USDC double-count: market 7 also counting vault
    # USDC would add ~the whole deposit, dwarfing this tolerance.
    tolerance = AMOUNT_IN * 2 // 100  # 2% of the swap, ~5x the observed drift
    assert abs(total_after - total_before) <= tolerance, (
        f"totalAssets moved from {total_before} to {total_after}, "
        f"outside the {tolerance}-unit tolerance"
    )
