"""Operator commands for the mainnet vault: provision it, verify it, deposit,
withdraw, and show where the strategy stands.

    uv run vault-admin provision --expected-tvl-usd 160 [--name ...] [--symbol ...]
    uv run vault-admin verify --vault 0x... --price-manager 0x...
    uv run vault-admin deposit --vault 0x... --price-manager 0x... --usdc 87
    uv run vault-admin request-withdraw --vault 0x... --price-manager 0x... \
        --shares 10
    uv run vault-admin release --vault 0x... --price-manager 0x... \
        [--drop-released]
    uv run vault-admin redeem --vault 0x... --price-manager 0x...
    uv run vault-admin big-blocks-off
    uv run vault-admin status [--since 2026-09-29T13:00] [--json]

Mainnet only: every command refuses to run unless `PROVIDER_URL` is HyperEVM
mainnet (see `config.refuse_unless_mainnet`). The fork is provisioned by the
test fixture instead; pointed at a fork, this tool would still toggle the real
key's big-block flag on Hyper Core, which has no fork.

The key comes from `PRIVATE_KEY` only, never from argv, where it would land in
shell history. It signs both the EVM transactions and the big-block toggle,
which Core accepts only from the EVM address itself, not from an agent.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal
from fractions import Fraction
from typing import Literal, Protocol, TypeVar

from dotenv import load_dotenv
from eth_account import Account
from eth_typing import ChecksumAddress
from hyperliquid.exchange import Exchange
from hyperliquid.utils.constants import MAINNET_API_URL
from ipor_fusion import (
    ERC20,
    Amount,
    Decimals,
    FuseAddress,
    FusionInstance,
    MarketId,
    OracleMappingReader,
    PlasmaVault,
    Price,
    PriceOracleMiddlewareManager,
    Shares,
    Web3Context,
    WithdrawManager,
    WithdrawRequestInfo,
    parse_amount,
    parse_shares,
)
from ipor_fusion.hypercore import HYPERCORE_MARKET, USD6_DECIMALS
from ipor_fusion.readers.oracle_mapping import WAD_DECIMALS
from web3 import Web3
from web3.constants import ADDRESS_ZERO
from web3.exceptions import TimeExhausted
from web3.types import RPCEndpoint, Timestamp

from delta_neutral_alpha import hl_info, hyperevm
from delta_neutral_alpha.alpha_bot import (
    MARGIN_LEVERAGE,
    CapitalTargets,
    CoreAccountProtocol,
    SpotLegProtocol,
    action_class_name,
    capital_targets,
    core_usdc_fields,
    core_venue_from_config,
    format_btc,
    pending_fields,
    spot_leg_from_config,
    target_fields,
)
from delta_neutral_alpha.config import (
    ConfigError,
    load_config,
    parse_max_step_usd,
    read_secret,
    refuse_unless_mainnet,
)
from delta_neutral_alpha.core_venue import FundingEntry, is_funded
from delta_neutral_alpha.core_venue_vault import CorePendingState, CoreSpotUsdc
from delta_neutral_alpha.logging_config import (
    decimal_to_str,
    units_to_str,
    usd_to_str,
    utc_time,
)
from delta_neutral_alpha.perp_leg import PerpLeg
from delta_neutral_alpha.provisioning import (
    BALANCE_FUSES,
    ERC20_MARKET,
    HYPERCORE_DEPENDENCIES,
    USD6,
    HyperCoreGuards,
    PriceSources,
    VaultStack,
    Verification,
    clone_vault,
    configure_vault,
    order_cap_usd6,
    scrub_urls,
    verify,
)

T = TypeVar("T")
Units = TypeVar("Units", bound=int)

MAINNET_PRICE_SOURCES = PriceSources(
    usdc=hyperevm.USDC_PRICE_FEED, ubtc=hyperevm.UBTC_PRICE_FEED
)
DEFAULT_NAME = "Delta-Neutral BTC Demo"
DEFAULT_SYMBOL = "dnBTCd"

# Big blocks come about once a minute; the flag is expected well within two.
BIG_BLOCK_TIMEOUT_S = 120.0
# web3 stops waiting for a receipt after 120s, which a big-block transaction can
# outlast while still in flight; this allows ~10 more big blocks for it to land.
LANDING_TIMEOUT_S = 600.0
POLL_S = 2.0
# Of the request's window, what a release must leave for the redeem after it:
# a redeem lands a block or more later and must land within the window.
REDEEM_MARGIN_S = 60
# How far a quote may move between the prompt and the send (`deposit`'s
# shares, `redeem`'s payout): a tick trading in between, a new UBTC price or
# the Core account's PnL reprice it, while the fee accrual between blocks
# moves it a few units only.
QUOTE_TOLERANCE_BPS = 10
BPS_IN_ONE = 10_000


def big_blocks_flag(ctx: Web3Context, address: ChecksumAddress) -> bool:
    """The address's big-block flag, from HyperEVM's own RPC method."""
    response = ctx.web3.provider.make_request(
        RPCEndpoint("eth_usingBigBlocks"), [address]
    )
    if "result" not in response:
        raise RuntimeError(f"eth_usingBigBlocks failed: {response.get('error')}")
    return bool(response["result"])


def mined_nonce(ctx: Web3Context, address: ChecksumAddress) -> int:
    """How many transactions from `address` have been mined.

    Only the "latest" count: HyperEVM's RPC does not support the "pending"
    tag, so whether a transaction is still in flight has to be inferred from
    this number not moving."""
    return ctx.web3.eth.get_transaction_count(address, "latest")


def wait_until(
    condition: Callable[[], bool], timeout_s: float, what: str, poll_s: float = POLL_S
) -> None:
    """Poll `condition` until it holds; `TimeoutError` naming `what` if it
    does not within `timeout_s`."""
    deadline = time.monotonic() + timeout_s
    while not condition():
        if time.monotonic() >= deadline:
            raise TimeoutError(f"{what}: not after {timeout_s:.0f}s")
        time.sleep(poll_s)


def request_big_blocks(exchange: Exchange, enable: bool) -> None:
    """Sign the flag change on Core; `RuntimeError` if Core rejects it."""
    response = exchange.use_big_blocks(enable)
    if response.get("status") != "ok":
        raise RuntimeError(f"use_big_blocks({enable}) rejected: {response}")


def set_big_blocks(
    exchange: Exchange,
    enable: bool,
    flag: Callable[[], bool],
    *,
    force: bool = False,
    timeout_s: float = BIG_BLOCK_TIMEOUT_S,
    poll_s: float = POLL_S,
) -> None:
    """Set the signer's big-block flag and wait until the EVM side reports it.

    Reads the flag before signing anything on Core, so an RPC that cannot
    report it (a fork has no `eth_usingBigBlocks`) fails before the real flag
    changes rather than after, and a flag already set sends nothing -- unless
    `force`, for a change Core may have accepted that the EVM does not show
    yet. Waits rather than trusting the exchange's "ok": the next transaction
    is routed by the flag the EVM sees, not by the one Core has accepted."""
    if not force and flag() == enable:
        return
    request_big_blocks(exchange, enable)
    wait_until(
        lambda: flag() == enable, timeout_s, f"big-block flag set to {enable}", poll_s
    )


def with_big_blocks(
    action: Callable[[], T],
    exchange: Exchange,
    flag: Callable[[], bool],
    nonce: Callable[[], int],
    *,
    flag_timeout_s: float = BIG_BLOCK_TIMEOUT_S,
    landing_timeout_s: float = LANDING_TIMEOUT_S,
    poll_s: float = POLL_S,
) -> T:
    """`action`'s result, with the big-block flag on for it alone.

    From the moment the switch-on is sent, the flag is switched off again
    whatever happens, and without trusting the EVM's reading of it: a
    switch-on that timed out, or whose answer was lost, can still land, and a
    cleanup that believed "already off" would leave it on. A redundant
    switch-off costs nothing. Left on, every transaction from the key, the
    bot's included, waits for a big block.

    Two exceptions, both warnings rather than errors, since `action` has
    already happened (a clone that cannot be undone):

    - `action` gave up waiting for a receipt (`TimeExhausted`) and `nonce`
      does not move within `landing_timeout_s`, or cannot be read: the flag
      stays on. The transaction is still in flight, it fits only a big block,
      and clearing the flag under it would strand it and every later nonce;
    - clearing the flag fails. What follows works in big blocks too, only
      slower."""
    is_switch_off_needed = False
    in_flight_from: int | None = None
    try:
        # Read before signing: an RPC without the flag fails here, unchanged.
        already_on = flag()
        # Before the request, not after: a request that raises may still have
        # reached Core (a lost answer), and then only a switch-off undoes it.
        is_switch_off_needed = True
        if not already_on:
            request_big_blocks(exchange, True)
        wait_until(flag, flag_timeout_s, "big-block flag set to True", poll_s)
        sent_from = nonce()
        try:
            return action()
        except TimeExhausted:
            in_flight_from = sent_from
            raise
    finally:
        if is_switch_off_needed:
            _clear_big_blocks(
                exchange,
                flag,
                nonce,
                in_flight_from,
                flag_timeout_s=flag_timeout_s,
                landing_timeout_s=landing_timeout_s,
                poll_s=poll_s,
            )


def _clear_big_blocks(
    exchange: Exchange,
    flag: Callable[[], bool],
    nonce: Callable[[], int],
    in_flight_from: int | None,
    *,
    flag_timeout_s: float,
    landing_timeout_s: float,
    poll_s: float,
) -> None:
    """`with_big_blocks`'s cleanup: warns, never raises, so the action's own
    outcome is what reaches the caller."""
    if in_flight_from is not None:
        try:
            wait_until(
                lambda: nonce() > in_flight_from,
                landing_timeout_s,
                "the in-flight transaction mined",
                poll_s,
            )
        except Exception as exc:
            _warn(
                f"big-block flag left ON: a transaction from the key may still "
                f"be in flight ({type(exc).__name__}: {scrub_urls(str(exc))}), "
                f"and it fits only a big block. Run `vault-admin "
                f"big-blocks-off` once it has landed, before starting the bot"
            )
            return
    try:
        set_big_blocks(
            exchange, False, flag, force=True, timeout_s=flag_timeout_s, poll_s=poll_s
        )
    except Exception as exc:
        _warn(
            f"big-block flag not cleared ({type(exc).__name__}: "
            f"{scrub_urls(str(exc))}); run `vault-admin big-blocks-off` "
            f"before starting the bot"
        )


def parse_units(
    raw: str, flag: str, decimals: int, parse: Callable[[str, Decimals], Units]
) -> Units:
    """A positive amount given as `flag`, e.g. "87.5", scaled by
    10**`decimals` to integer units exactly by `parse`
    (`ipor_fusion.parse_amount` or `parse_shares`)."""
    try:
        units = parse(raw, Decimals(decimals))
    except ValueError as exc:
        raise ConfigError(f"{flag}: {exc}") from exc
    if units == 0:
        raise ConfigError(f"{flag} must be positive; got {raw!r}")
    return units


def parse_usdc(raw: str) -> Amount:
    """A positive USDC amount, e.g. "87.5", in token units."""
    return parse_units(raw, "--usdc", hyperevm.USDC_DECIMALS, parse_amount)


def confirm(prompt: str) -> bool:
    return input(f"{prompt} Type 'yes' to proceed: ").strip() == "yes"


def report(verification: Verification) -> int:
    """Print the guards `verify` read back, its findings, and PASS or FAIL;
    the process exit code. The guards first: `verify` passes any V the
    guards agree on, so the operator is the one to check it."""
    if verification.guards is not None:
        print(f"Hyper Core guards: {format_guards(verification.guards)}")
    for problem in verification.problems:
        print(problem)
    if verification.problems:
        print(f"FAIL: {len(verification.problems)} problem(s)")
        return 1
    print("PASS")
    return 0


def provision_guards(raw_expected_tvl: str, max_step_usd: Decimal) -> HyperCoreGuards:
    """The Hyper Core guards for `--expected-tvl-usd` and the bot's
    `MAX_STEP_USD`; `ConfigError` for a value they refuse."""
    expected_tvl = parse_units(
        raw_expected_tvl, "--expected-tvl-usd", USD6_DECIMALS, parse_amount
    )
    try:
        return HyperCoreGuards(
            expected_tvl_usd6=expected_tvl,
            max_order_usd6=order_cap_usd6(max_step_usd),
        )
    except ValueError as exc:
        raise ConfigError(str(exc)) from exc


def format_guards(guards: HyperCoreGuards) -> str:
    """The guards in dollars, as `provision`'s prompt and `report` name
    them: to the cent, or to the digit a value needs, so that what the
    operator reads is what is granted."""

    def usd(usd6: int) -> str:
        value = Fraction(usd6, USD6)
        places = next(
            p for p in range(2, USD6_DECIMALS + 1) if (value * 10**p).denominator == 1
        )
        return format_usd(value, places)

    return (
        f"BTC order cap {usd(guards.max_order_usd6)}, BTC position and margin"
        f" transfer cap {usd(guards.expected_tvl_usd6)}, NAV-jump floor"
        f" {usd(guards.nav_jump_floor_usd6)}"
    )


def cmd_provision(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Clone in a big block, configure, then verify; the exit code."""
    signer = _signer(ctx)
    max_step_usd = parse_max_step_usd(env)
    guards = provision_guards(args.expected_tvl_usd, max_step_usd)
    if not confirm(
        f"Clone '{args.name}' ({args.symbol}) on HyperEVM mainnet, owned by"
        f" {signer}, with {format_guards(guards)}. Not resumable: a failed run"
        f" leaves a vault behind."
    ):
        return 1
    gas_used: dict[str, int] = {}

    def clone() -> FusionInstance:
        """Clone and print the new stack's addresses."""
        instance = clone_vault(
            ctx, name=args.name, symbol=args.symbol, gas_used=gas_used
        )
        # At once, before anything else can fail: the run is not resumable, so
        # this is the only record of where the vault stack is.
        print("cloned:")
        for field in fields(instance):
            print(f"  {field.name}: {getattr(instance, field.name)}")
        return instance

    instance = with_big_blocks(
        clone,
        _exchange(env),
        lambda: big_blocks_flag(ctx, signer),
        lambda: mined_nonce(ctx, signer),
    )
    configure_vault(ctx, instance, MAINNET_PRICE_SOURCES, guards, gas_used=gas_used)
    for label, gas in gas_used.items():
        print(f"gas {label}: {gas}")
    return report(verify_vault(ctx, VaultStack.from_instance(instance), max_step_usd))


def cmd_verify(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    return report(verify_from_args(ctx, args, env))


def verify_vault(
    ctx: Web3Context, stack: VaultStack, max_step_usd: Decimal
) -> Verification:
    """`verify` against the mainnet price sources and the bot's step."""
    return verify(ctx, stack, MAINNET_PRICE_SOURCES, max_step_usd=max_step_usd)


def verify_from_args(
    ctx: Web3Context, args: argparse.Namespace, env: Mapping[str, str]
) -> Verification:
    """`verify_vault` of the stack `--vault` and `--price-manager` name, with
    the environment's `MAX_STEP_USD`."""
    return verify_vault(ctx, _read_stack(ctx, args), parse_max_step_usd(env))


def cmd_deposit(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Verify the vault first: the approval goes to whatever `--vault` says,
    and a mistyped address would get the allowance.

    The shares are priced after the capital-flow pre-hook's refresh, so the
    prompt quotes them at `read_fresh_quote`'s price, with the cached one
    beside it; quoted again after the prompt, as `redeem` does."""
    signer = _signer(ctx)
    amount = parse_usdc(args.usdc)
    if report(verify_from_args(ctx, args, env)):
        print(f"refusing to deposit into {args.vault}", file=sys.stderr)
        return 1
    usdc = ERC20(hyperevm.USDC)
    held = usdc.balance_of(signer).call(ctx)
    if held < amount:
        raise ConfigError(f"{signer} holds {held} USDC units, less than {amount}")
    vault = PlasmaVault(args.vault)
    reads = VaultQuoteReads(ctx, vault)
    share_decimals = reads.share_decimals()
    quote = read_fresh_quote(reads)
    shares = quote.shares_of(amount)
    if shares == 0:
        raise ConfigError(f"{args.usdc} USDC buys no share unit at the refreshed price")
    fresh_price = share_price_str(quote.assets_of(10**share_decimals))
    cached_price = share_price_str(reads.share_price(share_decimals))
    usdc_amount = Decimal(int(amount)).scaleb(-hyperevm.USDC_DECIMALS)
    if not confirm_with_price_age(
        ctx,
        args.price_manager,
        f"Deposit {usdc_amount} USDC ({amount} units) from {signer} into"
        f" {args.vault} for {units_to_str(shares, share_decimals)} shares at"
        f" {fresh_price} a share ({cached_price} cached), fees not counted",
    ):
        return 1
    refuse_if_quote_moved(
        "shares",
        shares,
        read_fresh_quote(VaultQuoteReads(ctx, vault)).shares_of(amount),
        lambda units: f"{units_to_str(units, share_decimals)} shares",
    )
    usdc.approve(args.vault, amount).send(ctx)
    vault.deposit(amount, signer).send(ctx)
    print(f"shares held by {signer}: {vault.balance_of(signer).call(ctx)}")
    print(f"vault total assets: {vault.total_assets().call(ctx)} USDC units")
    return 0


def confirm_with_price_age(
    ctx: Web3Context, price_manager: ChecksumAddress, prompt: str
) -> bool:
    """`confirm(prompt)` ending with the age of the UBTC price, at which the
    refresh values the spot leg, however old. The age never refuses; a UBTC
    source that cannot be read does (`read_ubtc_price_age`)."""
    age = read_ubtc_price_age(ctx, price_manager)
    return confirm(f"{prompt} (UBTC price {format_age(age)} old).")


def share_price_str(
    usdc_units: int, usdc_decimals: int = hyperevm.USDC_DECIMALS
) -> str:
    """A whole share's value, to four decimals: `deposit`'s prompt and
    `status`."""
    return format_usd(Fraction(usdc_units, 10**usdc_decimals), places=4)


def refuse_if_quote_moved(
    what: str, prompted: int, now: int, show: Callable[[int], str]
) -> None:
    """`deposit` and `redeem` quote again after their prompt: `ConfigError`
    if the quote moved by more than `QUOTE_TOLERANCE_BPS` while it waited."""
    if abs(now - prompted) * BPS_IN_ONE > prompted * QUOTE_TOLERANCE_BPS:
        raise ConfigError(
            f"the {what} moved from {show(prompted)} to {show(now)} while the"
            f" prompt waited; run again"
        )


def read_ubtc_price_age(ctx: Web3Context, price_manager: ChecksumAddress) -> int:
    """Seconds since the UBTC price source `price_manager` names last updated,
    against the latest block; negative for an update the node has not seen a
    block for yet (`format_age` shows it as 0s). The source is a push feed:
    its price is as old as its last update, however recent the block.

    `ConfigError` without a UBTC source of its own (the price manager falls
    back to its global middleware, whose source this does not resolve) and
    for a source whose `latestRoundData()` read fails: the SDK's read gives no
    cause, so a revert and an RPC error look the same."""
    source = (
        PriceOracleMiddlewareManager(price_manager)
        .get_source_of_asset_price(hyperevm.UBTC)
        .call(ctx)
    )
    if source == ADDRESS_ZERO:
        raise ConfigError(f"{price_manager} names no UBTC price source of its own")
    round_data = OracleMappingReader(ctx, price_manager).feed_latest_round_data(source)
    if round_data is None:
        raise ConfigError(
            f"UBTC price source {source} did not answer latestRoundData()"
            f" (it reverted, or the read failed)"
        )
    _, _, _, updated_at, _ = round_data
    return latest_block_timestamp(ctx) - updated_at


def withdraw_stack(
    ctx: Web3Context, args: argparse.Namespace, env: Mapping[str, str]
) -> tuple[PlasmaVault, WithdrawManager] | None:
    """`--vault`, verified as `deposit` verifies it, and its WithdrawManager
    (`withdraw_manager`); `None` if `verify` fails, `ConfigError` if the vault
    has no WithdrawManager."""
    if report(verify_from_args(ctx, args, env)):
        print(f"refusing to withdraw from {args.vault}", file=sys.stderr)
        return None
    vault = PlasmaVault(args.vault)
    manager = withdraw_manager(ctx, vault)
    if manager is None:
        raise ConfigError(f"{args.vault} has no WithdrawManager")
    return vault, manager


def cmd_request_withdraw(
    args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]
):
    """Request `--shares` of the signer's shares for withdrawal. The request
    replaces the signer's earlier one and restarts its window; refused while
    that one is released and redeemable."""
    signer = _signer(ctx)
    stack = withdraw_stack(ctx, args, env)
    if stack is None:
        return 1
    vault, manager = stack
    decimals = vault.decimals().call(ctx)
    shares = parse_units(args.shares, "--shares", decimals, parse_shares)
    held = vault.balance_of(signer).call(ctx)
    if held < shares:
        raise ConfigError(
            f"{signer} holds {units_to_str(held, decimals)} shares, fewer than"
            f" {args.shares}"
        )
    current = read_withdrawal(VaultWithdrawReads(ctx, vault, manager), signer)
    if current.can_redeem:
        # Replaced, it could never be redeemed, and its release would make
        # `release` refuse the new request.
        raise ConfigError(
            f"the current request ({units_to_str(current.request_shares, decimals)}"
            f" shares) is released: redeem it first"
        )
    earlier = current.request_shares
    replaces = (
        f"; replaces the request for {units_to_str(earlier, decimals)} shares"
        if earlier
        else ""
    )
    if not confirm(
        f"Request {args.shares} shares of {signer} for withdrawal from"
        f" {args.vault}{replaces}."
    ):
        return 1
    manager.request_shares(shares).send(ctx)
    request = manager.request_info(signer).call(ctx)
    window_ends = local_time(request.end_withdraw_window_timestamp)
    print(
        f"requested: {units_to_str(request.shares, decimals)} shares, window ends"
        f" {window_ends}"
    )
    return 0


def release_time(
    request: WithdrawRequestInfo,
    *,
    now: int,
    last_release: int,
    shares_to_release: int,
    idle_usdc: int,
    payout_usdc: int,
    drop_released: bool = False,
) -> int:
    """The timestamp to release `request` at: `now - 1`, the latest
    `releaseFunds` takes, since it must be in the past.

    `ConfigError` where the release would revert or achieve nothing: no
    request; under `REDEEM_MARGIN_S` of its window left; the request not
    older than that timestamp (a request is redeemable only if made before
    it); a later release already made; another request's shares released,
    unless `drop_released`; idle USDC short of the payout.
    The idle check holds only now: nothing reserves the USDC, and the bot
    may deploy it before the redeem, which therefore follows at once."""
    if request.shares == 0:
        raise ConfigError("no withdrawal request to release; run request-withdraw")
    left = request.end_withdraw_window_timestamp - now
    if left < 0:
        raise ConfigError(
            f"the request's window ended {format_age(-left)} ago; request again"
        )
    if left < REDEEM_MARGIN_S:
        raise ConfigError(
            f"the request's window ends in {format_age(left)}, too soon to redeem"
            f" after the release; request again"
        )
    release_at = now - 1
    requested_at = request_time(request)
    # A window longer than the window end puts it before 0, which the
    # contract takes as "never requested".
    if requested_at < 0:
        raise ConfigError(
            "the request predates a change of the withdraw window; request again"
        )
    if release_at <= requested_at:
        raise ConfigError(
            "the request is under 2 s old (it must predate now - 1); release"
            " a block or two later"
        )
    if release_at < last_release:
        raise ConfigError(
            f"the last release is at {last_release}, after {release_at}; wait"
        )
    if not drop_released and releases_other_shares(
        request, shares_to_release=shares_to_release, last_release=last_release
    ):
        raise ConfigError(
            f"{shares_to_release} share units are released for another request,"
            f" which releasing this one would drop (or pass --drop-released, if"
            f" that request was abandoned)"
        )
    refuse_unless_idle_pays(idle_usdc, payout_usdc)
    return release_at


def refuse_if_request_changed(prompted_shares: int, shares: int) -> None:
    """`release` and `redeem` read the request again after their prompt."""
    if shares != prompted_shares:
        raise ConfigError("the request changed while the prompt waited; run again")


def request_time(request: WithdrawRequestInfo) -> int:
    """When `request` was made, as the contract derives it: the window's end
    minus the window as it is now (the request stores only the end)."""
    return request.end_withdraw_window_timestamp - request.withdraw_window_in_seconds


def releases_other_shares(
    request: WithdrawRequestInfo, *, shares_to_release: int, last_release: int
) -> bool:
    """Whether released shares are someone else's, which `releaseFunds` would
    replace. They are this request's own earlier release only if they match
    it and that release came after it; another request of the same size
    released before can't be told apart."""
    own_release = (
        shares_to_release == request.shares and request_time(request) < last_release
    )
    return shares_to_release != 0 and not own_release


def refuse_unless_idle_pays(idle_usdc: int, payout_usdc: int) -> None:
    """Without instant-withdrawal fuses, a redeem short of idle USDC reverts
    in the transfer."""
    if idle_usdc < payout_usdc:
        raise ConfigError(
            f"the vault holds {usdc_str(idle_usdc)} USDC idle, less than the"
            f" {usdc_str(payout_usdc)} USDC the request pays"
        )


def cmd_release(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Release the signer's own request for redemption, as ALPHA.
    `releaseFunds` sets the released shares rather than adding to them, so it
    refuses while another request's shares are released, unless
    `--drop-released` (for a release whose redeem never came). Checked before
    the prompt and again after it, with the timestamp taken then."""
    signer = _signer(ctx)
    stack = withdraw_stack(ctx, args, env)
    if stack is None:
        return 1
    vault, manager = stack
    withdrawals = VaultWithdrawReads(ctx, vault, manager)
    usdc = ERC20(hyperevm.USDC)

    def read_releasable() -> tuple[WithdrawRequestInfo, int, int, int]:
        """The signer's request, what it pays now, the timestamp to release it
        at and the released shares it would drop, read afresh; `ConfigError`
        from `release_time`."""
        request = withdrawals.request(signer)
        payout = withdrawals.assets_of(request.shares)
        last_release = manager.get_last_release_funds_timestamp().call(ctx)
        shares_to_release = withdrawals.shares_to_release()
        release_at = release_time(
            request,
            now=latest_block_timestamp(ctx),
            last_release=last_release,
            shares_to_release=shares_to_release,
            idle_usdc=usdc.balance_of(args.vault).call(ctx),
            payout_usdc=payout,
            drop_released=args.drop_released,
        )
        dropped = releases_other_shares(
            request, shares_to_release=shares_to_release, last_release=last_release
        )
        return request, payout, release_at, shares_to_release if dropped else 0

    prompted, payout, _, dropped = read_releasable()
    decimals = vault.decimals().call(ctx)
    shares = units_to_str(prompted.shares, decimals)
    drops = (
        f"; drops {units_to_str(dropped, decimals)} shares released for another request"
        if dropped
        else ""
    )
    if not confirm(
        f"Release {shares} shares of {signer} (worth {usdc_str(payout)} USDC now)"
        f" for redemption from {args.vault}{drops}."
    ):
        return 1
    # Again, as `redeem` does: the prompt waits as long as the operator does.
    request, _, release_at, now_dropped = read_releasable()
    refuse_if_request_changed(prompted.shares, request.shares)
    if now_dropped != dropped:
        raise ConfigError(
            "the released shares it would drop changed while the prompt waited;"
            " run again"
        )
    manager.release_funds(Timestamp(release_at), request.shares).send(ctx)
    released = manager.get_shares_to_release().call(ctx)
    print(f"released: {units_to_str(released, decimals)} shares")
    return 0


def refuse_unless_redeemable(
    withdrawal: WithdrawalStatus, *, held_shares: int, idle_usdc: int
) -> None:
    """`ConfigError` unless the request is redeemable (`can_redeem`), the
    signer still holds its shares (a request does not lock them), and the
    vault's idle USDC pays it (`refuse_unless_idle_pays`)."""
    if not withdrawal.has_request:
        raise ConfigError("no withdrawal request to redeem; run request-withdraw")
    if not withdrawal.can_redeem:
        raise ConfigError(
            "the request is not redeemable: run release (or its window has ended)"
        )
    if held_shares < withdrawal.request_shares:
        raise ConfigError(
            f"the signer holds {held_shares} share units, fewer than the"
            f" {withdrawal.request_shares} requested; request again"
        )
    refuse_unless_idle_pays(idle_usdc, withdrawal.payout_usdc())


def cmd_redeem(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Redeem the signer's whole released request, to the signer.

    Paid after the capital-flow pre-hook's refresh, so the request is quoted,
    and checked against idle USDC, at `read_fresh_quote`'s price; read and
    checked again after the prompt."""
    signer = _signer(ctx)
    stack = withdraw_stack(ctx, args, env)
    if stack is None:
        return 1
    vault, manager = stack
    withdrawals = VaultWithdrawReads(ctx, vault, manager)
    usdc = ERC20(hyperevm.USDC)

    def read_redeemable() -> WithdrawalStatus:
        """The signer's request, read afresh; `ConfigError` unless it can be
        redeemed now."""
        withdrawal = read_withdrawal(withdrawals, signer)
        refuse_unless_redeemable(
            withdrawal,
            held_shares=vault.balance_of(signer).call(ctx),
            idle_usdc=usdc.balance_of(args.vault).call(ctx),
        )
        return withdrawal

    prompted = read_redeemable()
    shares = units_to_str(prompted.request_shares, vault.decimals().call(ctx))
    if not confirm_with_price_age(
        ctx,
        args.price_manager,
        f"Redeem {shares} shares of {signer} from {args.vault} for"
        f" {usdc_str(prompted.payout_usdc())} USDC at the share price after the"
        f" refresh, fees not counted, which only lower it",
    ):
        return 1
    # Again: the window, the released shares and idle USDC (a tick may spend
    # it) can all change while the prompt waits.
    withdrawal = read_redeemable()
    refuse_if_request_changed(prompted.request_shares, withdrawal.request_shares)
    refuse_if_quote_moved(
        "payout",
        prompted.payout_usdc(),
        withdrawal.payout_usdc(),
        lambda units: f"{usdc_str(units)} USDC",
    )
    usdc_ante = usdc.balance_of(signer).call(ctx)
    vault.redeem_from_request(Shares(withdrawal.request_shares), signer, signer).send(
        ctx
    )
    received = usdc.balance_of(signer).call(ctx) - usdc_ante
    print(f"received: {usdc_str(received)} USDC")
    return 0


def cmd_big_blocks_off(
    args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]
):
    """Clear the signer's big-block flag. Only once any big-block transaction
    from the key has landed: cleared under one in flight, it is stranded."""
    signer = _signer(ctx)
    set_big_blocks(_exchange(env), False, lambda: big_blocks_flag(ctx, signer))
    print(f"big blocks off for {signer}")
    return 0


class TotalsReads(Protocol):
    """What `status` reads of the vault's own accounting, without sending.
    Declared here so tests use a plain fake; `VaultTotalsReads` is the real
    one. Amounts in the vault's asset units, the supply in share units."""

    def total_assets(self) -> int: ...

    def total_supply(self) -> int: ...

    def share_decimals(self) -> int: ...

    def share_price(self, share_decimals: int) -> int:
        """One whole share's value at the cached `totalAssets`
        (`convertToAssets`); a deposit or an exit is priced after a refresh
        (`read_fresh_quote`)."""
        ...

    def spot_market_assets(self) -> int:
        """The spot market's balance as the vault last cached it."""
        ...


class VaultTotalsReads:
    """The real `TotalsReads`, over the SDK's `PlasmaVault`, at `ctx`'s
    default block."""

    def __init__(self, ctx: Web3Context, vault: PlasmaVault):
        self._ctx = ctx
        self._vault = vault

    def total_assets(self) -> int:
        return self._vault.total_assets().call(self._ctx)

    def total_supply(self) -> int:
        return self._vault.total_supply().call(self._ctx)

    def share_decimals(self) -> int:
        return self._vault.decimals().call(self._ctx)

    def share_price(self, share_decimals: int) -> int:
        # Rounds down: at most one unit below `totalAssets / totalSupply`.
        whole_share = Shares(10**share_decimals)
        return self._vault.convert_to_assets(whole_share).call(self._ctx)

    def spot_market_assets(self) -> int:
        return self._vault.total_assets_in_market(ERC20_MARKET).call(self._ctx)


@dataclass(frozen=True)
class VaultTotals:
    """The vault's accounting as the vault holds it: market balances as last
    cached, not valued now. Amounts in USDC units, the supply in share units."""

    total_assets: int
    total_supply: int
    share_decimals: int
    share_price: int
    spot_market: int


class WithdrawReads(Protocol):
    """What `status`, `release` and `redeem` read of the WithdrawManager, and
    the vault's quote for a payout, without sending; like `TotalsReads`, with
    `VaultWithdrawReads` the real one. Only per-account reads, never event
    replay: the signer's own request is all they need. The quote is pinned to
    a block of its own, not to the request's."""

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo: ...

    def shares_to_release(self) -> int: ...

    def assets_of(self, shares: int) -> int:
        """What redeeming `shares` pays now, fees not counted
        (`FreshQuote.assets_of`)."""
        ...


class VaultWithdrawReads:
    """The real `WithdrawReads`, over the SDK's `WithdrawManager` and the
    vault it serves."""

    def __init__(self, ctx: Web3Context, vault: PlasmaVault, manager: WithdrawManager):
        self._ctx = ctx
        self._vault = vault
        self._manager = manager

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo:
        return self._manager.request_info(account).call(self._ctx)

    def shares_to_release(self) -> int:
        return self._manager.get_shares_to_release().call(self._ctx)

    def assets_of(self, shares: int) -> int:
        return read_fresh_quote(VaultQuoteReads(self._ctx, self._vault)).assets_of(
            shares
        )


# What the capital-flow pre-hook refreshes before a deposit or an exit is
# priced: market 55 and, through the dependency graph, its dependencies.
REFRESHED_MARKETS = (HYPERCORE_MARKET, *HYPERCORE_DEPENDENCIES)


class QuoteReads(TotalsReads, Protocol):
    """What `read_fresh_quote` reads, without sending: `TotalsReads` and the
    refreshed markets' inputs; `VaultQuoteReads` is the real one."""

    def asset_decimals(self) -> int: ...

    def asset_price(self) -> Price:
        """The vault's asset in USD, from the vault's own price manager."""
        ...

    def cached_market_assets(self, market: MarketId) -> int: ...

    def dependencies(self, market: MarketId) -> list[MarketId]:
        """`market`'s dependency balance graph: the markets its refresh
        refreshes too."""
        ...

    def is_balance_fuse(self, market: MarketId, fuse: FuseAddress) -> bool: ...

    def balance_fuse_usd_wad(self, fuse: FuseAddress) -> int:
        """`fuse`'s `balanceOf()` in the vault's context: its market's value
        now, in USD with 18 decimals."""
        ...


class VaultQuoteReads(VaultTotalsReads):
    """The real `QuoteReads`, every read at the latest block when built: a
    tick refreshing a market between unpinned reads would count its change
    twice, or not at all."""

    def __init__(self, ctx: Web3Context, vault: PlasmaVault):
        super().__init__(ctx.at_block(latest_block_number(ctx)), vault)

    def asset_decimals(self) -> int:
        return ERC20(self._asset()).decimals().call(self._ctx)

    def asset_price(self) -> Price:
        manager = self._vault.get_price_oracle_middleware_address().call(self._ctx)
        return (
            PriceOracleMiddlewareManager(manager)
            .get_asset_price(self._asset())
            .call(self._ctx)
        )

    def cached_market_assets(self, market: MarketId) -> int:
        return self._vault.total_assets_in_market(market).call(self._ctx)

    def dependencies(self, market: MarketId) -> list[MarketId]:
        return self._vault.get_dependency_balance_graph(market).call(self._ctx)

    def is_balance_fuse(self, market: MarketId, fuse: FuseAddress) -> bool:
        return self._vault.is_balance_fuse_supported(market, fuse).call(self._ctx)

    def balance_fuse_usd_wad(self, fuse: FuseAddress) -> int:
        # The SDK decodes it as `Amount`, but it is the fuse's USD value.
        return self._vault.balance_fuse_value(fuse).call(self._ctx)

    def _asset(self) -> ChecksumAddress:
        return self._vault.underlying_asset_address().call(self._ctx)


@dataclass(frozen=True)
class FreshQuote:
    """The vault's accounting as a deposit or an exit prices it: after the
    capital-flow pre-hook's refresh. Converts as the vault's ERC4626 does,
    rounding down. Fees not counted: the performance fee the refresh takes
    on a gain it finds, if one is set, lowers what an exit pays."""

    total_assets: int
    total_supply: int
    # share decimals minus asset decimals: the vault's `_decimalsOffset()`,
    # which no getter exposes
    decimals_offset: int

    def assets_of(self, shares: int) -> int:
        if self.total_supply == 0:
            return shares // 10**self.decimals_offset
        return (
            shares
            * (self.total_assets + 1)
            // (self.total_supply + 10**self.decimals_offset)
        )

    def shares_of(self, assets: int) -> int:
        if self.total_supply == 0:
            return assets * 10**self.decimals_offset
        return (
            assets
            * (self.total_supply + 10**self.decimals_offset)
            // (self.total_assets + 1)
        )


def read_fresh_quote(reads: QuoteReads) -> FreshQuote:
    """`totalAssets` with each of `REFRESHED_MARKETS` revalued: its cached
    balance swapped for what its balance fuse reads now, as the refresh would
    store it.

    `ConfigError` where the quote would not be the vault's: a dependency
    graph whose reach from market 55 is not `REFRESHED_MARKETS`, a market
    whose balance fuse is not the one in `BALANCE_FUSES`, a zero asset price
    (the refresh reverts on it), and a total at or below zero while shares
    exist."""
    reach = dependency_reach(reads, HYPERCORE_MARKET)
    if reach != set(REFRESHED_MARKETS):
        raise ConfigError(
            f"market {HYPERCORE_MARKET}'s refresh reaches markets"
            f" {sorted(reach)}, not {sorted(REFRESHED_MARKETS)}"
        )
    price = reads.asset_price()
    if price.amount == 0:
        raise ConfigError("the vault's price manager prices its asset at 0")
    asset_decimals = reads.asset_decimals()
    total = reads.total_assets()
    for market in REFRESHED_MARKETS:
        fuse = BALANCE_FUSES[market]
        if not reads.is_balance_fuse(market, fuse):
            raise ConfigError(
                f"market {market}'s balance fuse is not {fuse}, the one the"
                f" quote values it by"
            )
        total += market_assets(reads.balance_fuse_usd_wad(fuse), price, asset_decimals)
        total -= reads.cached_market_assets(market)
    supply = reads.total_supply()
    if total <= 0 and supply > 0:
        raise ConfigError(
            f"the refreshed total assets come to {total} units for {supply} share units"
        )
    return FreshQuote(
        total_assets=total,
        total_supply=supply,
        decimals_offset=reads.share_decimals() - asset_decimals,
    )


def dependency_reach(reads: QuoteReads, market: MarketId) -> set[MarketId]:
    """`market` and every market its dependency graph reaches, as the
    vault's refresh follows it: transitively."""
    reach = {market}
    pending = [market]
    while pending:
        for dependency in reads.dependencies(pending.pop()):
            if dependency not in reach:
                reach.add(dependency)
                pending.append(dependency)
    return reach


def market_assets(usd_wad: int, price: Price, asset_decimals: int) -> int:
    """A market's USD value in the vault's asset units, as
    `updateMarketsBalances` stores it: both divisions round down."""
    asset_wad = usd_wad * 10**price.decimals // price.amount
    return asset_wad // 10 ** (WAD_DECIMALS - asset_decimals)


def withdraw_manager(ctx: Web3Context, vault: PlasmaVault) -> WithdrawManager | None:
    """`vault`'s WithdrawManager, `None` if it has none. The SDK reads it from
    the vault's storage, so it is the one the vault itself calls."""
    address = vault.read_withdraw_manager_address(ctx)
    return None if address is None else WithdrawManager(address)


def withdraw_reads(ctx: Web3Context, vault: PlasmaVault) -> WithdrawReads | None:
    """`None` if the vault has no WithdrawManager: a state to show, not an
    error."""
    manager = withdraw_manager(ctx, vault)
    return None if manager is None else VaultWithdrawReads(ctx, vault, manager)


@dataclass(frozen=True)
class WithdrawalStatus:
    """The depositor's withdrawal request, and the shares released for
    redemption. Shares in share units, assets in USDC units."""

    # 0 if there is no request; a redeem decreases it by the shares redeemed
    request_shares: int
    # what redeeming the request pays now, fees not counted (`FreshQuote`);
    # `None` when the quote is refused, `quote_refused` saying why
    request_usdc: int | None
    # block timestamp, seconds
    window_ends_at: int
    # released, within its window, and covered by `shares_to_release`
    can_redeem: bool
    shares_to_release: int
    quote_refused: str | None = None

    @property
    def has_request(self) -> bool:
        return self.request_shares != 0

    def payout_usdc(self) -> int:
        """`request_usdc`; `ConfigError` with the reason if it was refused."""
        if self.request_usdc is None:
            raise ConfigError(f"the payout cannot be quoted: {self.quote_refused}")
        return self.request_usdc


@dataclass(frozen=True)
class Status:
    """Both legs as the tick reads them, plus what the tick derives from that,
    and the depositor's withdrawal.

    Every value, the short's included, is taken at the vault's feed price
    `usdc_per_ubtc`: that is the price the tick measures the delta at, and the
    point is to show the numbers the bot sees."""

    # the vault's last Core action; the tick stops while it is pending
    pending: CorePendingState
    idle_usdc: Amount
    held_ubtc: Amount
    usdc_per_ubtc: Fraction
    short_btc: Decimal
    margin_usd: Decimal
    core_usdc: CoreSpotUsdc
    # the hedge's funding payments on its coin, in time order
    funding: tuple[FundingEntry, ...]
    totals: VaultTotals
    # `None` if the vault has no WithdrawManager
    withdrawal: WithdrawalStatus | None
    usdc_decimals: int
    ubtc_decimals: int

    @property
    def held_btc(self) -> Fraction:
        return Fraction(int(self.held_ubtc), 10**self.ubtc_decimals)

    def usdc_to_usd(self, usdc_units: int) -> Fraction:
        return Fraction(usdc_units, 10**self.usdc_decimals)

    @property
    def spot_usd(self) -> Fraction:
        return self.held_btc * self.usdc_per_ubtc

    @property
    def short_usd(self) -> Fraction:
        return Fraction(self.short_btc) * self.usdc_per_ubtc

    @property
    def spot_ahead_usd(self) -> Fraction:
        """Signed as in `AlphaBot.tick`: positive is net long."""
        return (self.held_btc - Fraction(self.short_btc)) * self.usdc_per_ubtc

    @property
    def cache_drift_usd(self) -> Fraction:
        """The spot market's cached balance minus the spot leg's value now:
        positive when `totalAssets` overstates it."""
        return cache_drift_usd(
            self.totals.spot_market,
            self.held_ubtc,
            self.usdc_per_ubtc,
            usdc_decimals=self.usdc_decimals,
            ubtc_decimals=self.ubtc_decimals,
        )

    @property
    def targets(self) -> CapitalTargets:
        """As `AlphaBot.tick` step 5 computes them from the same reads."""
        return capital_targets(
            self.idle_usdc,
            self.held_ubtc,
            self.usdc_per_ubtc,
            core_free_usd=self.core_usdc.free,
            margin_usd=self.margin_usd,
            margin_leverage=MARGIN_LEVERAGE,
            usdc_decimals=self.usdc_decimals,
            ubtc_decimals=self.ubtc_decimals,
        )


def read_status(
    spot: SpotLegProtocol,
    perp: PerpLeg,
    core: CoreAccountProtocol,
    usdc_decimals: int,
    ubtc_decimals: int,
    since_ms: int,
    totals: TotalsReads,
    withdrawal: WithdrawReads | None,
    depositor: ChecksumAddress,
) -> Status:
    """The reads of `AlphaBot.tick`'s steps 1-4, in its order, then the
    vault's totals, the funding paid to the hedge from `since_ms` on, then
    `depositor`'s withdrawal unless `withdrawal` is `None`; nothing is sent.

    The tick stops at a pending Core action (step 1) and refuses an unfunded
    Core account (step 2); this shows both. While the vault's first transfer
    to Core is pending, both hold at once.

    The reads are not pinned to one block: a tick trading between the spot
    leg's reads and the totals shows part of its trade as cache drift."""
    pending = core.pending_state()
    margin_usd = perp.account_value()
    core_usdc = core.core_usdc()
    # An isolated short is shown, not refused: nothing here trades on it.
    short_btc = perp.read_short_btc(cross_required=False)
    idle_usdc = spot.read_idle_usdc()
    held_ubtc = spot.read_position_ubtc()
    usdc_per_ubtc = spot.usdc_per_ubtc()
    vault_totals = read_totals(totals)
    funding = tuple(perp.funding_received(since_ms))
    withdrawal_status = (
        None if withdrawal is None else read_withdrawal(withdrawal, depositor)
    )
    return Status(
        pending=pending,
        idle_usdc=idle_usdc,
        held_ubtc=held_ubtc,
        usdc_per_ubtc=usdc_per_ubtc,
        short_btc=short_btc,
        margin_usd=margin_usd,
        core_usdc=core_usdc,
        funding=funding,
        totals=vault_totals,
        withdrawal=withdrawal_status,
        usdc_decimals=usdc_decimals,
        ubtc_decimals=ubtc_decimals,
    )


def read_totals(totals: TotalsReads) -> VaultTotals:
    share_decimals = totals.share_decimals()
    return VaultTotals(
        total_assets=totals.total_assets(),
        total_supply=totals.total_supply(),
        share_decimals=share_decimals,
        share_price=totals.share_price(share_decimals),
        spot_market=totals.spot_market_assets(),
    )


def cache_drift_usd(
    spot_market: int,
    held_ubtc: int,
    usdc_per_ubtc: Fraction,
    *,
    usdc_decimals: int,
    ubtc_decimals: int,
) -> Fraction:
    """The spot market's cached balance (USDC units) minus the spot leg's
    value now: positive when `totalAssets` overstates it."""
    held_btc = Fraction(held_ubtc, 10**ubtc_decimals)
    return Fraction(spot_market, 10**usdc_decimals) - held_btc * usdc_per_ubtc


def read_withdrawal(
    withdrawal: WithdrawReads, depositor: ChecksumAddress
) -> WithdrawalStatus:
    """`canWithdraw` checks the request's window and release time only; a
    redeem also takes its shares off `sharesToRelease` and reverts when that
    is short, so both must hold for the request to be redeemable. A redeemed
    request keeps its window with 0 shares: nothing to redeem.

    A refused quote (`read_fresh_quote`) is recorded, not raised: what reads
    the request without paying it (`status`, `request-withdraw`) goes on,
    and `redeem` refuses through `WithdrawalStatus.payout_usdc`."""
    request = withdrawal.request(depositor)
    shares_to_release = withdrawal.shares_to_release()
    request_usdc: int | None = 0
    quote_refused = None
    if request.shares:
        try:
            request_usdc = withdrawal.assets_of(request.shares)
        except ConfigError as exc:
            request_usdc, quote_refused = None, str(exc)
    return WithdrawalStatus(
        request_shares=request.shares,
        request_usdc=request_usdc,
        quote_refused=quote_refused,
        window_ends_at=request.end_withdraw_window_timestamp,
        can_redeem=(
            request.shares > 0
            and request.can_withdraw
            and shares_to_release >= request.shares
        ),
        shares_to_release=shares_to_release,
    )


def format_usd(value: Fraction | Decimal, places: int = 2) -> str:
    """Rounded as `usd_to_str` rounds the JSON, so the two never differ by a
    cent; a negative value as `-$1.00`, signed by the exact value as the
    JSON is."""
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(Fraction(value)):,.{places}f}"


def format_signed_usd(value: Fraction | Decimal, places: int = 2) -> str:
    """`+$0.53`, `-$0.53`; signed by the exact value, so a drift below a cent
    still shows its direction (`-$0.00`), and only 0 is unsigned."""
    sign = "+" if value > 0 else "-" if value < 0 else ""
    return f"{sign}{format_usd(abs(value), places)}"


# The column `format_status`'s values start at.
LABEL_WIDTH = 17


def format_status(status: Status) -> str:
    """For a person: one `name: value` line per field, in sections. A field
    with nothing to show reads `none`, so the layout stays the same; a vault
    without a WithdrawManager is the one line `not configured`."""
    return "\n\n".join(
        [
            format_vault(status),
            format_spot(status),
            format_hedge(status),
            format_withdrawal(status),
        ]
    )


def format_section(title: str, lines: Sequence[str]) -> str:
    return "\n".join([title, *(f"  {line}" for line in lines)])


def format_field(label: str, value: str | None) -> str:
    """`None` reads `none`; a label too long for the column still gets a space."""
    return f"{label + ':':<{LABEL_WIDTH - 1}} {'none' if value is None else value}"


def format_vault(status: Status) -> str:
    totals = status.totals
    supply = Decimal(totals.total_supply).scaleb(-totals.share_decimals)
    return format_section(
        "vault",
        [
            format_field("total assets", format_total_assets(status)),
            format_field("cache drift", format_signed_usd(status.cache_drift_usd)),
            format_field("supply", f"{supply:,.4f} shares"),
            format_field(
                "share price",
                share_price_str(totals.share_price, status.usdc_decimals),
            ),
            format_field("core action", format_pending(status.pending)),
        ],
    )


def format_pending(pending: CorePendingState) -> str | None:
    """The pending action, its times in local time to the second (a pending
    window is seconds to minutes long); `None` when nothing is pending."""
    if not pending.is_action_pending:
        return None
    head = f"{action_class_name(pending)} #{pending.action_nonce} pending"
    if pending.pending_until is not None:
        head += f" until {local_time(pending.pending_until, with_seconds=True)}"
    terms = [head]
    if pending.timeout_at is not None:
        terms.append(f"timeout {local_time(pending.timeout_at, with_seconds=True)}")
    terms.append(f"L1 block {pending.current_l1_block}")
    return ", ".join(terms)


def local_time(seconds: int, *, with_seconds: bool = False) -> str:
    """Epoch `seconds` in local time, for a person; to the minute unless
    `with_seconds`."""
    fmt = "%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M"
    return datetime.fromtimestamp(seconds).strftime(fmt)


def format_total_assets(status: Status) -> str:
    """`totalAssets` as the vault sums it: idle USDC plus the markets' cached
    balances -- the spot leg. `totalAssets` is gross of the accrued management
    fee, so the parts sum to it exactly; any remainder (a market read
    mid-trade, a market not listed here) shows as `other`, signed even below a
    cent. Each part is rounded on its own, so the parts can miss the total by
    a cent."""
    totals = status.totals
    parts = [("idle", int(status.idle_usdc)), ("spot", totals.spot_market)]
    other = status.usdc_to_usd(totals.total_assets - sum(units for _, units in parts))
    terms = [f"{name} {format_usd(status.usdc_to_usd(units))}" for name, units in parts]
    if other:
        terms.append(f"other {format_signed_usd(other)}")
    return f"{format_usd(status.usdc_to_usd(totals.total_assets))} ({', '.join(terms)})"


def format_spot(status: Status) -> str:
    held = units_to_str(int(status.held_ubtc), status.ubtc_decimals)
    target = units_to_str(int(status.targets.spot_target_ubtc), status.ubtc_decimals)
    return format_section(
        "spot",
        [
            format_field("held", f"{held} UBTC ({format_usd(status.spot_usd)})"),
            format_field("target", f"{target} UBTC"),
            format_field("BTC", format_usd(status.usdc_per_ubtc)),
        ],
    )


def format_hedge(status: Status) -> str:
    short = f"{format_btc(status.short_btc)} BTC ({format_usd(status.short_usd)})"
    targets = status.targets
    return format_section(
        "hedge",
        [
            format_field("short", short),
            format_field("delta", format_delta(status.spot_ahead_usd)),
            format_field("margin", format_usd(status.margin_usd)),
            format_field("margin target", format_usd(targets.margin_target_usd)),
            format_field("core spot", format_usd(status.core_usdc.total)),
            format_field("core spot free", format_usd(status.core_usdc.free)),
            format_field("deployable", format_usd(targets.deployable_usd)),
            format_field("funding", format_funding(status.funding)),
        ],
    )


def format_delta(spot_ahead_usd: Fraction) -> str:
    """The size, and which leg is ahead; no direction when flat."""
    text = format_usd(abs(spot_ahead_usd))
    if spot_ahead_usd > 0:
        return f"{text} spot ahead"
    if spot_ahead_usd < 0:
        return f"{text} hedge ahead"
    return text


def format_funding(funding: Sequence[FundingEntry]) -> str | None:
    """The signed total, and since when, in local time; `None` if nothing was
    paid.

    Four decimals rather than `format_usd`'s two: an hourly payment on a small
    hedge is a fraction of a cent, and `$0.00` would hide that it arrives."""
    if not funding:
        return None
    total = sum((entry.usdc for entry in funding), Decimal(0))
    count = f"{len(funding)} payment{'' if len(funding) == 1 else 's'}"
    first = local_time(min(e.time_ms for e in funding) // 1000)
    return f"{format_signed_usd(total, places=4)}, {count} since {first}"


def format_withdrawal(status: Status) -> str:
    """The depositor's request, and the shares released for redemption, which
    a release sets for all requests at once."""
    withdrawal = status.withdrawal
    if withdrawal is None:
        return format_section("withdrawal", ["not configured"])
    decimals = status.totals.share_decimals
    requested = window_ends = redeemable = None
    if withdrawal.has_request:
        usd = (
            f"quote refused: {withdrawal.quote_refused}"
            if withdrawal.request_usdc is None
            else format_usd(status.usdc_to_usd(withdrawal.request_usdc))
        )
        requested = (
            f"{units_to_str(withdrawal.request_shares, decimals)} shares ({usd})"
        )
        window_ends = local_time(withdrawal.window_ends_at)
        redeemable = "yes" if withdrawal.can_redeem else "no"
    released = units_to_str(withdrawal.shares_to_release, decimals)
    return format_section(
        "withdrawal",
        [
            format_field("requested", requested),
            format_field("window ends", window_ends),
            format_field("redeemable", redeemable),
            format_field("released", f"{released} shares"),
        ],
    )


def cmd_status(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Print both legs of the vault the bot trades, from the bot's own config,
    the vault's pending Core action, and the signer's withdrawal if the vault
    has a WithdrawManager: the signer is the depositor.

    Read-only, so it is safe to run beside a live bot. Core is read through
    the precompiles of the node `vault_admin.main` has checked is mainnet.

    Text with one field per line, or one JSON object (`status_fields`), by
    `json_output`."""
    config = load_config(env)
    vault = PlasmaVault(config.plasma_vault)
    # One venue for the hedge and the pending state, as `AlphaBot.from_config`.
    venue = core_venue_from_config(ctx, config)
    status = read_status(
        spot_leg_from_config(ctx, config),
        PerpLeg(venue, config.perp),
        venue,
        usdc_decimals=config.spot.usdc_decimals,
        ubtc_decimals=config.spot.ubtc_decimals,
        since_ms=args.since,
        totals=VaultTotalsReads(ctx, vault),
        withdrawal=withdraw_reads(ctx, vault),
        depositor=_signer(ctx),
    )
    warning = unfunded_warning(status)
    if warning is not None:
        _warn(warning)
    as_json = json_output(args.json)
    print(json.dumps(status_fields(status)) if as_json else format_status(status))
    return 0


def unfunded_warning(status: Status) -> str | None:
    """A warning for an unfunded Core account, which the tick refuses: never
    funded, or the configured vault is not the one holding the margin. None
    while a Core action is pending: it may be the transfer that funds it."""
    if is_funded(status.margin_usd) or status.pending.is_action_pending:
        return None
    return (
        "the vault's Core account has no funded margin and no Core action is"
        " pending: the alpha bot refuses to trade until it is funded; it was"
        " never funded, or PLASMA_VAULT_ADDRESS names another vault"
    )


def _read_stack(ctx: Web3Context, args: argparse.Namespace) -> VaultStack:
    """The stack named by `--vault` and `--price-manager`; `ConfigError` if
    the vault address does not answer as a PlasmaVault."""
    try:
        return VaultStack.read(ctx, args.vault, args.price_manager)
    except Exception as exc:
        raise ConfigError(
            f"{args.vault} does not read as a PlasmaVault: "
            f"{type(exc).__name__}: {scrub_urls(str(exc))}"
        ) from exc


def _warn(message: str) -> None:
    print(f"WARNING: {message}", file=sys.stderr)


def _signer(ctx: Web3Context) -> ChecksumAddress:
    """The signer's address; `ConfigError` if there is no key."""
    if ctx.signer is None:
        raise ConfigError("PRIVATE_KEY is not set")
    return ctx.signer


def _exchange(env: Mapping[str, str]) -> Exchange:
    """A mainnet Core client signing with the EVM key itself, not an agent."""
    return Exchange(
        Account.from_key(read_secret("PRIVATE_KEY", env)),
        MAINNET_API_URL,
        timeout=hl_info.HTTP_TIMEOUT_S,
    )


def format_age(seconds: int) -> str:
    """`45s`, `12m`, `1h05m`. Negative counts as 0: behind a load balancer, the
    node answering for the latest block may lag another one."""
    seconds = max(seconds, 0)
    if seconds < 60:
        return f"{seconds}s"
    hours, minutes = divmod(seconds // 60, 60)
    return f"{hours}h{minutes:02d}m" if hours else f"{minutes}m"


def usdc_str(units: int) -> str:
    """Full precision, no symbol: for amounts a message must not round."""
    return units_to_str(units, hyperevm.USDC_DECIMALS)


def latest_block_timestamp(ctx: Web3Context) -> int:
    return _latest_block_field(ctx, "timestamp")


def latest_block_number(ctx: Web3Context) -> int:
    return _latest_block_field(ctx, "number")


def _latest_block_field(ctx: Web3Context, field: Literal["number", "timestamp"]) -> int:
    """`ValueError` if the node leaves `field` out."""
    value = ctx.get_block("latest").get(field)
    if value is None:
        raise ValueError(f"the latest block came without a {field}")
    return value


def status_fields(status: Status) -> dict[str, object]:
    """`status` as one flat JSON object, under the tick log's field names where
    the tick has the value. Every key is always there: null when there is
    nothing to report, and a sum of no funding payments is `"0"`."""
    funding, totals = status.funding, status.totals
    withdrawal = status.withdrawal
    requested = (
        withdrawal if withdrawal is not None and withdrawal.has_request else None
    )
    is_pending = status.pending.is_action_pending
    return {
        "core_action_pending": is_pending,
        # A settled action's fields are null: they describe no live wait.
        **{
            key: value if is_pending else None
            for key, value in pending_fields(status.pending).items()
        },
        "idle_usdc": units_to_str(int(status.idle_usdc), status.usdc_decimals),
        "total_assets_usdc": units_to_str(totals.total_assets, status.usdc_decimals),
        "spot_market_usdc": units_to_str(totals.spot_market, status.usdc_decimals),
        # Positive is `totalAssets` overstating the spot leg.
        "cache_drift_usd": usd_to_str(status.cache_drift_usd),
        "total_supply_shares": units_to_str(totals.total_supply, totals.share_decimals),
        "share_price_usdc": units_to_str(totals.share_price, status.usdc_decimals),
        "spot_ubtc": units_to_str(int(status.held_ubtc), status.ubtc_decimals),
        "spot_usd": usd_to_str(status.spot_usd),
        "perp_short_btc": format_btc(status.short_btc),
        "perp_short_usd": usd_to_str(status.short_usd),
        # Positive is spot ahead (net long), negative hedge ahead.
        "spot_ahead_usd": usd_to_str(status.spot_ahead_usd),
        "spot_target_ubtc": units_to_str(
            int(status.targets.spot_target_ubtc), status.ubtc_decimals
        ),
        "margin_usd": usd_to_str(status.margin_usd),
        **core_usdc_fields(status.core_usdc),
        **target_fields(status.targets),
        "btc_usd": usd_to_str(status.usdc_per_ubtc),
        # Exact: an hourly payment on a small hedge is a fraction of a cent.
        "funding_usdc": decimal_to_str(sum((e.usdc for e in funding), Decimal(0))),
        "funding_payments": len(funding),
        "funding_since": (
            utc_time(min(e.time_ms for e in funding) // 1000) if funding else None
        ),
        "withdraw_manager_configured": withdrawal is not None,
        "withdraw_request_shares": (
            None
            if requested is None
            else units_to_str(requested.request_shares, totals.share_decimals)
        ),
        "withdraw_request_usdc": (
            None
            if requested is None or requested.request_usdc is None
            else units_to_str(requested.request_usdc, status.usdc_decimals)
        ),
        # Why `withdraw_request_usdc` is null for a request.
        "withdraw_quote_refused": None
        if requested is None
        else requested.quote_refused,
        "withdraw_window_ends_at": (
            None if requested is None else utc_time(requested.window_ends_at)
        ),
        "withdraw_can_redeem": None if requested is None else requested.can_redeem,
        "withdraw_shares_to_release": (
            None
            if withdrawal is None
            else units_to_str(withdrawal.shares_to_release, totals.share_decimals)
        ),
    }


def json_output(flag: bool | None) -> bool:
    """Whether `status` prints JSON: `--json`/`--no-json` if given, else unless
    stdout is a terminal, so `status | jq` gets JSON."""
    return not sys.stdout.isatty() if flag is None else flag


def parse_since(raw: str) -> int:
    """argparse type for `--since`: an ISO date or date-time, local time
    unless it carries an offset, as epoch milliseconds."""
    try:
        return round(datetime.fromisoformat(raw).timestamp() * 1000)
    except (ValueError, OverflowError, OSError) as exc:
        raise argparse.ArgumentTypeError(
            f"not a date or date-time (e.g. 2026-09-29T13:00): {raw!r}"
        ) from exc


def _address(raw: str) -> ChecksumAddress:
    """argparse type for an EVM address, checksummed.

    Mixed case claims an EIP-55 checksum, so it must match: a mistyped digit in
    a pasted mixed-case address is caught here rather than read as another
    address."""
    try:
        address = Web3.to_checksum_address(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an EVM address: {raw!r}") from exc
    digits = raw[2:] if raw[:2].lower() == "0x" else raw
    mixed = digits != digits.lower() and digits != digits.upper()
    if mixed and digits != address[2:]:
        raise argparse.ArgumentTypeError(f"bad EIP-55 checksum: {raw!r}")
    return address


def _parser() -> argparse.ArgumentParser:
    """One subcommand per `cmd_*`, each dispatched through `run`."""
    # Not argv[0]: under `python3 -m` that is the module's file name.
    parser = argparse.ArgumentParser(
        prog="vault-admin", description="Operator commands for the mainnet vault."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    provision = commands.add_parser("provision", help="clone and set up a vault")
    provision.add_argument(
        "--expected-tvl-usd",
        required=True,
        help="the TVL the Hyper Core guards are sized for, e.g. 160",
    )
    provision.add_argument("--name", default=DEFAULT_NAME)
    provision.add_argument("--symbol", default=DEFAULT_SYMBOL)
    provision.set_defaults(run=cmd_provision)

    check = commands.add_parser("verify", help="read a vault back and check it")
    check.add_argument("--vault", type=_address, required=True)
    check.add_argument("--price-manager", type=_address, required=True)
    check.set_defaults(run=cmd_verify)

    deposit = commands.add_parser("deposit", help="deposit the signer's USDC")
    deposit.add_argument("--vault", type=_address, required=True)
    deposit.add_argument("--price-manager", type=_address, required=True)
    deposit.add_argument("--usdc", required=True, help="amount, e.g. 87.5")
    deposit.set_defaults(run=cmd_deposit)

    request = commands.add_parser(
        "request-withdraw", help="request the signer's shares for withdrawal"
    )
    release = commands.add_parser(
        "release", help="release the signer's request for redemption (ALPHA)"
    )
    redeem = commands.add_parser("redeem", help="redeem the signer's released request")
    for command in (request, release, redeem):
        command.add_argument("--vault", type=_address, required=True)
        command.add_argument("--price-manager", type=_address, required=True)
    request.add_argument("--shares", required=True, help="amount, e.g. 10.5")
    release.add_argument(
        "--drop-released",
        action="store_true",
        help="release even if another request's shares are released, dropping"
        " them (for an abandoned release)",
    )
    request.set_defaults(run=cmd_request_withdraw)
    release.set_defaults(run=cmd_release)
    redeem.set_defaults(run=cmd_redeem)

    off = commands.add_parser(
        "big-blocks-off",
        help="clear the signer's big-block flag, once the clone has landed",
    )
    off.set_defaults(run=cmd_big_blocks_off)

    status = commands.add_parser(
        "status", help="show both legs of the vault the bot trades; sends nothing"
    )
    status.add_argument(
        "--since",
        type=parse_since,
        default=0,
        help="count funding from this local time, e.g. 2026-09-29T13:00 "
        "(default: the whole ledger)",
    )
    status.add_argument(
        "--json",
        action=argparse.BooleanOptionalAction,
        help="one JSON object rather than text "
        "(default: JSON unless stdout is a terminal)",
    )
    status.set_defaults(run=cmd_status)
    return parser


def main(argv: list[str], env: Mapping[str, str]) -> int:
    """Parse, refuse anything but mainnet, run one command; the exit code:
    0 done, 1 failed or declined, 2 refused."""
    args = _parser().parse_args(argv)
    try:
        provider_url = env.get("PROVIDER_URL")
        if not provider_url:
            raise ConfigError("PROVIDER_URL is not set")
        refuse_unless_mainnet(provider_url)
        ctx = Web3Context.from_url(
            url=provider_url, private_key=read_secret("PRIVATE_KEY", env)
        )
        return args.run(args, ctx, env)
    except ConfigError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    except Exception:
        # Scrubbed: an RPC URL in a traceback may carry an API key.
        print(scrub_urls(traceback.format_exc()), file=sys.stderr)
        return 1


def run() -> int:
    """The `vault-admin` console script: `main` on this process's argv and
    environment, `.env` loaded first."""
    load_dotenv()
    return main(sys.argv[1:], os.environ)


if __name__ == "__main__":
    sys.exit(run())
