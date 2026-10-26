"""Sandbox-vault fixture: clone, roles, provisioning of both legs, funding."""

from decimal import Decimal

from ipor_fusion import Decimals, Web3Context
from ipor_fusion.hypercore import (
    HyperCoreAccountMarginSummary,
    HyperCoreConfigKey,
    HyperCoreSpotBalance,
    HyperCoreSubstrates,
    HyperCoreTokenInfo,
)
from web3 import Web3
from web3.constants import ADDRESS_ZERO

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.provisioning import (
    ERC20_MARKET,
    HYPERCORE_MARKET,
    HYPERCORE_SPOT_TOKEN,
    VaultStack,
    Verification,
    order_cap_usd6,
    verify,
)
from tests import core_precompiles, price_feed
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    BIG_BLOCK_GAS_CEILING,
    DEPOSIT_USDC,
    SANDBOX_GUARDS,
    SANDBOX_MAX_STEP_USD,
    SANDBOX_PRICE_SOURCES,
    SMALL_BLOCK_GAS_LIMIT,
    Sandbox,
    assert_fits_small_block,
)
from tests.constants import TEST_WALLET

WAD = 10**18


def test_only_the_clone_needs_a_big_block(sandbox: Sandbox):
    # The fork's 30M blocks take anything. On mainnet the clone (~9M, measured
    # 2026-09-28) deploys the whole vault stack and fits only a big block;
    # everything after it must fit a small one.
    gas_used = dict(sandbox.provisioning_gas)
    # clone, 6 role grants, fuses, 3 balance fuses, 3 substrate grants, graph,
    # price sources: a step sent without its gas recorded would escape the
    # checks below.
    assert len(gas_used) == 16
    clone_gas = gas_used.pop("clone")
    # gasUsed never exceeds the limit, so this proves the clone misses a small block.
    assert SMALL_BLOCK_GAS_LIMIT < clone_gas < BIG_BLOCK_GAS_CEILING
    for gas in gas_used.values():
        assert_fits_small_block(gas)


def verify_sandbox(
    ctx: Web3Context, sandbox: Sandbox, max_step_usd: Decimal = SANDBOX_MAX_STEP_USD
) -> Verification:
    return verify(
        ctx,
        VaultStack.from_instance(sandbox.instance),
        SANDBOX_PRICE_SOURCES,
        max_step_usd=max_step_usd,
    )


def sandbox_problems(
    ctx: Web3Context, sandbox: Sandbox, max_step_usd: Decimal = SANDBOX_MAX_STEP_USD
) -> list[str]:
    return verify_sandbox(ctx, sandbox, max_step_usd).problems


def test_verify_passes_on_the_sandbox(alpha_ctx: Web3Context, sandbox: Sandbox):
    assert verify_sandbox(alpha_ctx, sandbox) == Verification(
        problems=[], guards=SANDBOX_GUARDS
    )


def test_verify_names_a_missing_price_source(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    sandbox.price_manager.remove_assets_price_sources([hyperevm.UBTC]).send(alpha_ctx)
    assert (
        f"UBTC price source is {ADDRESS_ZERO}, expected {price_feed.UBTC_FEED}"
        in sandbox_problems(alpha_ctx, sandbox)
    )


def test_verify_names_an_order_cap_below_a_step(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    # MAX_STEP_USD raised after provisioning, by the least that needs a larger
    # cap: the granted one is now a micro-dollar short. The other side of the
    # boundary, a granted cap equal to the one needed, is the sandbox itself.
    raised = SANDBOX_MAX_STEP_USD + Decimal("0.0000005")
    assert order_cap_usd6(raised) == SANDBOX_GUARDS.max_order_usd6 + 1
    assert sandbox_problems(alpha_ctx, sandbox, max_step_usd=raised) == [
        f"BTC order cap {SANDBOX_GUARDS.max_order_usd6} USD6 is below"
        f" 2 x MAX_STEP_USD ({order_cap_usd6(raised)} USD6)"
    ]


def test_verify_names_a_missing_fuse(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    sandbox.vault.remove_fuses([hyperevm.HYPERCORE_ORDER_FUSE]).send(alpha_ctx)
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"fuse {hyperevm.HYPERCORE_ORDER_FUSE} not added"
    ]


def test_verify_names_a_missing_dependency(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    sandbox.vault.update_dependency_balance_graphs([HYPERCORE_MARKET], [[]]).send(
        alpha_ctx
    )
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"Hyper Core market depends on [], expected {[ERC20_MARKET]}"
    ]


def test_verify_names_a_guard_out_of_line_with_v(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    """V is read back from the position cap; a NAV-jump floor other than
    V / NAV_JUMP_FLOOR_DIVISOR is a difference from the set rebuilt from V."""
    expected_floor = HyperCoreSubstrates.config(
        HyperCoreConfigKey.NAV_JUMP_FLOOR_USD6, SANDBOX_GUARDS.nav_jump_floor_usd6
    )
    wrong_floor = HyperCoreSubstrates.config(
        HyperCoreConfigKey.NAV_JUMP_FLOOR_USD6, SANDBOX_GUARDS.nav_jump_floor_usd6 + 1
    )
    substrates = [s for s in SANDBOX_GUARDS.substrates() if s != expected_floor]
    sandbox.vault.grant_market_substrates(
        HYPERCORE_MARKET, [*substrates, wrong_floor]
    ).send(alpha_ctx)
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"Hyper Core substrates: missing {['0x' + expected_floor.hex()]},"
        f" unexpected {['0x' + wrong_floor.hex()]}"
    ]


def test_verify_names_guards_it_cannot_read_back(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    position_cap = HyperCoreSubstrates.perp_position_cap(
        hyperevm.BTC_PERP_ASSET, SANDBOX_GUARDS.expected_tvl_usd6
    )
    # The spot token goes too: what does not depend on V is still compared.
    substrates = [
        s
        for s in SANDBOX_GUARDS.substrates()
        if s not in (position_cap, HYPERCORE_SPOT_TOKEN)
    ]
    sandbox.vault.grant_market_substrates(HYPERCORE_MARKET, substrates).send(alpha_ctx)
    assert verify_sandbox(alpha_ctx, sandbox) == Verification(
        problems=[
            "Hyper Core substrates: no guards to read back: expected one BTC"
            " PerpPositionCap, found 0",
            "Hyper Core substrates: missing the USDC spot token"
            f" 0x{HYPERCORE_SPOT_TOKEN.hex()}",
        ],
        guards=None,
    )


def test_the_hypercore_market_values_the_core_account(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
):
    """Core spot USDC plus the perp account value, through the balance fuse
    and the vault's USDC price. Stubbed, so both parts are nonzero and
    distinct: the fork's empty precompiles would revert, not read 0."""
    core_precompiles.install_core_user_exists(anvil, True)
    # 123.456789 USDC in Core wei (8 decimals).
    core_precompiles.install_spot_balance(
        anvil, HyperCoreSpotBalance(total=12_345_678_900, hold=0, entry_ntl=0)
    )
    core_precompiles.install_token_info(
        anvil,
        HyperCoreTokenInfo(
            name="USDC",
            spots=(),
            deployer_trading_fee_share=0,
            deployer=Web3.to_checksum_address(ADDRESS_ZERO),
            evm_contract=hyperevm.USDC,
            sz_decimals=Decimals(8),
            wei_decimals=Decimals(8),
            evm_extra_wei_decimals=Decimals(-2),
        ),
    )
    # $50 of perp account value (6 decimals).
    core_precompiles.install_account_margin_summary(
        anvil,
        HyperCoreAccountMarginSummary(
            account_value=50_000_000, margin_used=0, ntl_pos=0, raw_usd=0
        ),
    )
    receipt = sandbox.vault.update_markets_balances([HYPERCORE_MARKET]).send(alpha_ctx)
    assert_fits_small_block(receipt["gasUsed"])
    assert (
        sandbox.vault.total_assets_in_market(HYPERCORE_MARKET).call(alpha_ctx)
        == 123_456_789 + 50_000_000
    )


def test_usdc_priced_at_one_dollar(alpha_ctx: Web3Context, sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.USDC).call(alpha_ctx)
    # The manager normalizes every feed to WAD, whatever the feed's decimals.
    assert price.decimals == 18
    assert price.amount == WAD


def test_ubtc_priced_from_the_stub_feed(alpha_ctx: Web3Context, sandbox: Sandbox):
    price = sandbox.price_manager.get_asset_price(hyperevm.UBTC).call(alpha_ctx)
    assert price.decimals == 18
    assert price.amount == sandbox.ubtc_feed_answer * 10 ** (
        18 - price_feed.FEED_DECIMALS
    )
    # The equality above only proves the round trip is consistent: a decimals
    # slip on both sides would cancel out. Bound the value independently.
    assert 10_000 * WAD < price.amount < 1_000_000 * WAD


def test_deposit(alpha_ctx: Web3Context, funded_sandbox: Sandbox):
    vault_address = funded_sandbox.instance.plasma_vault
    assert funded_sandbox.usdc.balance_of(vault_address).call(alpha_ctx) == DEPOSIT_USDC
    assert funded_sandbox.vault.total_assets().call(alpha_ctx) == DEPOSIT_USDC
    assert funded_sandbox.vault.balance_of(TEST_WALLET).call(alpha_ctx) > 0


def test_vault_stack_reads_back_from_two_addresses(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    # What `vault-admin verify` builds, long after the clone receipt is gone.
    read = VaultStack.read(
        alpha_ctx, sandbox.instance.plasma_vault, sandbox.instance.price_manager
    )
    assert read == VaultStack.from_instance(sandbox.instance)
