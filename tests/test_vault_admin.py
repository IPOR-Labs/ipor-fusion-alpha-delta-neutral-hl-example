"""The mainnet operator CLI's guards, its commands and its status output.
Offline, except the tests that need a node: what the fork calls itself, the
commands that send (`deposit` and the withdrawal commands, refusing and going
through), and the WithdrawManager read.
Provisioning and `verify` themselves run against the fork in test_sandbox.py."""

import re
import time
from argparse import ArgumentTypeError, Namespace
from dataclasses import replace
from datetime import datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from types import SimpleNamespace
from collections.abc import Callable
from typing import Any, cast

import pytest
from eth_typing import ChecksumAddress
from ipor_fusion import (
    ERC20,
    Amount,
    Decimals,
    FuseAddress,
    MarketId,
    Period,
    PlasmaVault,
    Price,
    Shares,
    Web3Context,
    WithdrawManager,
    WithdrawRequestInfo,
    parse_shares,
)
from ipor_fusion.hypercore import (
    HYPERCORE_MARKET,
    HyperCoreAccountMarginSummary,
)
from web3 import Web3
from web3.exceptions import TimeExhausted
from web3.types import RPCEndpoint, Timestamp

from delta_neutral_alpha import config, hyperevm, vault_admin
from delta_neutral_alpha.alpha_bot import (
    SkippedTick,
    read_fields,
    skipped_tick_fields,
    tick_fields,
    tick_reads,
    unfunded_hint,
)
from delta_neutral_alpha.config import (
    ConfigError,
    node_identity,
    refuse_unless_mainnet,
)
from delta_neutral_alpha.core_venue import CoreVenueError, FundingEntry
from delta_neutral_alpha.core_venue_vault import CorePendingState, CoreSpotUsdc
from delta_neutral_alpha.perp_leg import PerpLeg
from tests import core_precompiles, price_feed
from tests.anvil import AnvilForkContainer
from tests.conftest import (
    SANDBOX_PRICE_SOURCES,
    Sandbox,
    assert_fits_small_block,
    assert_sent_fits_small_block,
    give_usdc,
    latest_timestamp,
)
from tests.constants import TEST_WALLET
from tests.core_stubs import (
    NO_CORE_USDC,
    NOT_PENDING,
    PENDING_TRANSFER,
    StubCoreAccount,
    StubVenue,
    funding_entry,
    short_position,
)
from tests.test_sandbox import (
    CORE_ACCOUNT_USDC,
    CORE_PERP_ACCOUNT_VALUE_USDC,
    install_flat_core_account,
)
from tests.test_tick import _UBTC, _USDC, StubSpotLeg, bot, ran
from tests.test_tick import config as tick_config
from delta_neutral_alpha.logging_config import units_to_str, usd_to_str
from delta_neutral_alpha.provisioning import (
    BALANCE_FUSES,
    ERC20_MARKET,
    HyperCoreGuards,
    Verification,
    scrub_urls,
)
from delta_neutral_alpha.spot_leg import SpotLeg
from delta_neutral_alpha.vault_admin import (
    REFRESHED_MARKETS,
    FreshQuote,
    Status,
    VaultTotals,
    VaultQuoteReads,
    VaultTotalsReads,
    VaultWithdrawReads,
    WithdrawalStatus,
    WithdrawReads,
    _address,
    big_blocks_flag,
    cmd_deposit,
    cmd_provision,
    cmd_redeem,
    cmd_release,
    cmd_request_withdraw,
    cmd_verify,
    format_age,
    format_funding,
    format_guards,
    format_signed_usd,
    format_status,
    format_usd,
    format_withdrawal,
    json_output,
    market_assets,
    _parser,
    parse_since,
    provision_guards,
    parse_units,
    parse_usdc,
    read_fresh_quote,
    read_status,
    read_totals,
    read_ubtc_price_age,
    read_withdrawal,
    release_time,
    status_fields,
    unfunded_warning,
    usdc_str,
    refuse_if_quote_moved,
    refuse_unless_idle_pays,
    refuse_unless_redeemable,
    report,
    set_big_blocks,
    share_price_str,
    with_big_blocks,
    withdraw_manager,
    withdraw_reads,
)

SIGNER = Web3.to_checksum_address("0x" + "ab" * 20)


class FakeCore:
    """Core's big-block flag as the EVM RPC reports it, `lag` reads after
    `use_big_blocks` accepts a change, plus the key's mined nonce."""

    def __init__(self, reject: bool = False, lag: int = 0):
        self.flag = False
        self.calls: list[bool] = []
        self.reject = reject
        self.lag = lag
        self.nonce = 0
        self._reads_until_applied = 0
        self._requested = False

    def use_big_blocks(self, enable: bool) -> Any:
        """Record the request; accept it unless `reject`, applying it at once
        or `lag` flag reads later."""
        self.calls.append(enable)
        if self.reject:
            return {"status": "err", "response": "rejected"}
        self._requested = enable
        self._reads_until_applied = self.lag
        if self.lag == 0:
            self.flag = enable
        return {"status": "ok", "response": {"type": "default"}}

    def read_flag(self) -> bool:
        """The flag as the EVM reports it; each read counts down the lag."""
        if self._reads_until_applied > 0:
            self._reads_until_applied -= 1
            if self._reads_until_applied == 0:
                self.flag = self._requested
        return self.flag

    def read_nonce(self) -> int:
        return self.nonce


def run(core: FakeCore, action, **kwargs):
    """`with_big_blocks` around `action`, wired to `core`."""
    return with_big_blocks(
        action,
        cast(Any, core),
        core.read_flag,
        core.read_nonce,
        poll_s=0,
        **kwargs,
    )


def ctx_answering(response: dict) -> Web3Context:
    """A ctx whose RPC answers every raw request with `response`."""
    provider = SimpleNamespace(make_request=lambda method, params: response)
    return cast(Web3Context, SimpleNamespace(web3=SimpleNamespace(provider=provider)))


# --- refusing anything but mainnet -----------------------------------------


def test_refuses_a_fork_behind_a_hostname(anvil: AnvilForkContainer):
    # A Docker service name looks remote and the fork answers chain id 999;
    # only the client version gives it away. Asked of the real anvil node, so
    # a change in what anvil calls itself fails here, not on mainnet.
    with pytest.raises(ConfigError, match="not HyperEVM's node"):
        refuse_unless_mainnet(
            "http://anvil:8545", lambda: node_identity(anvil.http_url)
        )


def test_a_node_that_does_not_answer_is_refused_without_the_url(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    def unreachable(_url: str) -> tuple[int, str]:
        raise ConfigError("PROVIDER_URL (rpc.example) did not answer: ConnectionError")

    monkeypatch.setattr(config, "node_identity", unreachable)
    env = {"PROVIDER_URL": "https://rpc.example/v2/s3cr3t", "PRIVATE_KEY": "0x01"}
    assert vault_admin.main(["big-blocks-off"], env) == 2
    err = capsys.readouterr().err
    assert "did not answer" in err
    assert "s3cr3t" not in err


# --- reading the flag -------------------------------------------------------


@pytest.mark.parametrize("value", [True, False])
def test_the_flag_is_read_from_the_rpc(value: bool):
    assert big_blocks_flag(ctx_answering({"result": value}), SIGNER) is value


def test_an_rpc_without_the_flag_raises():
    # What a fork answers: it has no eth_usingBigBlocks.
    ctx = ctx_answering({"error": {"code": -32601, "message": "method not found"}})
    with pytest.raises(RuntimeError, match="method not found"):
        big_blocks_flag(ctx, SIGNER)


# --- setting the flag -------------------------------------------------------


def test_waits_for_the_evm_to_report_the_flag():
    core = FakeCore(lag=3)
    set_big_blocks(cast(Any, core), True, core.read_flag, poll_s=0)
    assert core.flag is True
    assert core.calls == [True]


def test_times_out_if_the_evm_never_reports_the_flag():
    core = FakeCore(lag=10**9)
    with pytest.raises(TimeoutError, match="big-block flag set to True"):
        set_big_blocks(cast(Any, core), True, core.read_flag, timeout_s=0, poll_s=0)


def test_a_flag_already_set_signs_nothing():
    core = FakeCore()
    core.flag = True
    set_big_blocks(cast(Any, core), True, core.read_flag)
    assert core.calls == []


def test_an_unreadable_flag_signs_nothing():
    # A fork has no eth_usingBigBlocks: the read must fail before Core changes.
    core = FakeCore()

    def unreadable() -> bool:
        raise RuntimeError("eth_usingBigBlocks failed")

    with pytest.raises(RuntimeError):
        set_big_blocks(cast(Any, core), True, unreadable)
    assert core.calls == []


# --- the flag around one action ---------------------------------------------


def test_big_blocks_on_for_the_action_only():
    core = FakeCore()
    seen: list[bool] = []

    def action() -> str:
        seen.append(core.flag)
        return "cloned"

    assert run(core, action) == "cloned"
    assert seen == [True]
    assert core.calls == [True, False]
    assert core.flag is False


def test_big_blocks_off_after_a_failed_action():
    core = FakeCore()

    def action() -> None:
        raise RuntimeError("clone reverted")

    with pytest.raises(RuntimeError, match="clone reverted"):
        run(core, action)
    assert core.calls == [True, False]
    assert core.flag is False


def test_rejected_toggle_skips_the_action(capsys: pytest.CaptureFixture[str]):
    core = FakeCore(reject=True)
    ran: list[bool] = []

    with pytest.raises(RuntimeError, match="rejected"):
        run(core, lambda: ran.append(True))
    assert ran == []
    # Once a switch-on was sent, the switch-off is sent too, whatever Core said.
    assert core.calls == [True, False]
    assert "not cleared" in capsys.readouterr().err


def test_a_slow_switch_on_is_still_switched_off(capsys: pytest.CaptureFixture[str]):
    """Core accepts, the EVM does not show it in time: the switch-on raises,
    and the flag can still turn on a moment later. The cleanup must sign the
    switch-off anyway, not skip it because the EVM still reads "off"."""
    core = FakeCore(lag=10**9)
    ran: list[bool] = []

    with pytest.raises(TimeoutError, match="set to True"):
        run(core, lambda: ran.append(True), flag_timeout_s=0)
    assert ran == []
    assert core.calls == [True, False]


def test_a_flag_already_on_is_switched_off_after():
    core = FakeCore()
    core.flag = True
    assert run(core, lambda: "cloned") == "cloned"
    assert core.calls == [False]
    assert core.flag is False


def test_an_unreadable_flag_signs_nothing_around_the_action():
    core = FakeCore()

    def unreadable() -> bool:
        raise RuntimeError("eth_usingBigBlocks failed")

    with pytest.raises(RuntimeError, match="eth_usingBigBlocks"):
        with_big_blocks(lambda: "cloned", cast(Any, core), unreadable, core.read_nonce)
    assert core.calls == []


def test_failed_switch_off_keeps_the_clone(capsys: pytest.CaptureFixture[str]):
    core = FakeCore()

    def switch_off_rejected() -> str:
        core.reject = True
        return "cloned"

    assert run(core, switch_off_rejected) == "cloned"
    assert "big-blocks-off" in capsys.readouterr().err


def test_a_transaction_in_flight_keeps_the_flag_on(
    capsys: pytest.CaptureFixture[str],
):
    """A clone whose receipt wait timed out is still in flight, and fits only
    a big block: clearing the flag under it would strand it and every later
    nonce of the key."""
    core = FakeCore()

    def receipt_timed_out() -> None:
        raise TimeExhausted("not in the chain after 120 seconds")

    with pytest.raises(TimeExhausted):
        run(core, receipt_timed_out, landing_timeout_s=0)
    assert core.calls == [True]
    assert core.flag is True
    assert "left ON" in capsys.readouterr().err


def test_a_transaction_that_lands_late_lets_the_flag_off():
    core = FakeCore()

    def receipt_timed_out() -> None:
        core.nonce += 1  # mined just after web3 stopped waiting
        raise TimeExhausted("not in the chain after 120 seconds")

    with pytest.raises(TimeExhausted):
        run(core, receipt_timed_out)
    assert core.calls == [True, False]
    assert core.flag is False


def test_an_unreadable_nonce_keeps_the_flag_on(capsys: pytest.CaptureFixture[str]):
    core = FakeCore()
    reads = iter([0])

    def nonce_then_rpc_down() -> int:
        try:
            return next(reads)
        except StopIteration:
            raise ConnectionError("RPC down") from None

    def receipt_timed_out() -> None:
        raise TimeExhausted("not in the chain after 120 seconds")

    # The action's own exception is what reaches the caller, not the RPC's.
    with pytest.raises(TimeExhausted):
        with_big_blocks(
            receipt_timed_out, cast(Any, core), core.read_flag, nonce_then_rpc_down
        )
    assert core.calls == [True]
    assert "left ON" in capsys.readouterr().err


def test_a_failure_before_sending_does_not_wait_for_a_landing():
    core = FakeCore()

    def reverted_in_estimate() -> None:
        raise RuntimeError("execution reverted")

    # The default landing timeout is 10 min: waiting at all would hang here.
    with pytest.raises(RuntimeError, match="reverted"):
        run(core, reverted_in_estimate)
    assert core.calls == [True, False]


# --- scrubbing --------------------------------------------------------------


URLLIB3_ERROR = (
    "HTTPSConnectionPool(host='rpc.example', port=443): Max retries exceeded "
    "with url: /v2/SECRETKEY (Caused by ...)"
)
QUOTED_PATH = "Max retries exceeded with url: '/v2/SECRETKEY'"
FULL_URL = "Could not reach https://rpc.example/v2/SECRETKEY"


@pytest.mark.parametrize(
    "text",
    [URLLIB3_ERROR, QUOTED_PATH, FULL_URL],
    ids=["bare path", "quoted path", "full URL"],
)
def test_scrub_urls_masks_a_key_in_any_form(text: str):
    assert "SECRETKEY" not in scrub_urls(text)


def test_scrub_urls_keeps_a_paths_quotes():
    assert scrub_urls(QUOTED_PATH).endswith("url: '<path>'")


# --- deposit ---------------------------------------------------------------


def deposit_args(
    vault: ChecksumAddress, price_manager: ChecksumAddress, usdc: str = "1"
) -> Namespace:
    return Namespace(vault=vault, price_manager=price_manager, usdc=usdc)


def allowance_to(alpha_ctx: Web3Context, spender: ChecksumAddress) -> int:
    return ERC20(hyperevm.USDC).allowance(TEST_WALLET, spender).call(alpha_ctx)


def test_deposit_refuses_an_address_that_is_not_a_vault(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    not_a_vault = hyperevm.USDC
    args = deposit_args(not_a_vault, sandbox.instance.price_manager)
    with pytest.raises(ConfigError, match="does not read as a PlasmaVault"):
        cmd_deposit(args, alpha_ctx, {})
    assert allowance_to(alpha_ctx, not_a_vault) == 0


def test_deposit_refuses_a_vault_that_fails_verify(
    alpha_ctx: Web3Context, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    # The sandbox registers stub feeds, not the mainnet ones `deposit` expects.
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager)
    assert cmd_deposit(args, alpha_ctx, {}) == 1
    assert allowance_to(alpha_ctx, vault) == allowed


def test_deposit_refuses_more_than_the_signer_holds(
    alpha_ctx: Web3Context, sandbox: Sandbox, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager, usdc="1000000000")
    with pytest.raises(ConfigError, match="less than"):
        cmd_deposit(args, alpha_ctx, {})
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC and the feed
def test_deposit_quotes_the_shares_and_the_price_age_in_the_prompt(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """Declined at the prompt, so nothing is sent. Without the bot's
    configuration: nothing in `deposit` reads it."""
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    give_usdc(anvil, Amount(10**6))
    hour_ago = latest_timestamp(alpha_ctx) - 3600
    price_feed.install_fixed_feed(
        anvil, price_feed.UBTC_FEED, sandbox.ubtc_feed_answer, hour_ago
    )
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    args = deposit_args(vault, sandbox.instance.price_manager)
    assert cmd_deposit(args, alpha_ctx, {}) == 1
    # Nothing to refresh (no UBTC, no Core account), so the quote is the
    # vault's own conversion, and the fresh price the cached one.
    shares = sandbox.vault.convert_to_shares(Amount(10**6)).call(alpha_ctx)
    price = format_usd(
        Fraction(sandbox.vault.convert_to_assets(Shares(10**8)).call(alpha_ctx), 10**6),
        places=4,
    )
    assert shares > 0
    assert (
        f" for {units_to_str(shares, 8)} shares at {price} a share ({price} cached),"
        f" fees not counted (UBTC price 1h00m old)."
    ) in prompts[0]
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the Core account stubs
def test_the_quote_is_the_total_the_vault_s_refresh_stores(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, funded_sandbox: Sandbox
):
    """A Core account the vault has not cached: the quote's total is the one
    `updateMarketsBalances` stores, through the vault's own balance fuses and
    price, and above the cached one."""
    install_flat_core_account(anvil)
    vault = funded_sandbox.vault
    quote = read_fresh_quote(VaultQuoteReads(alpha_ctx, vault))
    cached = vault.total_assets().call(alpha_ctx)
    snapshot_id = anvil.snapshot()
    receipt = vault.update_markets_balances([HYPERCORE_MARKET]).send(alpha_ctx)
    refreshed = vault.total_assets().call(alpha_ctx)
    anvil.revert(snapshot_id)
    assert_fits_small_block(receipt["gasUsed"])
    assert quote.total_assets == refreshed == cached + CORE_ACCOUNT_USDC


@pytest.mark.usefixtures("restore_chain")  # the swap, the feed and the Core account
def test_the_quote_revalues_the_spot_leg_as_the_vault_s_refresh_does(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    spot_leg: SpotLeg,
    funded_sandbox: Sandbox,
):
    """UBTC bought (the swap refreshes market 7), then the UBTC feed up 5 %
    and a Core account the vault has not cached: both refreshed markets are
    stale, and the quote's total is still the one the refresh stores."""
    vault = funded_sandbox.vault
    target = Amount(int(Fraction(1_000) / spot_leg.usdc_per_ubtc() * 10**8))
    assert_sent_fits_small_block(spot_leg.step_towards(target, max_step_usd=None).tx)
    price_feed.install_fixed_feed(
        anvil,
        price_feed.UBTC_FEED,
        funded_sandbox.ubtc_feed_answer * 105 // 100,
        latest_timestamp(alpha_ctx),
    )
    install_flat_core_account(anvil)
    spot_cached = vault.total_assets_in_market(ERC20_MARKET).call(alpha_ctx)
    cached = vault.total_assets().call(alpha_ctx)
    quote = read_fresh_quote(VaultQuoteReads(alpha_ctx, vault))
    receipt = vault.update_markets_balances([HYPERCORE_MARKET]).send(alpha_ctx)
    assert_fits_small_block(receipt["gasUsed"])
    spot_now = vault.total_assets_in_market(ERC20_MARKET).call(alpha_ctx)
    refreshed = vault.total_assets().call(alpha_ctx)
    # About $1,000 cached; 5 % more now, each side floored once.
    assert spot_cached > 900 * 10**6
    assert abs(spot_now - spot_cached * 105 // 100) <= 2
    assert quote.total_assets == refreshed
    assert refreshed == cached + CORE_ACCOUNT_USDC + spot_now - spot_cached


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC and the Core account
def test_deposit_quotes_the_refreshed_price_beside_the_cached_one(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """Declined at the prompt. The Core account makes a share dearer after
    the refresh, so the two prices differ and cannot be swapped unnoticed."""
    sandbox = funded_sandbox
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    give_usdc(anvil, Amount(10**6))
    install_flat_core_account(anvil)
    quote = read_fresh_quote(VaultQuoteReads(alpha_ctx, sandbox.vault))
    fresh = quote.assets_of(10**8)
    cached = sandbox.vault.convert_to_assets(Shares(10**8)).call(alpha_ctx)
    assert fresh > cached
    args = deposit_args(sandbox.instance.plasma_vault, sandbox.instance.price_manager)
    assert cmd_deposit(args, alpha_ctx, {}) == 1
    shares = units_to_str(quote.shares_of(Amount(10**6)), 8)
    assert (
        f" for {shares} shares at {share_price_str(fresh)} a share"
        f" ({share_price_str(cached)} cached), fees not counted"
    ) in prompts[0]


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC and the Core account
def test_deposit_refuses_a_quote_that_moved_while_the_prompt_waited(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """The Core account gains $250 while the prompt waits: 0.25 % of the
    vault, past `QUOTE_TOLERANCE_BPS`. Nothing is sent."""
    sandbox = funded_sandbox
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    give_usdc(anvil, Amount(10**6))
    install_flat_core_account(anvil)

    def gain_then_confirm(prompt: str) -> str:
        core_precompiles.install_account_margin_summary(
            anvil,
            HyperCoreAccountMarginSummary(
                account_value=CORE_PERP_ACCOUNT_VALUE_USDC + 250 * 10**6,
                margin_used=0,
                ntl_pos=0,
                raw_usd=0,
            ),
        )
        return "yes"

    monkeypatch.setattr("builtins.input", gain_then_confirm)
    vault = sandbox.instance.plasma_vault
    allowed = allowance_to(alpha_ctx, vault)
    head = alpha_ctx.web3.eth.block_number
    args = deposit_args(vault, sandbox.instance.price_manager)
    with pytest.raises(ConfigError, match="the shares moved from"):
        cmd_deposit(args, alpha_ctx, {})
    assert alpha_ctx.web3.eth.block_number == head
    assert allowance_to(alpha_ctx, vault) == allowed


@pytest.mark.usefixtures("restore_chain")  # the feed
def test_the_ubtc_price_age_is_read_from_the_vault_s_source(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, sandbox: Sandbox
):
    """The source the price manager names, against the latest block: the
    `updatedAt` set on the stub feed, 754 s back, so an age of 0 (a read
    that found nothing) cannot pass."""
    now = latest_timestamp(alpha_ctx)
    price_feed.install_fixed_feed(
        anvil, price_feed.UBTC_FEED, sandbox.ubtc_feed_answer, now - 754
    )
    assert read_ubtc_price_age(alpha_ctx, sandbox.instance.price_manager) == 754


@pytest.mark.usefixtures("restore_chain")  # the feed
def test_a_ubtc_source_without_round_data_is_refused(
    anvil: AnvilForkContainer, alpha_ctx: Web3Context, sandbox: Sandbox
):
    anvil.set_code(price_feed.UBTC_FEED, b"")
    with pytest.raises(ConfigError, match="did not answer latestRoundData"):
        read_ubtc_price_age(alpha_ctx, sandbox.instance.price_manager)


@pytest.mark.usefixtures("restore_chain")  # the price source
def test_a_price_manager_without_a_ubtc_source_is_refused(
    alpha_ctx: Web3Context, sandbox: Sandbox
):
    """The zero source falls back to the global middleware, whose source the
    age read does not resolve: said so, not reported as a broken feed."""
    sandbox.price_manager.remove_assets_price_sources([hyperevm.UBTC]).send(alpha_ctx)
    with pytest.raises(ConfigError, match="names no UBTC price source"):
        read_ubtc_price_age(alpha_ctx, sandbox.instance.price_manager)


@pytest.mark.usefixtures("restore_chain")  # the whale's USDC and the deposit
def test_deposit_deposits(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """`yes`: both transactions sent. With a Core account the vault has not
    cached, so the refresh prices the deposit: at least the shares quoted
    (the performance fee on the gain dilutes a share, if anything), fewer
    than the cached price would mint."""
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    give_usdc(anvil, Amount(10**6))
    install_flat_core_account(anvil)
    quoted = read_fresh_quote(VaultQuoteReads(alpha_ctx, sandbox.vault)).shares_of(
        Amount(10**6)
    )
    at_cached = sandbox.vault.convert_to_shares(Amount(10**6)).call(alpha_ctx)
    vault = sandbox.instance.plasma_vault
    shares_before = sandbox.vault.balance_of(TEST_WALLET).call(alpha_ctx)
    usdc_before = sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx)
    head = alpha_ctx.web3.eth.block_number
    args = deposit_args(vault, sandbox.instance.price_manager)
    assert cmd_deposit(args, alpha_ctx, {}) == 0
    assert sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx) == usdc_before - 10**6
    minted = sandbox.vault.balance_of(TEST_WALLET).call(alpha_ctx) - shares_before
    assert quoted <= minted < at_cached
    # anvil mines each transaction in a block of its own.
    blocks = [
        alpha_ctx.web3.eth.get_block(number)
        for number in range(head + 1, alpha_ctx.web3.eth.block_number + 1)
    ]
    assert [len(block.get("transactions", [])) for block in blocks] == [1, 1]
    for block in blocks:  # approve, deposit
        gas_used = block.get("gasUsed")
        assert gas_used is not None
        assert_fits_small_block(gas_used)


# --- addresses --------------------------------------------------------------

CHECKSUMMED = "0x5aAeb6053F3E94C9b9A09f33669435E7Ef1BeAed"


@pytest.mark.parametrize(
    "raw",
    [
        CHECKSUMMED,
        CHECKSUMMED.lower(),
        "0x" + CHECKSUMMED[2:].upper(),
        CHECKSUMMED[2:],
        "0X" + CHECKSUMMED[2:].lower(),
    ],
)
def test_an_address_in_any_valid_spelling_is_accepted(raw: str):
    assert _address(raw) == CHECKSUMMED


@pytest.mark.parametrize("raw", [CHECKSUMMED.replace("aA", "Aa"), "0x1234"])
def test_a_bad_checksum_or_length_is_refused(raw: str):
    with pytest.raises(ArgumentTypeError):
        _address(raw)


# --- amounts ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "units"), [("87", 87_000_000), ("0.5", 500_000), ("1.000001", 1_000_001)]
)
def test_parse_usdc(raw: str, units: int):
    assert parse_usdc(raw) == units


@pytest.mark.parametrize(
    "raw",
    [
        "0",
        "-1",
        "1.0000001",
        "NaN",
        "sNaN",
        "Infinity",
        "ten",
        "1e3",
        "1e999999",
        "1E-999999999",
    ],
)
def test_parse_usdc_rejects(raw: str):
    with pytest.raises(ConfigError, match="--usdc"):
        parse_usdc(raw)


# --- status -----------------------------------------------------------------


# The first three hourly payments to the demo hedge, 2026-09-29 13:00-15:00
# in Warsaw (CEST), as the venue reported them.
DEMO_FUNDING = (
    funding_entry(1_790_679_600_030, "0.000091"),
    funding_entry(1_790_683_200_051, "0.000445"),
    funding_entry(1_790_686_800_058, "0.000493"),
)


@pytest.fixture
def warsaw():
    """Local time pinned, since the status text and `--since` both use it."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "Europe/Warsaw")
        time.tzset()
        yield
    time.tzset()


# The hedged vault's accounting: idle and the spot market cached at $43.53
# (the leg is worth $43.5124 now); 86 shares.
TOTALS = VaultTotals(
    total_assets=87_031_931,
    total_supply=8_600_000_000,
    share_decimals=8,
    share_price=1_012_003,
    spot_market=43_530_000,
)


class FakeTotals:
    """`TotalsReads` answering `totals`."""

    def __init__(self, totals: VaultTotals = TOTALS):
        self._totals = totals

    def total_assets(self) -> int:
        return self._totals.total_assets

    def total_supply(self) -> int:
        return self._totals.total_supply

    def share_decimals(self) -> int:
        return self._totals.share_decimals

    def share_price(self, share_decimals: int) -> int:
        assert share_decimals == self._totals.share_decimals
        return self._totals.share_price

    def spot_market_assets(self) -> int:
        return self._totals.spot_market


DEPOSITOR = Web3.to_checksum_address("0x" + "de" * 20)
VAULT = Web3.to_checksum_address("0x" + "fa" * 20)
# 2026-09-29 13:00 in Warsaw, `DEMO_FUNDING`'s first hour.
DEMO_START = 1_790_679_600
# The mainnet WithdrawManager's window.
WITHDRAW_WINDOW_S = 24 * 3600

# A request for 10 of TOTALS' 86 shares, released, its window ending a day
# after `DEMO_START`. 10 x totalAssets / totalSupply = 10.1199 USDC, which
# `convertToAssets` rounds down.
RELEASED = WithdrawalStatus(
    request_shares=10 * 10**8,
    request_usdc=10_119_991,
    window_ends_at=DEMO_START + WITHDRAW_WINDOW_S,
    can_redeem=True,
    shares_to_release=10 * 10**8,
)
NO_REQUEST = WithdrawalStatus(
    request_shares=0,
    request_usdc=0,
    window_ends_at=0,
    can_redeem=False,
    shares_to_release=0,
)


class FakeWithdraws:
    """`WithdrawReads` with one account's request; any other account has
    none, as the contract answers."""

    def __init__(self, account: ChecksumAddress, request: WithdrawalStatus = RELEASED):
        self._account = account
        self._request = request

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo:
        request = self._request if account == self._account else NO_REQUEST
        return WithdrawRequestInfo(
            shares=Shares(request.request_shares),
            end_withdraw_window_timestamp=Timestamp(request.window_ends_at),
            can_withdraw=request.can_redeem,
            withdraw_window_in_seconds=Period(WITHDRAW_WINDOW_S),
        )

    def shares_to_release(self) -> int:
        return self._request.shares_to_release

    def assets_of(self, shares: int) -> int:
        """The request's payout; an account with no request asks for 0."""
        if shares == 0:
            return 0
        assert shares == self._request.request_shares
        return self._request.payout_usdc()


def read_stub_status(
    spot: StubSpotLeg | None = None,
    venue: StubVenue | None = None,
    core: StubCoreAccount | None = None,
    *,
    since_ms: int = 0,
    withdrawal: WithdrawReads | None = None,
) -> Status:
    """`read_status` over stubs, as `cmd_status` wires it: the tick's
    config, `FakeTotals` and `DEPOSITOR`."""
    return read_status(
        spot or StubSpotLeg(),
        PerpLeg(venue or StubVenue(), tick_config().perp),
        core or StubCoreAccount(),
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        since_ms=since_ms,
        totals=FakeTotals(),
        withdrawal=withdrawal,
        depositor=DEPOSITOR,
    )


def status(
    held: int,
    short: str,
    idle: int = 0,
    funding: tuple[FundingEntry, ...] = (),
    totals: VaultTotals = TOTALS,
    withdrawal: WithdrawalStatus | None = None,
    pending: CorePendingState = NOT_PENDING,
    margin: Decimal = Decimal("42.96"),
    core_usdc: CoreSpotUsdc = CoreSpotUsdc(
        total=Decimal("1.50000000"), hold=Decimal("0.25000000")
    ),
) -> Status:
    # One copy for both: the reads and `Status` must agree on them.
    decimals = {
        "usdc_decimals": hyperevm.USDC_DECIMALS,
        "ubtc_decimals": hyperevm.UBTC_DECIMALS,
    }
    return Status(
        pending=pending,
        reads=tick_reads(
            idle_usdc=Amount(idle),
            held_ubtc=Amount(held),
            usdc_per_ubtc=Fraction("84221.87"),
            margin_usd=margin,
            core_usdc=core_usdc,
            short_btc=Decimal(short),
            **decimals,
        ),
        funding=funding,
        totals=totals,
        withdrawal=withdrawal,
        **decimals,
    )


def status_lines(text: str) -> list[tuple[str, str]]:
    """`text`'s `label: value` lines, in order."""
    pairs = (
        line.split(":", 1)
        for line in text.splitlines()
        if line.startswith("  ") and ":" in line
    )
    return [(label.strip(), value.strip()) for label, value in pairs]


def field(text: str, label: str) -> str:
    """The value on `text`'s one `label:` line."""
    [value] = [value for name, value in status_lines(text) if name == label]
    return value


def test_the_status_of_a_hedged_vault(warsaw: None):
    # Hedged, not at the margin rule's targets: D = $131.22 (idle $43.50,
    # spot $43.51, margin $42.96, core spot free $1.25), so S = $109.35.
    text = format_status(status(51664, "0.00051", idle=43501931, funding=DEMO_FUNDING))
    assert text == (
        "vault\n"
        "  total assets:    $87.03 (idle $43.50, spot $43.53)\n"
        "  cache drift:     +$0.02\n"
        "  supply:          86.0000 shares\n"
        "  share price:     $1.0120\n"
        "  core action:     none\n"
        "\n"
        "spot\n"
        "  held:            0.00051664 UBTC ($43.51)\n"
        "  target:          0.00129839 UBTC\n"
        "  BTC:             $84,221.87\n"
        "\n"
        "hedge\n"
        "  short:           0.00051000 BTC ($42.95)\n"
        "  delta:           $0.56 spot ahead\n"
        "  margin:          $42.96\n"
        "  margin target:   $21.87\n"
        "  core spot:       $1.50\n"
        "  core spot free:  $1.25\n"
        "  deployable:      $131.22\n"
        "  funding:         +$0.0010, 3 payments since 2026-09-29 13:00\n"
        "\n"
        "withdrawal\n"
        "  not configured"
    )


def test_no_funding_reads_none():
    assert field(format_status(status(0, "0")), "funding") == "none"


def test_funding_paid_is_negative(warsaw: None):
    paid = (funding_entry(1_790_679_600_030, "-0.0123"),)
    assert format_funding(paid) == "-$0.0123, 1 payment since 2026-09-29 13:00"


def test_funding_that_nets_to_zero_has_no_sign(warsaw: None):
    netted = (
        funding_entry(1_790_679_600_030, "0.0001"),
        funding_entry(1_790_683_200_051, "-0.0001"),
    )
    assert format_funding(netted) == "$0.0000, 2 payments since 2026-09-29 13:00"


@pytest.mark.parametrize(
    ("usd", "text", "json"),
    [
        (Fraction(5, 1_000), "$0.00", "0.00"),
        (Fraction(15, 1_000), "$0.02", "0.02"),
        (Fraction(123_456_789, 100), "$1,234,567.89", "1234567.89"),
        (Fraction(-1), "-$1.00", "-1.00"),
        # Below a cent, the sign still follows the exact value.
        (Fraction(-4, 1_000), "-$0.00", "-0.00"),
    ],
)
def test_format_usd_rounds_half_cents_as_the_json_does(
    usd: Fraction, text: str, json: str
):
    """Half to even, exactly: a `float` would make $0.005 a cent."""
    assert format_usd(usd) == text
    assert usd_to_str(usd) == json


def test_a_flat_vault_has_no_delta_direction():
    text = format_status(status(0, "0", margin=Decimal(0), core_usdc=NO_CORE_USDC))
    assert field(text, "delta") == "$0.00"
    assert field(text, "target") == "0.00000000 UBTC"
    assert field(text, "deployable") == "$0.00"
    assert field(text, "margin target") == "$0.00"


def test_an_account_below_zero_shows_no_negative_target():
    """`D` is shown signed; the targets it splits into are never negative."""
    fields = status_fields(status(0, "0", idle=10_000_000, margin=Decimal("-100")))
    assert fields["deployable_usd"] == "-88.75"
    assert fields["margin_target_usd"] == "0.00"
    assert fields["spot_target_ubtc"] == "0.00000000"


def test_a_short_bigger_than_the_spot_is_hedge_ahead():
    text = format_status(status(51000, "0.00051664"))
    assert field(text, "delta") == "$0.56 hedge ahead"


def test_the_status_fields_of_a_hedged_vault(warsaw: None):
    """The numbers of `test_the_status_of_a_hedged_vault`, as JSON
    carries them; times in UTC whatever the local zone."""
    fields = status_fields(
        status(51664, "0.00051", idle=43501931, funding=DEMO_FUNDING)
    )
    assert fields == {
        "core_action_pending": False,
        "action_class": None,
        "action_nonce": None,
        "pending_until": None,
        "timeout_at": None,
        "core_l1_block": None,
        "idle_usdc": "43.501931",
        "total_assets_usdc": "87.031931",
        "spot_market_usdc": "43.530000",
        "cache_drift_usd": "0.02",
        "total_supply_shares": "86.00000000",
        "share_price_usdc": "1.012003",
        "spot_ubtc": "0.00051664",
        "spot_usd": "43.51",
        "perp_short_btc": "0.00051000",
        "perp_short_usd": "42.95",
        "spot_ahead_usd": "0.56",
        "spot_target_ubtc": "0.00129839",
        "margin_usd": "42.96",
        "core_usdc": "1.50000000",
        "core_usdc_free": "1.25000000",
        "deployable_usd": "131.22",
        "margin_target_usd": "21.87",
        "btc_usd": "84221.87",
        "funding_usdc": "0.001029",
        "funding_payments": 3,
        "funding_since": "2026-09-29T11:00:00Z",
        "withdraw_manager_configured": False,
        "withdraw_request_shares": None,
        "withdraw_request_usdc": None,
        "withdraw_quote_refused": None,
        "withdraw_window_ends_at": None,
        "withdraw_can_redeem": None,
        "withdraw_shares_to_release": None,
    }


# Every `status_fields` key and the text line that shows it. A key added to
# one side only fails `test_the_text_and_the_json_carry_the_same_fields`.
FIELD_LABELS: dict[str, str | None] = {
    # Implicit: the `core action` line reads `none` instead.
    "core_action_pending": None,
    "action_class": "core action",
    "action_nonce": "core action",
    "pending_until": "core action",
    "timeout_at": "core action",
    "core_l1_block": "core action",
    # The tick event's read fields (`read_fields`), in its order.
    # A part of total assets, shown inside its line.
    "idle_usdc": "total assets",
    "margin_usd": "margin",
    "core_usdc": "core spot",
    "core_usdc_free": "core spot free",
    "deployable_usd": "deployable",
    "margin_target_usd": "margin target",
    "btc_usd": "BTC",
    "spot_ahead_usd": "delta",
    "spot_ubtc": "held",
    "perp_short_btc": "short",
    # Status only.
    "spot_usd": "held",
    "perp_short_usd": "short",
    "spot_target_ubtc": "target",
    # Total assets and its other part, shown in one line.
    "total_assets_usdc": "total assets",
    "spot_market_usdc": "total assets",
    "cache_drift_usd": "cache drift",
    "total_supply_shares": "supply",
    "share_price_usdc": "share price",
    "funding_usdc": "funding",
    "funding_payments": "funding",
    "funding_since": "funding",
    # Implicit: the text's `withdrawal` section reads `not configured` instead.
    "withdraw_manager_configured": None,
    "withdraw_request_shares": "requested",
    "withdraw_request_usdc": "requested",
    # Null unless the quote is refused (`test_a_refused_quote_is_shown_...`).
    "withdraw_quote_refused": "requested",
    "withdraw_window_ends_at": "window ends",
    "withdraw_can_redeem": "redeemable",
    "withdraw_shares_to_release": "released",
}


def shown_as(value: object) -> list[str]:
    """How the text may show a JSON value: an amount to 2, 4 or 8 places
    (unsigned: the text puts the sign before `$`), a UTC time in local time,
    a count as is, a flag as yes or no."""
    if isinstance(value, bool):
        return ["yes" if value else "no"]
    if isinstance(value, int):
        return [str(value)]
    assert isinstance(value, str)
    if value.endswith("Z"):
        local = datetime.fromtimestamp(datetime.fromisoformat(value).timestamp())
        return [f"{local:%Y-%m-%d %H:%M}"]
    try:
        amount = abs(Decimal(value))
    except InvalidOperation:
        return [value]
    return [f"{amount:,.{places}f}" for places in (2, 4, 8)]


def test_the_text_and_the_json_carry_the_same_fields(warsaw: None):
    """Over a status with no null field but the quote's refusal: the text's
    lines are the table's, and each JSON key's value is on its line."""
    read = status(
        51664,
        "0.00051",
        idle=43501931,
        funding=DEMO_FUNDING,
        withdrawal=RELEASED,
        pending=PENDING_TRANSFER,
    )
    fields = status_fields(read)
    # In order, as SETUP.md lists them: a change here changes that list too.
    assert list(fields) == list(FIELD_LABELS)
    assert [k for k, v in fields.items() if v is None] == ["withdraw_quote_refused"]
    del fields["withdraw_quote_refused"]
    pairs = status_lines(format_status(read))
    lines = dict(pairs)
    assert len(lines) == len(pairs), "a label on two lines"
    assert set(lines) == {label for label in FIELD_LABELS.values() if label}
    for key, label in FIELD_LABELS.items():
        if label is not None and key in fields:
            shown = shown_as(fields[key])
            assert any(on_its_own(form, lines[label]) for form in shown), (key, shown)


def on_its_own(form: str, line: str) -> bool:
    """`form` in `line` as a whole token: `3` is not in `13:00`, nor `0.00`
    in `$0.0010`."""
    # A `.` or `,` belongs to the number only with a digit on its far side.
    token = rf"(?<!\d)(?<!\d[.,]){re.escape(form)}(?!\d)(?![.,]\d)"
    return re.search(token, line) is not None


def test_status_fields_are_null_where_there_is_nothing():
    """No funding payments: the keys stay, the values are null or zero."""
    fields = status_fields(status(0, "0"))
    assert fields["funding_usdc"] == "0"
    assert fields["funding_payments"] == 0
    assert fields["funding_since"] is None
    absent = (
        "withdraw_request_shares",
        "withdraw_request_usdc",
        "withdraw_quote_refused",
        "withdraw_window_ends_at",
        "withdraw_can_redeem",
        "withdraw_shares_to_release",
    )
    assert fields["withdraw_manager_configured"] is False
    assert all(fields[k] is None for k in absent)
    always_present = (
        "total_assets_usdc",
        "spot_market_usdc",
        "cache_drift_usd",
        "total_supply_shares",
        "share_price_usdc",
    )
    assert all(fields[k] is not None for k in always_present)


def test_a_pending_action_shows_as_the_skipped_tick_logs_it(warsaw: None):
    """The JSON under the skipped tick's names and values; the text in local
    time, to the second."""
    read = status(0, "0", pending=PENDING_TRANSFER)
    assert field(format_status(read), "core action") == (
        "transfer #3 pending until 2026-10-26 08:33:20, "
        "timeout 2026-10-26 08:43:20, L1 block 900000123"
    )
    fields = status_fields(read)
    assert fields["core_action_pending"] is True
    skipped = skipped_tick_fields(SkippedTick(pending=PENDING_TRANSFER))
    assert {key: fields[key] for key in skipped} == skipped


def test_a_transfer_with_no_effect_shows_no_timeout(warsaw: None):
    read = status(0, "0", pending=replace(PENDING_TRANSFER, timeout_at=None))
    assert field(format_status(read), "core action") == (
        "transfer #3 pending until 2026-10-26 08:33:20, L1 block 900000123"
    )
    fields = status_fields(read)
    assert (fields["core_action_pending"], fields["timeout_at"]) == (True, None)


def test_a_pending_action_without_a_window_shows_no_until(warsaw: None):
    read = status(0, "0", pending=replace(PENDING_TRANSFER, pending_until=None))
    assert field(format_status(read), "core action") == (
        "transfer #3 pending, timeout 2026-10-26 08:43:20, L1 block 900000123"
    )


@pytest.mark.parametrize(
    ("pending", "flag", "shows_none"),
    [(NOT_PENDING, False, True), (PENDING_TRANSFER, True, False)],
)
def test_the_core_action_line_is_none_unless_pending(
    pending: CorePendingState, flag: bool, shows_none: bool
):
    """`core_action_pending` has no text of its own: the line's `none`."""
    read = status(0, "0", pending=pending)
    assert status_fields(read)["core_action_pending"] == flag
    assert (field(format_status(read), "core action") == "none") == shows_none


@pytest.mark.parametrize(
    ("margin", "pending", "warned"),
    [
        ("0", NOT_PENDING, True),
        # Negative equity is unfunded too, as `is_funded` sees it.
        ("-1", NOT_PENDING, True),
        # The pending action may be the transfer that funds the account.
        ("0", PENDING_TRANSFER, False),
        ("0.01", NOT_PENDING, False),
    ],
)
def test_an_unfunded_core_account_is_warned_about_unless_an_action_is_pending(
    margin: str, pending: CorePendingState, warned: bool
):
    read = status(0, "0", margin=Decimal(margin), pending=pending)
    floor = tick_config().min_trade_usd
    warning = unfunded_warning(read, floor)
    assert (warning is not None) is warned
    if warning is not None:
        assert warning.endswith(unfunded_hint(floor, read.reads.core_usdc.free))


@pytest.mark.parametrize(
    ("margin", "text", "json"),
    [("0", "$0.00", "0.00"), ("-1", "-$1.00", "-1.00"), ("42.96", "$42.96", "42.96")],
)
def test_the_margin_shows_negative_equity_signed(margin: str, text: str, json: str):
    read = status(0, "0", margin=Decimal(margin))
    assert field(format_status(read), "margin") == text
    assert status_fields(read)["margin_usd"] == json


def test_a_released_request(warsaw: None):
    assert format_withdrawal(status(0, "0", withdrawal=RELEASED)) == (
        "withdrawal\n"
        "  requested:       10.00000000 shares ($10.12)\n"
        "  window ends:     2026-09-30 13:00\n"
        "  redeemable:      yes\n"
        "  released:        10.00000000 shares"
    )
    fields = status_fields(status(0, "0", withdrawal=RELEASED))
    assert fields["withdraw_manager_configured"] is True
    assert fields["withdraw_request_shares"] == "10.00000000"
    assert fields["withdraw_request_usdc"] == "10.119991"
    assert fields["withdraw_window_ends_at"] == "2026-09-30T11:00:00Z"
    assert fields["withdraw_can_redeem"] is True
    assert fields["withdraw_shares_to_release"] == "10.00000000"


def test_a_request_not_yet_released():
    pending = replace(RELEASED, can_redeem=False, shares_to_release=0)
    text = format_status(status(0, "0", withdrawal=pending))
    assert field(text, "redeemable") == "no"
    assert field(text, "released") == "0.00000000 shares"
    fields = status_fields(status(0, "0", withdrawal=pending))
    assert fields["withdraw_can_redeem"] is False
    assert fields["withdraw_shares_to_release"] == "0.00000000"


def test_a_request_past_its_window_is_still_shown(warsaw: None):
    """Released, but not redeemed in time: the contract keeps the request,
    no longer redeemable."""
    expired = replace(RELEASED, window_ends_at=DEMO_START, can_redeem=False)
    text = format_status(status(0, "0", withdrawal=expired))
    assert field(text, "requested") == "10.00000000 shares ($10.12)"
    assert field(text, "window ends") == "2026-09-29 13:00"
    assert field(text, "redeemable") == "no"
    fields = status_fields(status(0, "0", withdrawal=expired))
    assert fields["withdraw_request_shares"] == "10.00000000"
    assert fields["withdraw_window_ends_at"] == "2026-09-29T11:00:00Z"
    assert fields["withdraw_can_redeem"] is False


def test_a_redeemed_request_is_not_redeemable():
    """The contract keeps the redeemed request's window with 0 shares, and
    `canWithdraw` stays true for it: still nothing to redeem."""
    redeemed = replace(NO_REQUEST, can_redeem=True, window_ends_at=DEMO_START)
    read = read_withdrawal(FakeWithdraws(DEPOSITOR, redeemed), DEPOSITOR)
    assert (read.request_shares, read.can_redeem) == (0, False)


def test_no_request_reads_none_but_the_released_shares():
    """The released shares are the vault's, not the depositor's: here another
    account's request was released, and ours was never made."""
    leftover = replace(NO_REQUEST, shares_to_release=5 * 10**8)
    text = format_status(status(0, "0", withdrawal=leftover))
    for label in ("requested", "window ends", "redeemable"):
        assert field(text, label) == "none"
    assert field(text, "released") == "5.00000000 shares"
    fields = status_fields(status(0, "0", withdrawal=leftover))
    assert fields["withdraw_manager_configured"] is True
    for key in (
        "withdraw_request_shares",
        "withdraw_request_usdc",
        "withdraw_window_ends_at",
        "withdraw_can_redeem",
    ):
        assert fields[key] is None
    assert fields["withdraw_shares_to_release"] == "5.00000000"


@pytest.mark.parametrize(
    ("account", "read"), [(DEPOSITOR, RELEASED), (SIGNER, NO_REQUEST)]
)
def test_status_reads_the_depositor_s_request(
    account: ChecksumAddress, read: WithdrawalStatus
):
    """Only the depositor's own request: another account's is not shown, but
    the released shares are the vault's, whoever requested them."""
    status_read = read_stub_status(withdrawal=FakeWithdraws(account))
    expected = replace(read, shares_to_release=RELEASED.shares_to_release)
    assert status_read.withdrawal == expected


def test_a_release_short_of_the_request_is_not_redeemable():
    """The window and the release time allow it, but the redeem would revert
    taking the request's shares off a smaller `sharesToRelease`."""
    short = replace(RELEASED, shares_to_release=RELEASED.request_shares - 1)
    read = read_withdrawal(FakeWithdraws(DEPOSITOR, short), DEPOSITOR)
    assert read == replace(short, can_redeem=False)


class NoWithdrawManager:
    """A `PlasmaVault` as the SDK reads a vault without a WithdrawManager."""

    def read_withdraw_manager_address(self, ctx: Web3Context) -> None:
        return None


def test_no_withdraw_manager_is_not_configured():
    vault = cast(PlasmaVault, NoWithdrawManager())
    assert withdraw_reads(cast(Web3Context, None), vault) is None


def test_the_vault_s_withdraw_manager_is_read(alpha_ctx: Web3Context, sandbox: Sandbox):
    manager = withdraw_manager(alpha_ctx, sandbox.vault)
    assert manager is not None
    assert manager.address == sandbox.instance.withdraw_manager
    read = read_withdrawal(
        VaultWithdrawReads(alpha_ctx, sandbox.vault, manager), TEST_WALLET
    )
    assert read == NO_REQUEST


def test_status_reads_the_vault_s_totals():
    assert read_stub_status().totals == TOTALS


@pytest.mark.usefixtures("restore_chain")  # revert the swap
def test_the_spot_market_caches_the_ubtc_alone(
    spot_leg: SpotLeg, funded_sandbox: Sandbox, alpha_ctx: Web3Context
):
    """Its substrates include USDC, the vault's own asset; counting that too
    would show the idle USDC as cache drift."""
    target = Amount(int(Fraction(1_000) / spot_leg.usdc_per_ubtc() * 10**8))
    report = spot_leg.step_towards(target, max_step_usd=None)
    assert_sent_fits_small_block(report.tx)

    totals = read_totals(VaultTotalsReads(alpha_ctx, funded_sandbox.vault))
    held = Fraction(int(spot_leg.read_position_ubtc()), 10**hyperevm.UBTC_DECIMALS)
    spot_units = held * spot_leg.usdc_per_ubtc() * 10**hyperevm.USDC_DECIMALS
    # Right after the swap refreshed it; the fuse rounds down, at most a unit.
    assert 0 <= spot_units - totals.spot_market < 1
    idle = int(spot_leg.read_idle_usdc())
    # Idle is ~19x the $1k swap; a cache that also counted the USDC would
    # exceed idle, so any factor well above 1 tells the two apart.
    assert idle > 10 * totals.spot_market
    # Idle and the spot market, less the management fee accrued since the
    # last realization.
    assert (
        0
        <= idle + totals.spot_market - totals.total_assets
        < totals.total_assets // 10_000
    )
    # USDC's 6 decimals plus the vault's offset of 2; a fork answering 0 fails.
    assert totals.share_decimals == 8
    assert (
        totals.total_supply == funded_sandbox.vault.total_supply().call(alpha_ctx) > 0
    )
    exact_price = Fraction(totals.total_assets * 10**8, totals.total_supply)
    assert 0 <= exact_price - totals.share_price < 1


def test_the_supply_scales_by_the_share_decimals():
    """Not the UBTC's 8: the vault's shares are 18-decimal here."""
    shares_18 = replace(TOTALS, share_decimals=18, total_supply=86 * 10**18)
    read = status(51664, "0.00051", totals=shares_18)
    assert field(format_status(read), "supply") == "86.0000 shares"
    assert status_fields(read)["total_supply_shares"] == "86." + "0" * 18


@pytest.mark.parametrize(
    ("units", "json"), [(43_512_386, "-0.00"), (43_512_387, "0.00")]
)
def test_a_drift_below_a_cent_keeps_its_sign_in_the_json(units: int, json: str):
    """Either side of the leg's $43.5123869; the JSON never writes a `+`."""
    drifted = status(51664, "0.00051", totals=replace(TOTALS, spot_market=units))
    assert status_fields(drifted)["cache_drift_usd"] == json


@pytest.mark.parametrize(
    ("total_assets", "shown"),
    [
        # $0.41 beyond the parts, as a market not listed here would add.
        (87_441_931, "$87.44 (idle $43.50, spot $43.53, other +$0.41)"),
        # $0.02 short of the parts, as a read landing mid-trade can be.
        (87_011_931, "$87.01 (idle $43.50, spot $43.53, other -$0.02)"),
        # The parts exactly: no `other`.
        (87_031_931, "$87.03 (idle $43.50, spot $43.53)"),
        # Below a cent, signed; the parts then may miss the total by a cent.
        (87_031_932, "$87.03 (idle $43.50, spot $43.53, other +$0.00)"),
        (87_035_931, "$87.04 (idle $43.50, spot $43.53, other +$0.00)"),
        (87_027_000, "$87.03 (idle $43.50, spot $43.53, other -$0.00)"),
    ],
)
def test_total_assets_beyond_idle_and_the_markets_is_other(
    total_assets: int, shown: str
):
    read = status(
        51664,
        "0.00051",
        idle=43501931,
        totals=replace(TOTALS, total_assets=total_assets),
    )
    assert field(format_status(read), "total assets") == shown


def test_a_cache_below_the_spot_value_is_a_negative_drift():
    """$0.53 below the leg's $43.5124 now, as after BTC rose since the cache."""
    below = status(51664, "0.00051", totals=replace(TOTALS, spot_market=42_982_387))
    assert field(format_status(below), "cache drift") == "-$0.53"
    assert status_fields(below)["cache_drift_usd"] == "-0.53"


@pytest.mark.parametrize(
    ("usd", "text"),
    [
        (Fraction(53, 100), "+$0.53"),
        (Fraction(-53, 100), "-$0.53"),
        (Fraction(0), "$0.00"),
        (Fraction(-1, 1_000), "-$0.00"),
        (Fraction(1, 1_000), "+$0.00"),
        (Fraction(1_234_567, 100), "+$12,345.67"),
    ],
)
def test_format_signed_usd(usd: Fraction, text: str):
    assert format_signed_usd(usd) == text


def test_funding_fields_are_the_exact_sum_since_the_earliest():
    unordered = (
        funding_entry(1_790_683_200_051, "0.0000005"),
        funding_entry(1_790_679_600_030, "-0.0123"),
    )
    fields = status_fields(status(0, "0", funding=unordered))
    assert fields["funding_usdc"] == "-0.0122995"
    assert fields["funding_payments"] == 2
    assert fields["funding_since"] == "2026-09-29T11:00:00Z"


def test_a_hedge_ahead_is_a_negative_delta():
    assert status_fields(status(51000, "0.00051664"))["spot_ahead_usd"] == "-0.56"


@pytest.mark.parametrize(
    ("flag", "tty", "expected"),
    [
        (True, True, True),
        (False, False, False),
        (None, True, False),
        (None, False, True),
    ],
)
def test_json_output_follows_the_flag_else_stdout(
    monkeypatch: pytest.MonkeyPatch, flag: bool | None, tty: bool, expected: bool
):
    monkeypatch.setattr("sys.stdout.isatty", lambda: tty)
    assert json_output(flag) is expected


@pytest.mark.parametrize(
    ("argv", "flag"), [([], None), (["--json"], True), (["--no-json"], False)]
)
def test_status_takes_json_or_no_json(argv: list[str], flag: bool | None):
    assert _parser().parse_args(["status", *argv]).json is flag


def test_provision_needs_the_expected_tvl():
    with pytest.raises(SystemExit):
        _parser().parse_args(["provision"])


def test_provision_sizes_the_order_cap_from_max_step_usd():
    guards = provision_guards("160", Decimal(30))
    assert guards.expected_tvl_usd6 == 160_000_000
    assert guards.max_order_usd6 == 60_000_000


def test_provision_accepts_an_expected_tvl_of_a_dollar_and_a_matching_step():
    # $1 is the smallest V; the order cap may then be at most $1 too.
    guards = provision_guards("1", Decimal("0.5"))
    assert (guards.expected_tvl_usd6, guards.max_order_usd6) == (1_000_000, 1_000_000)


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("0.5", "at least \\$1"),
        ("0", "positive"),
        ("-160", "not a decimal"),
        ("lots", "not a decimal"),
        ("1.0000001", "7 fractional digits"),
        # A typo the SDK's 88-bit cap field cannot hold: refused before the
        # clone, not by the substrate grant after it.
        ("1" + "0" * 21, "max_position_notional_usd6"),
    ],
)
def test_provision_refuses_a_bad_expected_tvl(raw: str, message: str):
    with pytest.raises(ConfigError, match=message):
        provision_guards(raw, Decimal(25))


def test_provision_refuses_an_order_cap_above_v():
    with pytest.raises(ConfigError, match="above the position cap"):
        provision_guards("40", Decimal(25))


def test_the_provision_prompt_names_every_guard_as_granted():
    # The floor is $15.005: rounded to the cent, the prompt would show a
    # value other than the one granted.
    guards = provision_guards("1500.5", Decimal("25.005"))
    assert format_guards(guards) == (
        "BTC order cap $50.01, BTC position and margin transfer cap $1,500.50,"
        " NAV-jump floor $15.005"
    )


def test_provision_prompts_with_the_environment_s_max_step_usd(
    monkeypatch: pytest.MonkeyPatch,
):
    """Declined at the prompt, so nothing is sent."""
    prompts: list[str] = []
    monkeypatch.setattr("builtins.input", lambda prompt: prompts.append(prompt) or "")
    args = Namespace(expected_tvl_usd="160", name="n", symbol="s")
    ctx = cast(Web3Context, SimpleNamespace(signer=SIGNER))
    assert cmd_provision(args, ctx, {"MAX_STEP_USD": "30"}) == 1
    assert "BTC order cap $60.00" in prompts[0]


class VerifyCalls:
    """Stands in for `vault_admin.verify`: records `max_step_usd`, finds a
    problem, so a command stops right after verifying."""

    def __init__(self) -> None:
        self.max_step_usd: list[Decimal] = []

    def __call__(self, ctx, stack, price_sources, *, max_step_usd: Decimal):
        self.max_step_usd.append(max_step_usd)
        return Verification(problems=["stub problem"], guards=None)


@pytest.fixture
def verify_calls(monkeypatch: pytest.MonkeyPatch) -> VerifyCalls:
    calls = VerifyCalls()
    monkeypatch.setattr("delta_neutral_alpha.vault_admin.verify", calls)
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin._read_stack", lambda ctx, args: None
    )
    return calls


STUB_VAULT = Web3.to_checksum_address("0x" + "cd" * 20)


def test_verify_takes_max_step_usd_from_the_environment(verify_calls: VerifyCalls):
    args = Namespace(vault=STUB_VAULT, price_manager=STUB_VAULT)
    assert cmd_verify(args, cast(Web3Context, None), {"MAX_STEP_USD": "30"}) == 1
    assert verify_calls.max_step_usd == [Decimal(30)]


def test_deposit_verifies_with_the_environment_s_max_step_usd(
    verify_calls: VerifyCalls,
):
    ctx = cast(Web3Context, SimpleNamespace(signer=SIGNER))
    args = deposit_args(STUB_VAULT, STUB_VAULT)
    assert cmd_deposit(args, ctx, {"MAX_STEP_USD": "30"}) == 1
    assert verify_calls.max_step_usd == [Decimal(30)]


@pytest.mark.parametrize("command", [cmd_request_withdraw, cmd_release, cmd_redeem])
def test_withdrawals_verify_with_the_environment_s_max_step_usd(
    verify_calls: VerifyCalls, command: Callable[..., int]
):
    args = Namespace(vault=STUB_VAULT, price_manager=STUB_VAULT)
    ctx = cast(Web3Context, SimpleNamespace(signer=SIGNER))
    assert command(args, ctx, {"MAX_STEP_USD": "30"}) == 1
    assert verify_calls.max_step_usd == [Decimal(30)]


def test_provision_configures_and_verifies_with_the_environment_s_step(
    verify_calls: VerifyCalls, monkeypatch: pytest.MonkeyPatch
):
    """Past the prompt, over stubs: the guards `configure_vault` grants and
    the step `verify` checks them against both come from MAX_STEP_USD."""
    monkeypatch.setattr("builtins.input", lambda prompt: "yes")
    instance = SimpleNamespace(
        plasma_vault=STUB_VAULT, access_manager=STUB_VAULT, price_manager=STUB_VAULT
    )
    monkeypatch.setattr("delta_neutral_alpha.vault_admin._exchange", lambda env: None)
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.with_big_blocks",
        lambda action, *rest: instance,
    )
    granted: list[HyperCoreGuards] = []
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.configure_vault",
        lambda ctx, instance, sources, guards, *, gas_used: granted.append(guards),
    )
    args = Namespace(expected_tvl_usd="160", name="n", symbol="s")
    ctx = cast(Web3Context, SimpleNamespace(signer=SIGNER))
    assert cmd_provision(args, ctx, {"MAX_STEP_USD": "30"}) == 1
    assert granted == [
        HyperCoreGuards(expected_tvl_usd6=160_000_000, max_order_usd6=60_000_000)
    ]
    assert verify_calls.max_step_usd == [Decimal(30)]


def test_the_report_shows_the_guards_read_back(capsys: pytest.CaptureFixture[str]):
    guards = HyperCoreGuards(expected_tvl_usd6=160_000_000, max_order_usd6=50_000_000)
    assert report(Verification(problems=[], guards=guards)) == 0
    assert capsys.readouterr().out == (
        f"Hyper Core guards: {format_guards(guards)}\nPASS\n"
    )


def test_usage_names_the_command_not_the_file(monkeypatch: pytest.MonkeyPatch):
    # As `python3 -m delta_neutral_alpha.vault_admin` sets it.
    monkeypatch.setattr(
        "sys.argv", ["/checkout/src/delta_neutral_alpha/vault_admin.py"]
    )
    assert _parser().format_usage().startswith("usage: vault-admin ")


def test_status_shows_an_isolated_short_the_tick_refuses():
    # Status sends nothing, so it reports the short the tick will not trade.
    venue = StubVenue(position=short_position("0.0002", is_cross=False))
    read = read_stub_status(StubSpotLeg(idle_usdc=100 * _USDC), venue)
    assert read.reads.short_btc == Decimal("0.0002")


def test_status_reads_what_the_tick_reads():
    """Same stubs through `read_status` and `AlphaBot.tick`: the numbers the
    command prints are the ones the bot acts on."""
    held = int(Fraction(50, 100_000) * _UBTC)
    core_usdc = CoreSpotUsdc(total=Decimal("7.5"), hold=Decimal("0.5"))

    def legs() -> tuple[StubSpotLeg, StubVenue]:
        venue = StubVenue(position=short_position("0.0002"))
        return StubSpotLeg(idle_usdc=100 * _USDC, position=held), venue

    def core() -> StubCoreAccount:
        return StubCoreAccount(core_usdc=core_usdc)

    spot, venue, tick_core = *legs(), core()
    report = ran(bot(spot, venue, tick_core))
    spot, venue, status_core = *legs(), core()
    read = read_stub_status(spot, venue, status_core)
    assert read.reads == report.reads
    assert read.reads.spot_ahead_usd == Fraction(30)
    assert read.reads.core_usdc == core_usdc
    assert read.reads.held_ubtc == held
    assert read.reads.short_btc == Decimal("0.0002")
    # And the JSON shows them as the tick event logs them.
    decimals = {
        "spot_decimals": hyperevm.UBTC_DECIMALS,
        "usdc_decimals": hyperevm.USDC_DECIMALS,
    }
    shown, logged = status_fields(read), tick_fields(report, **decimals)
    for key, value in read_fields(report.reads, **decimals).items():
        assert shown[key] == logged[key] == value, key
    assert status_core.read_methods == tick_core.read_methods
    assert "step_towards" not in spot.calls
    assert venue.orders == []


def test_status_reads_the_pending_action_the_tick_stops_at():
    """The vault's first transfer to Core, still pending: the tick stops at
    it, and would fund the unfunded account or stop at it next; status shows
    both, and the legs as they stand while it waits."""
    skipped = bot(StubSpotLeg(), core=StubCoreAccount(PENDING_TRANSFER)).tick()
    venue = StubVenue(account_value=Decimal(0), position=short_position("0.0002"))
    read = read_stub_status(venue=venue, core=StubCoreAccount(PENDING_TRANSFER))
    assert skipped == SkippedTick(pending=read.pending)
    assert read.reads.margin_usd == 0
    assert read.reads.short_btc == Decimal("0.0002")
    assert venue.orders == []


def test_status_reads_the_pending_state_before_either_leg():
    """A failed pending-state read stops status before any leg is read, as
    it stops the tick."""
    spot, venue = StubSpotLeg(), StubVenue()
    unreadable = StubCoreAccount(read_raises=CoreVenueError("unreadable"))
    with pytest.raises(CoreVenueError, match="unreadable"):
        read_stub_status(spot, venue, unreadable)
    assert (spot.calls, venue.reads) == ([], [])


def test_status_stops_at_an_unreadable_core_spot_usdc_as_the_tick_does():
    spot, venue = StubSpotLeg(), StubVenue(position=short_position("0.0002"))
    unreadable = StubCoreAccount(core_usdc_raises=CoreVenueError("spotBalance"))
    with pytest.raises(CoreVenueError, match="spotBalance"):
        read_stub_status(spot, venue, unreadable)
    assert "venue_position" not in venue.read_methods
    assert spot.calls == []


def test_status_reads_the_hedge_s_coin_from_since_on():
    venue = StubVenue(
        funding=[
            funding_entry(1_000, "0.5"),
            funding_entry(2_000, "0.000091"),
            funding_entry(2_000, "0.7", coin="ETH"),
            funding_entry(3_000, "0.000445"),
        ],
    )
    read = read_stub_status(venue=venue, since_ms=2_000)
    assert [(e.time_ms, e.usdc) for e in read.funding] == [
        (2_000, Decimal("0.000091")),
        (3_000, Decimal("0.000445")),
    ]


@pytest.mark.parametrize(
    ("raw", "ms"),
    [
        ("2026-09-29", 1_790_632_800_000),
        ("2026-09-29T13:00", 1_790_679_600_000),
        ("2026-09-29 13:00", 1_790_679_600_000),
        ("2026-09-29T11:00+00:00", 1_790_679_600_000),
    ],
)
def test_since_is_local_time_unless_it_says_otherwise(warsaw: None, raw: str, ms: int):
    assert parse_since(raw) == ms


@pytest.mark.parametrize("raw", ["yesterday", "0001-01-01", "2026-13-01"])
def test_since_rejects_what_is_not_a_date(warsaw: None, raw: str):
    with pytest.raises(ArgumentTypeError, match="not a date"):
        parse_since(raw)


def test_since_defaults_to_the_whole_ledger():
    assert _parser().parse_args(["status"]).since == 0


# --- the quote at the refreshed NAV ------------------------------------------

USD_WAD = 10**18
# The vault's USDC price, from its price manager: $1, normalized to WAD.
ONE_DOLLAR = Price(asset=hyperevm.USDC, amount=Amount(USD_WAD), decimals=Decimals(18))
# The Core account the hedged vault holds now: $10.25 (a fraction of a unit
# beyond it, which the refresh drops), cached at 0.
CORE_USD_WAD = 10_250_000 * 10**12 + 123_456_789_012
# `status`'s spot leg now, $43.5123869...: 17,614 units and a fraction
# below the $43.53 cached.
SPOT_USD_WAD = 43_512_386 * 10**12 + 999_999_999_999


class FakeQuoteReads(FakeTotals):
    """`QuoteReads` over `totals`, the Core account cached at 0, with the
    balance fuses reading `values`; every market's balance fuse is the one
    in `BALANCE_FUSES` unless the vault names `foreign` instead, and the
    dependency graph is `provision`'s unless `graph` replaces it."""

    def __init__(
        self,
        values: dict[FuseAddress, int],
        price: Price = ONE_DOLLAR,
        totals: VaultTotals = TOTALS,
        foreign: tuple[FuseAddress, ...] = (),
        graph: dict[MarketId, list[MarketId]] | None = None,
    ):
        super().__init__(totals)
        self._values = values
        self._price = price
        self._foreign = foreign
        self._graph = {HYPERCORE_MARKET: [ERC20_MARKET]} if graph is None else graph

    def asset_decimals(self) -> int:
        return hyperevm.USDC_DECIMALS

    def asset_price(self) -> Price:
        return self._price

    def cached_market_assets(self, market: MarketId) -> int:
        return {ERC20_MARKET: self._totals.spot_market, HYPERCORE_MARKET: 0}[market]

    def dependencies(self, market: MarketId) -> list[MarketId]:
        return self._graph.get(market, [])

    def is_balance_fuse(self, market: MarketId, fuse: FuseAddress) -> bool:
        return BALANCE_FUSES[market] == fuse and fuse not in self._foreign

    def balance_fuse_usd_wad(self, fuse: FuseAddress) -> int:
        return self._values[fuse]


CONVERGED_NOW = {
    hyperevm.ERC20_BALANCE_FUSE: SPOT_USD_WAD,
    hyperevm.HYPERCORE_BALANCE_FUSE: CORE_USD_WAD,
}


def test_the_quote_revalues_market_55_and_its_dependency():
    """Both refreshed markets swap their cached balance for their value now:
    the Core account added, the spot leg $0.017614 below its cache."""
    assert set(REFRESHED_MARKETS) == {HYPERCORE_MARKET, ERC20_MARKET}
    quote = read_fresh_quote(FakeQuoteReads(CONVERGED_NOW))
    assert quote == FreshQuote(
        total_assets=87_031_931 - 43_530_000 + 43_512_386 + 10_250_000,
        total_supply=TOTALS.total_supply,
        decimals_offset=2,
    )


def test_every_refreshed_market_has_its_balance_fuse():
    assert set(REFRESHED_MARKETS) <= BALANCE_FUSES.keys()


@pytest.mark.parametrize(
    ("reads", "reason"),
    [
        (
            FakeQuoteReads(CONVERGED_NOW, price=replace(ONE_DOLLAR, amount=Amount(0))),
            "prices its asset at 0",
        ),
        (
            FakeQuoteReads(CONVERGED_NOW, foreign=(hyperevm.HYPERCORE_BALANCE_FUSE,)),
            f"market 55's balance fuse is not {hyperevm.HYPERCORE_BALANCE_FUSE}",
        ),
        # The spot leg cached at $43.53, worth nothing now, beside $1 of total
        # assets: a total no vault holds, as a mid-trade read could make.
        (
            FakeQuoteReads(
                dict.fromkeys(CONVERGED_NOW, 0),
                totals=replace(TOTALS, total_assets=10**6),
            ),
            "come to -42530000 units for 8600000000 share units",
        ),
        (
            FakeQuoteReads(
                dict.fromkeys(CONVERGED_NOW, 0),
                totals=replace(TOTALS, total_assets=TOTALS.spot_market),
            ),
            "come to 0 units for 8600000000 share units",
        ),
        # A dependency under market 7: the refresh would revalue market 1,
        # which the quote does not.
        (
            FakeQuoteReads(
                CONVERGED_NOW,
                graph={HYPERCORE_MARKET: [ERC20_MARKET], ERC20_MARKET: [MarketId(1)]},
            ),
            r"reaches markets \[1, 7, 55\], not \[7, 55\]",
        ),
    ],
    ids=[
        "zero price",
        "another balance fuse",
        "total below zero",
        "total zero",
        "a dependency of the dependency",
    ],
)
def test_a_quote_the_vault_would_not_make_is_refused(
    reads: FakeQuoteReads, reason: str
):
    with pytest.raises(ConfigError, match=reason):
        read_fresh_quote(reads)


def test_an_empty_vault_worth_nothing_is_quoted():
    """No shares, so a total of 0 is the vault's own state, not a misread."""
    empty = replace(TOTALS, total_assets=TOTALS.spot_market, total_supply=0)
    reads = FakeQuoteReads(dict.fromkeys(CONVERGED_NOW, 0), totals=empty)
    assert read_fresh_quote(reads).shares_of(10**6) == 10**8


@pytest.mark.parametrize("now", [10_010_000, 9_990_000], ids=["up", "down"])
def test_a_quote_may_move_by_the_tolerance_while_the_prompt_waits(now: int):
    refuse_if_quote_moved("payout", 10_000_000, now, usdc_str)


@pytest.mark.parametrize("now", [10_010_001, 9_989_999], ids=["up", "down"])
def test_a_quote_moved_past_the_tolerance_is_refused(now: int):
    with pytest.raises(ConfigError, match="the payout moved from 10.000000 to"):
        refuse_if_quote_moved("payout", 10_000_000, now, usdc_str)


class RefusingWithdraws(FakeWithdraws):
    """`FakeWithdraws` whose quote is refused, as `read_fresh_quote` refuses."""

    def assets_of(self, shares: int) -> int:
        raise ConfigError("the vault's price manager prices its asset at 0")


def test_a_refused_quote_is_shown_and_refuses_the_redeem(warsaw: None):
    """`status` shows why there is no payout; `redeem` refuses with it."""
    read = read_withdrawal(RefusingWithdraws(DEPOSITOR), DEPOSITOR)
    assert read == replace(
        RELEASED,
        request_usdc=None,
        quote_refused="the vault's price manager prices its asset at 0",
    )
    shown = status(51664, "0.00051", withdrawal=read)
    assert field(format_status(shown), "requested") == (
        "10.00000000 shares (quote refused: the vault's price manager prices its"
        " asset at 0)"
    )
    fields = status_fields(shown)
    assert fields["withdraw_request_usdc"] is None
    assert fields["withdraw_quote_refused"] == read.quote_refused
    with pytest.raises(ConfigError, match="the payout cannot be quoted: the vault"):
        redeemable(read)


def test_no_request_is_not_quoted():
    """Nothing to pay: the quote, and any refusal of it, is never read."""
    assert read_withdrawal(RefusingWithdraws(SIGNER), DEPOSITOR) == replace(
        NO_REQUEST, shares_to_release=RELEASED.shares_to_release
    )


def test_a_market_s_value_rounds_down_twice_as_the_vault_stores_it():
    """$1 at $0.9999 a USDC: 1.0001000100010001 USDC in WAD, rounded down,
    then to 6 decimals, rounded down again."""
    price = replace(ONE_DOLLAR, amount=Amount(999_900_000_000_000_000))
    assert market_assets(USD_WAD, price, hyperevm.USDC_DECIMALS) == 1_000_100
    # A price at other decimals is scaled by them, not assumed WAD.
    price_8 = Price(asset=hyperevm.USDC, amount=Amount(10**8), decimals=Decimals(8))
    assert market_assets(USD_WAD - 1, price_8, hyperevm.USDC_DECIMALS) == 999_999


def test_the_quote_converts_as_the_vault_does():
    """`convertToAssets` and `convertToShares` with the vault's offset of 2,
    rounded down: `RELEASED`'s 10 shares at the cached total are its
    10.119991 USDC."""
    cached = FreshQuote(
        total_assets=TOTALS.total_assets,
        total_supply=TOTALS.total_supply,
        decimals_offset=2,
    )
    assert cached.assets_of(RELEASED.request_shares) == RELEASED.request_usdc
    fresh = read_fresh_quote(FakeQuoteReads(CONVERGED_NOW))
    assert fresh.assets_of(10 * 10**8) == 11_309_804
    assert fresh.shares_of(87 * 10**6) == 7_692_440_805
    # An empty vault: shares at the offset's scale, either way.
    empty = FreshQuote(total_assets=0, total_supply=0, decimals_offset=2)
    assert (empty.shares_of(10**6), empty.assets_of(10**8 + 99)) == (10**8, 10**6)


def test_a_redeem_paid_above_idle_only_at_the_fresh_price_is_refused():
    """Idle USDC that pays the request at the cached price, but not after the
    refresh adds the Core account."""
    fresh = read_fresh_quote(FakeQuoteReads(CONVERGED_NOW))
    idle = RELEASED.payout_usdc()
    refuse_unless_idle_pays(idle, idle)
    with pytest.raises(ConfigError, match="less than the 11.309804 USDC"):
        refuse_unless_idle_pays(idle, fresh.assets_of(RELEASED.request_shares))


# --- withdrawal commands -----------------------------------------------------

REQUESTED_AT = 1_790_600_000
REQUEST = WithdrawRequestInfo(
    shares=Shares(10**8),
    end_withdraw_window_timestamp=Timestamp(REQUESTED_AT + WITHDRAW_WINDOW_S),
    can_withdraw=False,
    withdraw_window_in_seconds=Period(WITHDRAW_WINDOW_S),
)


def release_at(
    request: WithdrawRequestInfo = REQUEST,
    now: int = REQUESTED_AT + 60,
    last_release: int = 0,
    shares_to_release: int = 0,
    idle_usdc: int = 2 * 10**6,
    drop_released: bool = False,
) -> int:
    return release_time(
        request,
        now=now,
        last_release=last_release,
        shares_to_release=shares_to_release,
        idle_usdc=idle_usdc,
        drop_released=drop_released,
        payout_usdc=10**6,
    )


@pytest.mark.parametrize(
    ("overrides", "released_at"),
    [
        ({}, REQUESTED_AT + 59),
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT + 1},
            REQUESTED_AT + 59,
        ),
        # The accepting side of each boundary the refusals below test.
        (
            {"now": REQUESTED_AT + WITHDRAW_WINDOW_S - 60},
            REQUESTED_AT + WITHDRAW_WINDOW_S - 61,
        ),
        ({"now": REQUESTED_AT + 2}, REQUESTED_AT + 1),
        ({"last_release": REQUESTED_AT + 59}, REQUESTED_AT + 59),
        ({"idle_usdc": 10**6}, REQUESTED_AT + 59),
        ({"shares_to_release": 7, "drop_released": True}, REQUESTED_AT + 59),
    ],
    ids=[
        "a second before now",
        "already released",
        "60 s of the window left",
        "2 s old",
        "at the last release",
        "idle exactly the payout",
        "another released, dropped on purpose",
    ],
)
def test_a_release_the_contract_takes_is_a_second_before_now(
    overrides: dict[str, Any], released_at: int
):
    assert release_at(**overrides) == released_at


@pytest.mark.parametrize(
    ("overrides", "reason"),
    [
        ({"request": replace(REQUEST, shares=Shares(0))}, "no withdrawal request"),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S}, "window ends in 0s"),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S + 3600}, "window ended 1h00m ago"),
        (
            {"request": replace(REQUEST, withdraw_window_in_seconds=Period(2 * 10**9))},
            "predates a change of the withdraw window",
        ),
        ({"now": REQUESTED_AT + WITHDRAW_WINDOW_S - 59}, "window ends in 59s"),
        ({"now": REQUESTED_AT + 1}, "under 2 s old"),
        ({"last_release": REQUESTED_AT + 60}, "the last release is at"),
        ({"shares_to_release": 7}, "released for another request"),
        # The same size, but released before this request was made.
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT - 1},
            "released for another request",
        ),
        (
            {"shares_to_release": REQUEST.shares, "last_release": REQUESTED_AT},
            "released for another request",
        ),
        ({"idle_usdc": 10**6 - 1}, "less than the 1.000000 USDC"),
    ],
    ids=[
        "no request",
        "at the end",
        "ended",
        "window changed",
        "too near the end",
        "same block",
        "earlier than the last",
        "another released",
        "another of the same size released",
        "another of the same size released with it",
        "idle short",
    ],
)
def test_a_release_the_contract_would_refuse_is_refused(
    overrides: dict[str, Any], reason: str
):
    with pytest.raises(ConfigError, match=reason):
        release_at(**overrides)


def redeemable(
    withdrawal: WithdrawalStatus = RELEASED,
    held_shares: int = RELEASED.request_shares,
    idle_usdc: int = RELEASED.payout_usdc(),
) -> None:
    refuse_unless_redeemable(withdrawal, held_shares=held_shares, idle_usdc=idle_usdc)


@pytest.mark.parametrize(
    ("withdrawal", "overrides", "reason"),
    [
        (NO_REQUEST, {}, "no withdrawal request"),
        (replace(RELEASED, can_redeem=False), {}, "not redeemable"),
        (RELEASED, {"held_shares": RELEASED.request_shares - 1}, "fewer than the"),
        (
            RELEASED,
            {"idle_usdc": RELEASED.payout_usdc() - 1},
            "less than the 10.119991 USDC",
        ),
    ],
    ids=["no request", "not released", "shares short", "idle short"],
)
def test_a_redeem_that_would_revert_is_refused(
    withdrawal: WithdrawalStatus, overrides: dict[str, int], reason: str
):
    with pytest.raises(ConfigError, match=reason):
        redeemable(withdrawal, **overrides)


def test_a_released_request_held_and_covered_by_idle_is_redeemable():
    redeemable()


def test_shares_parse_at_the_vault_s_decimals():
    assert parse_units("1.5", "--shares", 8, parse_shares) == 150_000_000
    with pytest.raises(ConfigError, match="--shares: shares .* 9 fractional digits"):
        parse_units("0.000000001", "--shares", 8, parse_shares)
    # 29 significant digits: one more than a default-context Decimal holds.
    with pytest.raises(ConfigError, match="--shares: shares .* 19 fractional digits"):
        parse_units("1234567890.1234567890123456789", "--shares", 18, parse_shares)


@pytest.mark.parametrize(
    ("seconds", "age"),
    [
        (0, "0s"),
        (59, "59s"),
        (60, "1m"),
        (3_599, "59m"),
        (3_600, "1h00m"),
        (3_900, "1h05m"),
        (86_400, "24h00m"),
        (-5, "0s"),
    ],
)
def test_format_age(seconds: int, age: str):
    assert format_age(seconds) == age


def withdraw_args(sandbox: Sandbox, **extra: Any) -> Namespace:
    return Namespace(
        vault=sandbox.instance.plasma_vault,
        price_manager=sandbox.instance.price_manager,
        **extra,
    )


def assert_one_small_batch_since(ctx: Web3Context, head: int) -> None:
    """One transaction sent after block `head`, under the small-block ceiling;
    anvil mines each transaction in a block of its own."""
    blocks = [
        ctx.web3.eth.get_block(number)
        for number in range(head + 1, ctx.web3.eth.block_number + 1)
    ]
    assert [len(block.get("transactions", [])) for block in blocks] == [1]
    gas_used = blocks[0].get("gasUsed")
    assert gas_used is not None
    assert_fits_small_block(gas_used)


@pytest.mark.usefixtures("restore_chain")  # the request, release and redeem
def test_request_release_and_redeem(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """The sandbox's own WithdrawManager, the test wallet as depositor and
    ALPHA."""
    sandbox = funded_sandbox
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    prompts: list[str] = []
    monkeypatch.setattr(
        "builtins.input", lambda prompt: prompts.append(prompt) or "yes"
    )
    manager = WithdrawManager(sandbox.instance.withdraw_manager)
    if manager.get_withdraw_window().call(alpha_ctx) == 0:
        manager.update_withdraw_window(Period(WITHDRAW_WINDOW_S)).send(alpha_ctx)
    window = manager.get_withdraw_window().call(alpha_ctx)
    reads = VaultWithdrawReads(alpha_ctx, sandbox.vault, manager)
    one_share = 10 ** sandbox.vault.decimals().call(alpha_ctx)
    web3 = alpha_ctx.web3

    head = web3.eth.block_number
    assert cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    requested = read_withdrawal(reads, TEST_WALLET)
    assert requested.request_shares == one_share
    assert requested.window_ends_at == latest_timestamp(alpha_ctx) + window
    assert (requested.can_redeem, requested.shares_to_release) == (False, 0)
    assert 0 < requested.payout_usdc() == reads.assets_of(one_share)

    # The release names now - 1, which must postdate the request: advance 2 s.
    web3.provider.make_request(RPCEndpoint("evm_increaseTime"), [2])
    web3.provider.make_request(RPCEndpoint("evm_mine"), [])
    head = web3.eth.block_number
    assert cmd_release(withdraw_args(sandbox, drop_released=False), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    released = read_withdrawal(reads, TEST_WALLET)
    assert (released.can_redeem, released.shares_to_release) == (True, one_share)
    # Replaced now, the released request could never be redeemed.
    with pytest.raises(ConfigError, match="is released: redeem it first"):
        cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {})

    # A Core account the vault has not cached: the redeem's refresh values it,
    # so the payout is above the cached price's.
    install_flat_core_account(anvil)
    usdc_before = sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx)
    payout = reads.assets_of(one_share)
    cached = sandbox.vault.convert_to_assets(Shares(one_share)).call(alpha_ctx)
    assert payout > cached
    head = web3.eth.block_number
    assert cmd_redeem(withdraw_args(sandbox), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)
    # The feed's age depends on the earlier tests' time travel: its shape only.
    assert re.search(
        rf"for {usdc_str(payout)} USDC at the share price after the refresh,"
        r" fees not counted, which only lower it \(UBTC price \w+ old\)\.",
        prompts[-1],
    )
    # Paid at the refreshed price, so above the cached one; at most the quote,
    # since the clone's performance fee takes its share of the gain the
    # refresh finds (90 % of it reaches the depositor).
    received = sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx) - usdc_before
    assert cached < received <= payout
    redeemed = read_withdrawal(reads, TEST_WALLET)
    assert (redeemed.request_shares, redeemed.shares_to_release) == (0, 0)
    assert not redeemed.can_redeem

    # A new cycle starts after a completed one.
    head = web3.eth.block_number
    assert cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {}) == 0
    assert_one_small_batch_since(alpha_ctx, head)


@pytest.mark.usefixtures("restore_chain")  # the request, release and Core account
def test_redeem_refuses_a_payout_that_moved_while_the_prompt_waited(
    anvil: AnvilForkContainer,
    alpha_ctx: Web3Context,
    funded_sandbox: Sandbox,
    monkeypatch: pytest.MonkeyPatch,
):
    """The Core account gains $250 while `redeem`'s prompt waits: 0.25 % of
    the vault, past `QUOTE_TOLERANCE_BPS`. Nothing is sent."""
    sandbox = funded_sandbox
    monkeypatch.setattr(
        "delta_neutral_alpha.vault_admin.MAINNET_PRICE_SOURCES", SANDBOX_PRICE_SOURCES
    )
    install_flat_core_account(anvil)

    def answer(prompt: str) -> str:
        if prompt.startswith("Redeem"):
            core_precompiles.install_account_margin_summary(
                anvil,
                HyperCoreAccountMarginSummary(
                    account_value=CORE_PERP_ACCOUNT_VALUE_USDC + 250 * 10**6,
                    margin_used=0,
                    ntl_pos=0,
                    raw_usd=0,
                ),
            )
        return "yes"

    monkeypatch.setattr("builtins.input", answer)
    manager = WithdrawManager(sandbox.instance.withdraw_manager)
    if manager.get_withdraw_window().call(alpha_ctx) == 0:
        manager.update_withdraw_window(Period(WITHDRAW_WINDOW_S)).send(alpha_ctx)
    web3 = alpha_ctx.web3
    assert cmd_request_withdraw(withdraw_args(sandbox, shares="1"), alpha_ctx, {}) == 0
    web3.provider.make_request(RPCEndpoint("evm_increaseTime"), [2])
    web3.provider.make_request(RPCEndpoint("evm_mine"), [])
    assert cmd_release(withdraw_args(sandbox, drop_released=False), alpha_ctx, {}) == 0
    usdc_before = sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx)
    head = web3.eth.block_number
    with pytest.raises(ConfigError, match="the payout moved from"):
        cmd_redeem(withdraw_args(sandbox), alpha_ctx, {})
    assert web3.eth.block_number == head
    assert sandbox.usdc.balance_of(TEST_WALLET).call(alpha_ctx) == usdc_before
