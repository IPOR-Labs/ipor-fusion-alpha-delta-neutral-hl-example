"""Operator commands for the mainnet vault: provision it, verify it, deposit,
and show where the strategy stands.

    uv run python3 vault_admin.py provision [--name ...] [--symbol ...]
    uv run python3 vault_admin.py verify --vault 0x... --price-manager 0x...
    uv run python3 vault_admin.py deposit --vault 0x... --price-manager 0x... --usdc 87
    uv run python3 vault_admin.py big-blocks-off
    uv run python3 vault_admin.py status [--since 2026-09-29T13:00] [--json]

Mainnet only: every command refuses to run unless `PROVIDER_URL` is HyperEVM
mainnet (see `refuse_unless_mainnet`). The fork is provisioned by the test
fixture instead; pointed at a fork, this tool would still toggle the real key's
big-block flag on Hyper Core, which has no fork.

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
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from fractions import Fraction
from typing import Protocol, TypeVar

from dotenv import load_dotenv
from eth_account import Account
from eth_typing import ChecksumAddress
from hyperliquid.exchange import Exchange
from hyperliquid.utils.constants import MAINNET_API_URL
from ipor_fusion import (
    ERC20,
    PlasmaVault,
    Shares,
    Web3Context,
    WithdrawManager,
    WithdrawRequestInfo,
)
from ipor_fusion.core.fusion_factory import FusionInstance
from ipor_fusion.types import Amount
from web3 import Web3
from web3.exceptions import TimeExhausted
from web3.types import RPCEndpoint

import hyperevm
from alpha_bot import (
    SPOT_SHARE,
    SpotLegProtocol,
    format_btc,
    spot_leg_from_config,
    target_ubtc,
)
from config import (
    AppConfig,
    ConfigError,
    is_local_rpc,
    load_config,
    read_secret,
)
from core_venue import FundingEntry
from core_venue_hl import CoreVenueHL
from logging_config import units_to_str, usd_to_str
from perp_leg import PerpLeg
from provisioning import (
    ERC20_MARKET,
    PriceSources,
    VaultStack,
    clone_vault,
    configure_vault,
    scrub_urls,
    verify,
)

T = TypeVar("T")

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
CORE_TIMEOUT_S = 10.0
# What HyperEVM's own node answers to web3_clientVersion ("hyperliquid evm
# Mainnet"); anvil answers "anvil/v...".
HYPEREVM_CLIENT_PREFIX = "hyperliquid evm"


def refuse_unless_mainnet(
    provider_url: str, node_identity: Callable[[], tuple[int, str]]
) -> None:
    """Raise `ConfigError` unless `provider_url` is a HyperEVM mainnet node.

    Three tells, cheapest first. The URL, before connecting, so a fork that is
    not running is refused as a fork rather than failing to connect (see
    `config.is_local_rpc` for its limits). Then the chain id and the client
    version, from `node_identity`: our anvil fork keeps chain id 999, but
    reports itself as anvil however it is reached, a Docker service name
    included, which the URL cannot show."""
    if is_local_rpc(provider_url):
        raise ConfigError(
            f"PROVIDER_URL is a local node ({provider_url}), presumably a fork: "
            f"this tool acts on mainnet and toggles the key's flag on real Core"
        )
    chain_id, client = node_identity()
    if chain_id != hyperevm.CHAIN_ID:
        raise ConfigError(
            f"PROVIDER_URL serves chain {chain_id}, not HyperEVM ({hyperevm.CHAIN_ID})"
        )
    if not client.startswith(HYPEREVM_CLIENT_PREFIX):
        raise ConfigError(
            f"PROVIDER_URL runs {client!r}, not HyperEVM's node "
            f"({HYPEREVM_CLIENT_PREFIX!r}...): a fork served at chain id 999?"
        )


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
                f"and it fits only a big block. Run `vault_admin.py "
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
            f"{scrub_urls(str(exc))}); run `vault_admin.py big-blocks-off` "
            f"before starting the bot"
        )


def parse_usdc(raw: str) -> Amount:
    """A positive USDC amount, e.g. "87.5", in token units."""
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigError(f"--usdc must be a number; got {raw!r}") from exc
    units = value.scaleb(hyperevm.USDC_DECIMALS)
    if not value.is_finite() or value <= 0 or units != units.to_integral_value():
        raise ConfigError(
            f"--usdc must be positive with at most {hyperevm.USDC_DECIMALS}"
            f" decimals; got {raw!r}"
        )
    return Amount(int(units))


def confirm(prompt: str) -> bool:
    return input(f"{prompt} Type 'yes' to proceed: ").strip() == "yes"


def report(problems: list[str]) -> int:
    """Print `verify`'s findings and PASS or FAIL; the process exit code."""
    for problem in problems:
        print(problem)
    if problems:
        print(f"FAIL: {len(problems)} problem(s)")
        return 1
    print("PASS")
    return 0


def cmd_provision(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Clone in a big block, configure, then verify; the exit code."""
    signer = _signer(ctx)
    if not confirm(
        f"Clone '{args.name}' ({args.symbol}) on HyperEVM mainnet, owned by"
        f" {signer}. Not resumable: a failed run leaves a vault behind."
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
    configure_vault(ctx, instance, MAINNET_PRICE_SOURCES, gas_used=gas_used)
    for label, gas in gas_used.items():
        print(f"gas {label}: {gas}")
    return report(
        verify(ctx, VaultStack.from_instance(instance), MAINNET_PRICE_SOURCES)
    )


def cmd_verify(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    return report(verify(ctx, _read_stack(ctx, args), MAINNET_PRICE_SOURCES))


def read_vault_drift(
    ctx: Web3Context, config: AppConfig, vault: ChecksumAddress
) -> Fraction:
    """`read_cache_drift` over the bot's spot leg; `ConfigError` unless
    `vault` is `PLASMA_VAULT_ADDRESS`, the vault that leg is built on."""
    if config.plasma_vault != vault:
        raise ConfigError(
            f"{vault} is not PLASMA_VAULT_ADDRESS ({config.plasma_vault}),"
            f" whose spot leg the cache drift is read from"
        )
    spot, totals = vault_reads(ctx, config)
    return read_cache_drift(
        spot,
        totals,
        usdc_decimals=config.spot.usdc_decimals,
        ubtc_decimals=config.spot.ubtc_decimals,
    )


def vault_reads(
    ctx: Web3Context, config: AppConfig
) -> tuple[SpotLegProtocol, TotalsReads]:
    """The configured vault's spot leg and its totals, as `status` and
    `read_vault_drift` read them."""
    vault = PlasmaVault(ctx, config.plasma_vault)
    return spot_leg_from_config(ctx, config), VaultTotalsReads(vault)


def cmd_deposit(args: argparse.Namespace, ctx: Web3Context, env: Mapping[str, str]):
    """Verify the vault first: the approval goes to whatever `--vault` says,
    and a mistyped address would get the allowance.

    The shares are priced at the cached `totalAssets`, so the prompt shows the
    spot market's cache drift; nothing refuses on it. The drift is read
    through the bot's config, so `--vault` must be `PLASMA_VAULT_ADDRESS`."""
    signer = _signer(ctx)
    amount = parse_usdc(args.usdc)
    if report(verify(ctx, _read_stack(ctx, args), MAINNET_PRICE_SOURCES)):
        print(f"refusing to deposit into {args.vault}", file=sys.stderr)
        return 1
    usdc = ERC20(ctx, hyperevm.USDC)
    held = usdc.balance_of(signer).call()
    if held < amount:
        raise ConfigError(f"{signer} holds {held} USDC units, less than {amount}")
    drift = read_vault_drift(ctx, load_config(env), args.vault)
    usdc_amount = Decimal(int(amount)).scaleb(-hyperevm.USDC_DECIMALS)
    if not confirm(
        f"Deposit {usdc_amount} USDC ({amount} units) from {signer} into"
        f" {args.vault} (cache drift {format_signed_usd(drift)})."
    ):
        return 1
    vault = PlasmaVault(ctx, args.vault)
    usdc.approve(args.vault, amount).send()
    vault.deposit(amount, signer).send()
    print(f"shares held by {signer}: {vault.balance_of(signer).call()}")
    print(f"vault total assets: {vault.total_assets().call()} USDC units")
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
        """One whole share's value (`convertToAssets`): what `redeem` pays
        while no exit fee is set."""
        ...

    def spot_market_assets(self) -> int:
        """The spot market's balance as the vault last cached it."""
        ...


class VaultTotalsReads:
    """The real `TotalsReads`, over the SDK's `PlasmaVault`."""

    def __init__(self, vault: PlasmaVault):
        self._vault = vault

    def total_assets(self) -> int:
        return self._vault.total_assets().call()

    def total_supply(self) -> int:
        return self._vault.total_supply().call()

    def share_decimals(self) -> int:
        return self._vault.decimals().call()

    def share_price(self, share_decimals: int) -> int:
        # Rounds down: at most one unit below `totalAssets / totalSupply`.
        whole_share = Shares(10**share_decimals)
        return self._vault.convert_to_assets(whole_share).call()

    def spot_market_assets(self) -> int:
        return self._vault.total_assets_in_market(ERC20_MARKET).call()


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
    """What `status` reads of the WithdrawManager, without sending; like
    `TotalsReads`, with `VaultWithdrawReads` the real one. Only per-account
    reads, never event replay: the depositor's request is all `status`
    shows."""

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo: ...

    def shares_to_release(self) -> int: ...

    def assets_of(self, shares: int) -> int:
        """What redeeming `shares` pays now (`convertToAssets`)."""
        ...


class VaultWithdrawReads:
    """The real `WithdrawReads`, over the SDK's `WithdrawManager` and the
    vault it serves."""

    def __init__(self, vault: PlasmaVault, manager: WithdrawManager):
        self._vault = vault
        self._manager = manager

    def request(self, account: ChecksumAddress) -> WithdrawRequestInfo:
        return self._manager.request_info(account).call()

    def shares_to_release(self) -> int:
        return self._manager.get_shares_to_release().call()

    def assets_of(self, shares: int) -> int:
        return self._vault.convert_to_assets(Shares(shares)).call()


def withdraw_manager(ctx: Web3Context, vault: PlasmaVault) -> WithdrawManager | None:
    """`vault`'s WithdrawManager, `None` if it has none. The SDK reads it from
    the vault's storage, so it is the one the vault itself calls."""
    address = vault.withdraw_manager_address()
    return None if address is None else WithdrawManager(ctx, address)


def withdraw_reads(ctx: Web3Context, vault: PlasmaVault) -> WithdrawReads | None:
    """`None` if the vault has no WithdrawManager: a state to show, not an
    error."""
    manager = withdraw_manager(ctx, vault)
    return None if manager is None else VaultWithdrawReads(vault, manager)


@dataclass(frozen=True)
class WithdrawalStatus:
    """The depositor's withdrawal request, and the shares released for
    redemption. Shares in share units, assets in USDC units."""

    # 0 if there is no request; a redeem decreases it by the shares redeemed
    request_shares: int
    # what redeeming the request pays now, at today's share price
    request_usdc: int
    # block timestamp, seconds
    window_ends_at: int
    # released, within its window, and covered by `shares_to_release`
    can_redeem: bool
    shares_to_release: int

    @property
    def has_request(self) -> bool:
        return self.request_shares != 0


@dataclass(frozen=True)
class Status:
    """Both legs as the tick reads them, plus what the tick derives from that,
    and the depositor's withdrawal.

    Every value, the short's included, is taken at the vault's feed price
    `usdc_per_ubtc`: that is the price the tick measures the delta at, and the
    point is to show the numbers the bot sees."""

    idle_usdc: Amount
    held_ubtc: Amount
    usdc_per_ubtc: Fraction
    short_btc: Decimal
    margin_usd: Decimal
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
    def target_ubtc(self) -> Amount:
        return target_ubtc(
            self.idle_usdc,
            self.held_ubtc,
            self.usdc_per_ubtc,
            SPOT_SHARE,
            usdc_decimals=self.usdc_decimals,
            ubtc_decimals=self.ubtc_decimals,
        )


def read_status(
    spot: SpotLegProtocol,
    perp: PerpLeg,
    usdc_decimals: int,
    ubtc_decimals: int,
    since_ms: int,
    totals: TotalsReads,
    withdrawal: WithdrawReads | None,
    depositor: ChecksumAddress,
) -> Status:
    """The reads of `AlphaBot.tick`'s steps 1-3, in its order, then the
    vault's totals, the funding paid to the hedge from `since_ms` on, then
    `depositor`'s withdrawal unless `withdrawal` is `None`; nothing is sent.

    The reads are not pinned to one block: a tick trading between the spot
    leg's reads and the totals shows part of its trade as cache drift."""
    margin_usd = perp.require_funded()
    short_btc = perp.read_short_btc()
    idle_usdc = spot.read_idle_usdc()
    held_ubtc = spot.read_position_ubtc()
    usdc_per_ubtc = spot.usdc_per_ubtc()
    vault_totals = read_totals(totals)
    funding = tuple(perp.funding_received(since_ms))
    withdrawal_status = (
        None if withdrawal is None else read_withdrawal(withdrawal, depositor)
    )
    return Status(
        idle_usdc=idle_usdc,
        held_ubtc=held_ubtc,
        usdc_per_ubtc=usdc_per_ubtc,
        short_btc=short_btc,
        margin_usd=margin_usd,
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


def read_cache_drift(
    spot: SpotLegProtocol,
    totals: TotalsReads,
    *,
    usdc_decimals: int,
    ubtc_decimals: int,
) -> Fraction:
    """`cache_drift_usd` read afresh, the spot leg first, as `read_status`
    reads it."""
    held_ubtc = spot.read_position_ubtc()
    usdc_per_ubtc = spot.usdc_per_ubtc()
    return cache_drift_usd(
        totals.spot_market_assets(),
        held_ubtc,
        usdc_per_ubtc,
        usdc_decimals=usdc_decimals,
        ubtc_decimals=ubtc_decimals,
    )


def read_withdrawal(
    withdrawal: WithdrawReads, depositor: ChecksumAddress
) -> WithdrawalStatus:
    """`canWithdraw` checks the request's window and release time only; a
    redeem also takes its shares off `sharesToRelease` and reverts when that
    is short, so both must hold for the request to be redeemable."""
    request = withdrawal.request(depositor)
    shares_to_release = withdrawal.shares_to_release()
    return WithdrawalStatus(
        request_shares=request.shares,
        request_usdc=withdrawal.assets_of(request.shares),
        window_ends_at=request.end_withdraw_window_timestamp,
        can_redeem=request.can_withdraw and shares_to_release >= request.shares,
        shares_to_release=shares_to_release,
    )


def format_usd(value: Fraction | Decimal, places: int = 2) -> str:
    """Rounded as `usd_to_str` rounds the JSON, so the two never differ by a
    cent."""
    return f"${Fraction(value):,.{places}f}"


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
                format_usd(status.usdc_to_usd(totals.share_price), places=4),
            ),
        ],
    )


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
    target = units_to_str(int(status.target_ubtc), status.ubtc_decimals)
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
    return format_section(
        "hedge",
        [
            format_field("short", short),
            format_field("delta", format_delta(status.spot_ahead_usd)),
            format_field("margin", format_usd(status.margin_usd)),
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
    first = datetime.fromtimestamp(min(e.time_ms for e in funding) / 1000)
    return f"{format_signed_usd(total, places=4)}, {count} since {first:%Y-%m-%d %H:%M}"


def format_withdrawal(status: Status) -> str:
    """The depositor's request, and the shares released for redemption, which
    a release sets for all requests at once."""
    withdrawal = status.withdrawal
    if withdrawal is None:
        return format_section("withdrawal", ["not configured"])
    decimals = status.totals.share_decimals
    requested = window_ends = redeemable = None
    if withdrawal.has_request:
        usd = format_usd(status.usdc_to_usd(withdrawal.request_usdc))
        requested = (
            f"{units_to_str(withdrawal.request_shares, decimals)} shares ({usd})"
        )
        window_ends = (
            f"{datetime.fromtimestamp(withdrawal.window_ends_at):%Y-%m-%d %H:%M}"
        )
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
    and the signer's withdrawal if the vault has a WithdrawManager: the signer
    is the depositor.

    Read-only, so it is safe to run beside a live bot. Requires `HL_AGENT_KEY`
    because `CoreVenueHL` is only built from an agent account; neither key
    signs anything here.

    Refuses a non-mainnet `HL_NETWORK`: `main` checks only the EVM side, and a
    mainnet vault beside a testnet short prints a delta that looks right.

    Text with one field per line, or one JSON object (`status_fields`), by
    `json_output`."""
    config = load_config(env)
    if not config.core_network.is_mainnet:
        raise ConfigError("HL_NETWORK is not mainnet: the vault is on mainnet")
    venue = CoreVenueHL.from_account(
        config.core_network,
        Account.from_key(read_secret("HL_AGENT_KEY", env)),
        account_address=config.perp.address,
    )
    spot, totals = vault_reads(ctx, config)
    status = read_status(
        spot,
        PerpLeg(venue, config.perp),
        usdc_decimals=config.spot.usdc_decimals,
        ubtc_decimals=config.spot.ubtc_decimals,
        since_ms=args.since,
        totals=totals,
        withdrawal=withdraw_reads(ctx, PlasmaVault(ctx, config.plasma_vault)),
        depositor=_signer(ctx),
    )
    as_json = json_output(args.json)
    print(json.dumps(status_fields(status)) if as_json else format_status(status))
    return 0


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
        timeout=CORE_TIMEOUT_S,
    )


def utc_time(seconds: int) -> str:
    """Epoch seconds as RFC 3339 UTC, like the logs' `ts`."""
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_fields(status: Status) -> dict[str, object]:
    """`status` as one flat JSON object, under the tick log's field names where
    the tick has the value. Every key is always there: null when there is
    nothing to report, and a sum of no funding payments is `"0"`."""
    funding, totals = status.funding, status.totals
    withdrawal = status.withdrawal
    requested = (
        withdrawal if withdrawal is not None and withdrawal.has_request else None
    )
    return {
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
        "spot_target_ubtc": units_to_str(int(status.target_ubtc), status.ubtc_decimals),
        "margin_usd": usd_to_str(status.margin_usd),
        "btc_usd": usd_to_str(status.usdc_per_ubtc),
        # Exact: an hourly payment on a small hedge is a fraction of a cent.
        "funding_usdc": f"{sum((e.usdc for e in funding), Decimal(0)):f}",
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
            if requested is None
            else units_to_str(requested.request_usdc, status.usdc_decimals)
        ),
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
    parser = argparse.ArgumentParser(
        description="Operator commands for the mainnet vault."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    provision = commands.add_parser("provision", help="clone and set up a vault")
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
        refuse_unless_mainnet(provider_url, lambda: _node_identity(provider_url))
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


def _node_identity(provider_url: str) -> tuple[int, str]:
    """Chain id and `web3_clientVersion` of the node at `provider_url`."""
    web3 = Web3(Web3.HTTPProvider(provider_url))
    return web3.eth.chain_id, web3.client_version


if __name__ == "__main__":
    load_dotenv()
    sys.exit(main(sys.argv[1:], os.environ))
