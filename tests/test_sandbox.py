"""Sandbox-vault fixture: clone, roles, provisioning of both legs, funding."""

from decimal import Decimal

import pytest
from eth_typing import ChecksumAddress
from eth_utils.abi import function_signature_to_4byte_selector
from ipor_fusion import (
    ZERO_ADDRESS,
    Amount,
    Decimals,
    Period,
    Roles,
    Web3Context,
    decode_custom_error,
)
from ipor_fusion.hypercore import (
    HyperCoreAccountMarginSummary,
    HyperCoreConfigKey,
    HyperCorePosition,
    HyperCoreSpotBalance,
    HyperCoreSubstrates,
    HyperCoreTokenInfo,
)
from web3 import Web3
from web3.exceptions import ContractCustomError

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
    deposit_usdc,
    give_usdc,
    latest_timestamp,
)
from tests.constants import TEST_WALLET
from tests.test_provisioning import CAPITAL_FLOW, EXPECTED_PRE_HOOKS, PENDING_ACTION

WAD = 10**18


def test_only_the_clone_needs_a_big_block(sandbox: Sandbox):
    # The fork's 30M blocks take anything. On mainnet the clone (~9M, measured
    # 2026-09-28) deploys the whole vault stack and fits only a big block;
    # everything after it must fit a small one.
    gas_used = dict(sandbox.provisioning_gas)
    # clone, 7 role grants to the signer and 1 to the vault, fuses, 3 balance
    # fuses, 3 substrate grants, graph, pre-hooks, price sources: a step sent
    # without its gas recorded would escape the checks below.
    assert len(gas_used) == 19
    assert {
        f"grant {Roles.UPDATE_MARKETS_BALANCES_ROLE.name} to the vault",
        "wire Hyper Core pre-hooks",
    } <= gas_used.keys()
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
        f"UBTC price source is {ZERO_ADDRESS}, expected {price_feed.UBTC_FEED}"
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


def test_verify_names_a_missing_balance_fuse(
    alpha_ctx: Web3Context, sandbox: Sandbox, restore_chain: None
):
    sandbox.vault.remove_balance_fuse(ERC20_MARKET, hyperevm.ERC20_BALANCE_FUSE).send(
        alpha_ctx
    )
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"ERC20 market's balance fuse is not {hyperevm.ERC20_BALANCE_FUSE}"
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


OTHER_HOOK = {
    CAPITAL_FLOW: PENDING_ACTION,
    PENDING_ACTION: CAPITAL_FLOW,
}
PENDING_ACTION_HOOKS = [
    hook for hook in EXPECTED_PRE_HOOKS if hook[1] == PENDING_ACTION
]
CAPITAL_FLOW_HOOKS = [hook for hook in EXPECTED_PRE_HOOKS if hook[1] == CAPITAL_FLOW]
# An empty list would skip its parametrized test rather than fail it.
assert (len(PENDING_ACTION_HOOKS), len(CAPITAL_FLOW_HOOKS)) == (2, 6)


def hook_ids(hooks: list[tuple[str, ChecksumAddress]]) -> list[str]:
    return [signature.split("(")[0] for signature, _ in hooks]


@pytest.mark.parametrize("unwired", [True, False], ids=["no hook", "other hook"])
@pytest.mark.parametrize(
    ("signature", "expected"), PENDING_ACTION_HOOKS, ids=hook_ids(PENDING_ACTION_HOOKS)
)
def test_verify_names_a_wrong_pre_hook(
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
    signature: str,
    expected: ChecksumAddress,
    unwired: bool,
):
    """Only the pending-action hooks: a vault cloned by FusionFactory version
    11 or later refuses to rewire a capital-flow one
    (`test_vault_refuses_to_rewire_a_capital_flow_hook`). `verify` checks all
    eight hooks in one loop, so these cases cover the capital-flow ones too."""
    selector = function_signature_to_4byte_selector(signature)
    wired = ZERO_ADDRESS if unwired else OTHER_HOOK[expected]
    sandbox.vault.set_pre_hook_implementations([selector], [wired], [[]]).send(
        alpha_ctx
    )
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"pre-hook of 0x{selector.hex()} is {wired}, expected {expected}"
    ]


@pytest.mark.parametrize("unwired", [True, False], ids=["no hook", "other hook"])
@pytest.mark.parametrize(
    ("signature", "expected"), CAPITAL_FLOW_HOOKS, ids=hook_ids(CAPITAL_FLOW_HOOKS)
)
def test_vault_refuses_to_rewire_a_capital_flow_hook(
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
    signature: str,
    expected: ChecksumAddress,
    unwired: bool,
):
    selector = function_signature_to_4byte_selector(signature)
    wired = ZERO_ADDRESS if unwired else OTHER_HOOK[expected]
    with pytest.raises(ContractCustomError) as raised:
        sandbox.vault.set_pre_hook_implementations([selector], [wired], [[]]).send(
            alpha_ctx
        )
    assert (
        decoded_revert(raised.value)
        == f"HyperCorePreHooksNotWired(0x{selector.hex()}, {wired})"
    )


def decoded_revert(error: ContractCustomError) -> str | None:
    """The revert's `Name(args)`, through the SDK's registry of errors."""
    data = bytes.fromhex(str(error.data).removeprefix("0x"))
    return decode_custom_error(data[:4], data[4:])


def test_verify_names_a_missing_vault_role(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
):
    """Without it, the capital-flow pre-hook's refresh reverts every deposit."""
    vault_address = sandbox.instance.plasma_vault
    role = Roles.UPDATE_MARKETS_BALANCES_ROLE
    sandbox.access_manager.revoke_role(role, vault_address).send(alpha_ctx)
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"vault {vault_address} lacks {role.name}"
    ]
    with pytest.raises(ContractCustomError) as raised:
        deposit_usdc(anvil, alpha_ctx, sandbox, Amount(10**hyperevm.USDC_DECIMALS))
    # The vault is the caller refused: the pre-hook's refresh, not the deposit.
    assert decoded_revert(raised.value) == f"AccessManagedUnauthorized({vault_address})"


def test_verify_names_a_delayed_vault_role(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
):
    """The hook's nested refresh cannot wait out a delay: every deposit
    reverts."""
    vault_address = sandbox.instance.plasma_vault
    role = Roles.UPDATE_MARKETS_BALANCES_ROLE
    sandbox.access_manager.grant_role(role, vault_address, Period(1)).send(alpha_ctx)
    assert sandbox_problems(alpha_ctx, sandbox) == [
        f"vault {vault_address} holds {role.name} with an execution delay"
        " of 1 s, expected 0"
    ]
    with pytest.raises(ContractCustomError) as raised:
        deposit_usdc(anvil, alpha_ctx, sandbox, Amount(10**hyperevm.USDC_DECIMALS))
    revert = decoded_revert(raised.value)
    assert revert is not None and revert.startswith("AccessManagerNotScheduled(")


# The Core account install_core_account stubs, in USDC (6 decimals): spot USDC
# and the perp account value.
CORE_SPOT_USDC = 123_456_789
CORE_PERP_ACCOUNT_VALUE_USDC = 50_000_000
CORE_ACCOUNT_USDC = CORE_SPOT_USDC + CORE_PERP_ACCOUNT_VALUE_USDC
# CORE_SPOT_USDC as `CoreVenueVault.core_usdc` reads it.
CORE_SPOT_USDC_DECIMAL = Decimal(CORE_SPOT_USDC).scaleb(-hyperevm.USDC_DECIMALS)
# Core wei: Core's USDC has 8 decimals, 2 more than the EVM token.
CORE_USDC_WEI_DECIMALS = 8
# `tokenInfo(0).evmContract` on mainnet (read 2026-11-04): USDC's
# CoreDepositWallet. The deposit fuse deposits through it and checks that its
# `token()` is the USDC ERC-20.
USDC_CORE_DEPOSIT_WALLET = Web3.to_checksum_address(
    "0x6B9E773128f453f5c2C60935Ee2DE2CBc5390A24"
)
USDC_TOKEN_INFO = HyperCoreTokenInfo(
    name="USDC",
    spots=(),
    deployer_trading_fee_share=0,
    deployer=ZERO_ADDRESS,
    evm_contract=USDC_CORE_DEPOSIT_WALLET,
    sz_decimals=Decimals(8),
    wei_decimals=Decimals(CORE_USDC_WEI_DECIMALS),
    evm_extra_wei_decimals=Decimals(hyperevm.USDC_DECIMALS - CORE_USDC_WEI_DECIMALS),
)


def install_core_spot(
    anvil: AnvilForkContainer, total_usdc: int = CORE_SPOT_USDC, hold_usdc: int = 0
) -> None:
    """Stub the vault's Core spot USDC; both amounts in EVM units
    (`USDC_DECIMALS`), stubbed in Core wei."""
    wei_per_unit = 10 ** (CORE_USDC_WEI_DECIMALS - hyperevm.USDC_DECIMALS)
    core_precompiles.install_spot_balance(
        anvil,
        HyperCoreSpotBalance(
            total=total_usdc * wei_per_unit, hold=hold_usdc * wei_per_unit, entry_ntl=0
        ),
    )


def install_core_account(
    anvil: AnvilForkContainer,
    *,
    perp_account_value_usdc: int = CORE_PERP_ACCOUNT_VALUE_USDC,
) -> None:
    """Stub a Core account with CORE_SPOT_USDC on spot and
    `perp_account_value_usdc` (EVM units) on perp, CORE_ACCOUNT_USDC in all
    by default. The defaults are nonzero and distinct: the fork's empty
    precompiles revert instead of reading 0."""
    core_precompiles.install_core_user_exists(anvil, True)
    install_core_spot(anvil)
    core_precompiles.install_token_info(anvil, USDC_TOKEN_INFO)
    # Core reports the account value with 6 decimals, as USDC on the EVM.
    core_precompiles.install_account_margin_summary(
        anvil,
        HyperCoreAccountMarginSummary(
            account_value=perp_account_value_usdc,
            margin_used=0,
            ntl_pos=0,
            raw_usd=0,
        ),
    )


def install_flat_core_account(anvil: AnvilForkContainer) -> None:
    """`install_core_account` with no position, so the capital-flow
    pre-hook's mark/oracle band check reads no prices."""
    install_core_account(anvil)
    core_precompiles.install_position(
        anvil,
        HyperCorePosition(
            szi=0, entry_ntl=0, isolated_raw_usd=0, leverage=0, is_isolated=False
        ),
    )


def test_the_hypercore_market_values_the_core_account(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    restore_chain: None,
):
    """Core spot USDC plus the perp account value, through the balance fuse
    and the vault's USDC price."""
    install_core_account(anvil)
    receipt = sandbox.vault.update_markets_balances([HYPERCORE_MARKET]).send(alpha_ctx)
    assert_fits_small_block(receipt["gasUsed"])
    assert (
        sandbox.vault.total_assets_in_market(HYPERCORE_MARKET).call(alpha_ctx)
        == CORE_ACCOUNT_USDC
    )


def test_a_deposit_refreshes_the_hypercore_market(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    restore_chain: None,
):
    """The capital-flow pre-hook values the Core account before the deposit
    is priced, through the vault's own UPDATE_MARKETS_BALANCES_ROLE: nothing
    else refreshes market 55 here, and the shares are those of a deposit
    after an explicit refresh."""
    vault = funded_sandbox.vault
    assert vault.total_assets_in_market(HYPERCORE_MARKET).call(alpha_ctx) == 0
    install_flat_core_account(anvil)
    amount = Amount(1_000 * 10**hyperevm.USDC_DECIMALS)
    give_usdc(anvil, amount)
    funded_sandbox.usdc.approve(funded_sandbox.instance.plasma_vault, amount).send(
        alpha_ctx
    )
    shares_before = vault.balance_of(TEST_WALLET).call(alpha_ctx)
    # A deposit realizes the management fee accrued up to its block, which
    # `preview_deposit` ignores: the snapshot's refresh and deposit and the
    # real deposit all land at one timestamp.
    deposit_at = latest_timestamp(alpha_ctx) + 1
    stale_shares = vault.preview_deposit(amount).call(alpha_ctx)
    snapshot_id = anvil.snapshot()
    anvil.set_next_block_timestamp(deposit_at)
    vault.update_markets_balances([HYPERCORE_MARKET]).send(alpha_ctx)
    fresh_shares = vault.preview_deposit(amount).call(alpha_ctx)
    anvil.set_next_block_timestamp(deposit_at)
    vault.deposit(amount, TEST_WALLET).send(alpha_ctx)
    refreshed_shares = vault.balance_of(TEST_WALLET).call(alpha_ctx) - shares_before
    anvil.revert(snapshot_id)
    # The Core value makes a share dearer, so the two prices are told apart.
    assert fresh_shares < stale_shares
    assert vault.total_assets_in_market(HYPERCORE_MARKET).call(alpha_ctx) == 0

    anvil.set_next_block_timestamp(deposit_at)
    receipt = vault.deposit(amount, TEST_WALLET).send(alpha_ctx)
    assert_fits_small_block(receipt["gasUsed"])
    assert (
        vault.balance_of(TEST_WALLET).call(alpha_ctx) - shares_before
        == refreshed_shares
    )
    assert vault.total_assets_in_market(HYPERCORE_MARKET).call(alpha_ctx) == (
        CORE_ACCOUNT_USDC
    )
    assert vault.total_assets().call(alpha_ctx) == (
        DEPOSIT_USDC + amount + CORE_ACCOUNT_USDC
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
