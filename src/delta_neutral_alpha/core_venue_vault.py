"""A Plasma Vault's own Hyper Core account, as two protocols: `CoreVenue`,
what the perp leg trades through, and `alpha_bot.CoreAccountProtocol`, what
the tick needs from the account beyond the perp leg.

Core state comes from the read precompiles on HyperEVM, through the SDK's
`HyperCoreReader`; the funding ledger, which no precompile carries, from the
info API (`hl_info`). Writes are the vault's own calls, sent by the
context's signer.

`CoreVenue`:

- the reads of a venue position, the account and the market;
- orders: `execute` with the market-55 order fuse (`HyperCoreOrderFuse`).

`alpha_bot.CoreAccountProtocol`:

- the vault's pending-action state: the SDK's `HyperCorePendingReader`,
  through the vault's `UniversalReader`;
- the vault's USDC on Core spot: the spot-balance precompile;
- the refresh of market 55: the vault's `updateMarketsBalances`;
- the transfer of the vault's USDC to Core spot: `execute` with the market-55
  deposit fuse (`HyperCoreDepositFuse`);
- the move of Core spot USDC to perp margin: `execute` with the market-55
  margin fuse (`HyperCoreMarginFuse`).

Every failure of a read raises `CoreVenueError` (through `hl_info.read_venue`),
and so does a venue value that does not parse (a zero mark price, a coin Core
names differently from the info API). A write (an order, the refresh, a
transfer) the vault or its fuse refuses raises `CoreVenueError` too; one whose
outcome is unknown (no receipt, a transport failure) raises
`CoreVenueUncertainError`. An argument error (a malformed address, an off-grid
order, a zero transfer, a context with no signer) raises `ValueError`.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, replace
from decimal import Decimal
from typing import TypeVar, cast

from eth_typing import ChecksumAddress
from hyperliquid.info import Info
from hyperliquid.utils.constants import MAINNET_API_URL
from ipor_fusion import (
    Amount,
    Call,
    ChainId,
    HyperCoreEventDecodeError,
    Multicall3,
    PlasmaVault,
    PlasmaVaultAddress,
    TransactionError,
    Web3Context,
    parse_checksum_address,
)
from ipor_fusion.fuses.hypercore import (
    NATIVE_PERP_DEX,
    HyperCoreDepositFuse,
    HyperCoreMarginFuse,
    HyperCoreOrderFuse,
    TimeInForce,
    perp_dex_of,
)
from ipor_fusion.fuses.hypercore_event_decoding import (
    HyperCoreDepositFuseEnterEvent,
    find_hypercore_events,
)
from ipor_fusion.hypercore import (
    HYPERCORE_MARKET,
    HYPERCORE_PENDING_READERS,
    USD6_DECIMALS,
    USDC_TOKEN_INDEX,
    HyperCoreActionClass,
    HyperCoreAsset,
    HyperCoreClientOrderId,
    HyperCorePendingReader,
    HyperCoreReader,
    precompile_index_of,
)
from web3.exceptions import ContractLogicError
from web3.types import Timestamp, TxReceipt

from delta_neutral_alpha import hl_info, hyperevm
from delta_neutral_alpha.core_scales import (
    entry_px_from_raw,
    order_px_int,
    order_sz_int,
    perp_px_from_raw,
    spot_from_raw,
    szi_from_raw,
    usd6_floor,
    usd_from_raw,
)
from delta_neutral_alpha.core_venue import (
    CoreVenueError,
    CoreVenueUncertainError,
    FundingEntry,
    SentOrder,
    VenuePerpPosition,
    cloid_hex,
    require_positive,
)
from delta_neutral_alpha.hl_precision import (
    PERP_MAX_DECIMALS,
    check_sz_decimals,
    require_on_grid,
)
from delta_neutral_alpha.logging_config import units_to_str
from delta_neutral_alpha.sent_tx import SentTx
from delta_neutral_alpha.validation import require_plain_int

_T = TypeVar("_T")

_READER = HyperCoreReader()
# Stateless: the vault delegatecalls it, so one deployment serves every vault.
_PENDING_READER = HYPERCORE_PENDING_READERS[ChainId(hyperevm.CHAIN_ID)]

# What Core keeps of a fresh account's first transfer to Core spot
# (`CoreVenueVault.transfer_to_core`; measured on mainnet).
CORE_ACTIVATION_FEE_USD = Decimal(1)


@dataclass(frozen=True)
class CorePendingState:
    """The vault's last Hyper Core action, and whether it is still pending: a
    narrow view of the SDK's `HyperCorePendingState`, the fields the tick and
    its log need.

    While an action is pending, the vault's `execute` and
    `updateMarketsBalances` revert for every caller, the alpha bot signer
    included. A settled action keeps its fields until the next one, so they
    describe a live wait only while `is_action_pending` is true."""

    is_action_pending: bool
    action_class: HyperCoreActionClass
    action_nonce: int
    # The earliest the action can settle; None with no action recorded.
    pending_until: Timestamp | None
    # A transfer waiting for its effect settles by then, the effect seen or
    # not; None for an action that waits for none.
    timeout_at: Timestamp | None
    # Core's L1 block at the read.
    current_l1_block: int


@dataclass(frozen=True)
class CoreSpotUsdc:
    """The vault's USDC on Core spot (`spotBalance` of token 0), in USDC.

    `total` is the vault's capital there, as the NAV counts it; `hold` is the
    part Core reserves for open spot orders, which a move to perp margin
    cannot take (`HyperCoreMarginFuse` caps a move at `free`)."""

    total: Decimal
    hold: Decimal

    def __post_init__(self) -> None:
        if not Decimal(0) <= self.hold <= self.total:
            raise ValueError(
                f"CoreSpotUsdc needs 0 <= hold <= total; got hold {self.hold},"
                f" total {self.total}"
            )

    @property
    def free(self) -> Decimal:
        return self.total - self.hold


@dataclass(frozen=True)
class SentTransfer:
    """A transfer of the vault's USDC to Core, mined. Says nothing about the
    credit: Core books it later, and `pending_state` shows when."""

    usdc: Amount  # what left the vault, EVM units (`USDC_DECIMALS`, 6)
    tx: SentTx

    def __post_init__(self) -> None:
        require_plain_int("SentTransfer.usdc", self.usdc)
        if self.usdc <= 0:
            raise ValueError(f"SentTransfer.usdc must be > 0; got {self.usdc}")


def _time_or_none(value: Timestamp) -> Timestamp | None:
    # The contract leaves a time it does not use at 0.
    return value or None


@dataclass(frozen=True)
class _Market:
    """One perp's market data, resolved once."""

    asset: HyperCoreAsset  # the CoreWriter asset, for orders
    read_index: int  # the precompiles' index, for reads
    sz_decimals: int


def _decoded(call: Call[_T], result: tuple[bool, bytes], what: str) -> _T:
    """One sub-call of an `aggregate3` batch, decoded; a failed or empty one
    raises rather than being re-read alone, which would pair it with a later
    Core state than the rest of the batch."""
    ok, data = result
    if not ok or not data:
        raise CoreVenueError(f"Hyper Core read failed ({what}): no answer in the batch")
    return hl_info.read_venue(lambda: call.decode(data), what)


class CoreVenueVault:
    """The Core account a Plasma Vault holds through its market-55 fuses; the
    account is the vault's own address.

    Implements `CoreVenue` and `alpha_bot.CoreAccountProtocol`, by their
    methods: this module cannot import `alpha_bot`, which imports it. One
    class does both because both use the same account, the same signer and
    the same reads.

    Reads take an `address` like every `CoreVenue`, so any Core account can be
    read; the bot reads the vault's. Writes (orders, the refresh, the
    transfers) need `ctx` to sign as the alpha bot signer."""

    def __init__(
        self,
        ctx: Web3Context,
        vault: ChecksumAddress,
        info: Info,
        coins: Sequence[str],
    ) -> None:
        """Resolves each of `coins` to its precompile read index now: a coin
        not given here raises on every read. `from_vault` is the constructor
        production uses; this one takes the `Info` so a test can pass a fake.

        Network-bound: one precompile read per coin."""
        self._ctx = ctx
        self._vault = parse_checksum_address(vault)
        self._plasma_vault = PlasmaVault(PlasmaVaultAddress(self._vault))
        self._pending_reader = HyperCorePendingReader(
            PlasmaVaultAddress(self._vault), _PENDING_READER
        )
        self._order_fuse = HyperCoreOrderFuse(hyperevm.HYPERCORE_ORDER_FUSE)
        self._deposit_fuse = HyperCoreDepositFuse(hyperevm.HYPERCORE_DEPOSIT_FUSE)
        self._margin_fuse = HyperCoreMarginFuse(hyperevm.HYPERCORE_MARGIN_FUSE)
        self._info = info
        self._markets = {coin: self._resolve(coin) for coin in coins}

    @classmethod
    def from_vault(
        cls,
        ctx: Web3Context,
        vault: ChecksumAddress,
        coins: Sequence[str],
        timeout: float = hl_info.HTTP_TIMEOUT_S,
    ) -> CoreVenueVault:
        """Builds the `Info` client for the chain `ctx` is on. Only HyperEVM
        mainnet is supported, and its Core is the mainnet info API: nothing is
        signed for Core here, so the URL is the only thing the network
        decides."""
        if ctx.chain_id != hyperevm.CHAIN_ID:
            raise ValueError(
                f"chain {ctx.chain_id} is not HyperEVM mainnet ({hyperevm.CHAIN_ID})"
            )
        # `Info` loads the asset metadata as it is built.
        info = hl_info.read_venue(
            lambda: Info(MAINNET_API_URL, skip_ws=True, timeout=timeout),
            "Info(meta)",
        )
        return cls(ctx, vault, info, coins)

    def _read(self, call: Call[_T], what: str) -> _T:
        return hl_info.read_venue(lambda: call.call(self._ctx), what)

    def _read_batch(
        self, calls: Sequence[Call[object]], what: str
    ) -> list[tuple[bool, bytes]]:
        """`calls` in one Multicall3 `aggregate3` call: one round trip, one
        Core state. Decode each answer with `_decoded`. The raw call, not
        `Multicall3Batch`: the batch re-reads each value alone when
        `aggregate3` answers nothing, and this raises instead."""
        results = self._read(Multicall3(self._ctx).aggregate3(calls), what)
        if len(results) != len(calls):
            raise CoreVenueError(
                f"{what}: {len(results)} answers to {len(calls)} reads"
            )
        return results

    def _resolve(self, coin: str) -> _Market:
        """The read index of `coin`, checked against Core's own name for it.

        The info API maps the name to an asset and Core's `perpAssetInfo`
        names the asset back; the two must agree, or every read would quietly
        be of another market. Only native perps: the margin summary is read on
        the native dex."""
        try:
            asset = HyperCoreAsset(self._info.name_to_asset(coin))
            read_index = precompile_index_of(asset)
            dex = perp_dex_of(asset)
        except (KeyError, ValueError) as exc:
            raise CoreVenueError(f"unknown perp coin {coin!r}") from exc
        if dex != NATIVE_PERP_DEX:
            raise CoreVenueError(f"{coin!r} is on perp dex {dex}, not the native one")
        what = f"perpAssetInfo({read_index})"
        asset_info = self._read(_READER.perp_asset_info(read_index), what)
        if asset_info.coin != coin:
            raise CoreVenueError(
                f"the info API maps {coin!r} to asset {asset}, but Core's "
                f"{what} names it {asset_info.coin!r}"
            )
        try:
            check_sz_decimals(asset_info.sz_decimals, PERP_MAX_DECIMALS)
        except ValueError as exc:
            raise CoreVenueError(f"{what}: {exc}") from exc
        return _Market(
            asset=asset, read_index=read_index, sz_decimals=asset_info.sz_decimals
        )

    def _market(self, coin: str) -> _Market:
        try:
            return self._markets[coin]
        except KeyError as exc:
            raise CoreVenueError(
                f"coin {coin!r} was not resolved at construction"
            ) from exc

    @property
    def account_address(self) -> str:
        """The vault: its Core account is the one the fuses act on."""
        return self._vault

    # reads

    def account_value(self, address: str) -> Decimal:
        """USD equity on the native perp dex (`accountMarginSummary`), signed.
        An address with no Core account reads as 0."""
        user = parse_checksum_address(address)
        summary = self._read(
            _READER.account_margin_summary(NATIVE_PERP_DEX, user),
            f"accountMarginSummary({address})",
        )
        return usd_from_raw(summary.account_value)

    def venue_position(self, address: str, coin: str) -> VenuePerpPosition | None:
        """The `coin` venue position of `address`, or None when flat in it.

        Its three reads -- the venue position, the account's margin summary and
        the mark -- go in one batch (`_read_batch`), so they see one Core
        state: read apart, a fill between them would pair a new size with an
        old margin.

        No precompile reports a liquidation price. These reads, with
        `perpAssetInfo`'s `max_leverage`, are enough to compute it
        (docs/DEVELOPMENT.md, "The liquidation price, from precompiles"). The
        code leaves it None.

        `margin_used` is the account's, across all its venue positions, also
        for an isolated one: the same as the venue position's while the
        account holds no other and margins it cross."""
        market = self._market(coin)
        user = parse_checksum_address(address)
        what = f"venue_position({address}, {coin})"
        position_call = _READER.position(user, market.read_index)
        summary_call = _READER.account_margin_summary(NATIVE_PERP_DEX, user)
        mark_call = _READER.mark_px(market.read_index)
        results = self._read_batch([position_call, summary_call, mark_call], what)
        position = _decoded(position_call, results[0], f"{what}: position")
        summary = _decoded(summary_call, results[1], f"{what}: margin summary")
        raw_mark = _decoded(mark_call, results[2], f"{what}: mark price")
        if position.szi == 0:
            return None
        try:
            # A ValueError from here on comes from a venue value, so it is the
            # venue's: a CoreVenueError, not the ValueError the scale helpers
            # and `VenuePerpPosition` raise for caller bugs.
            szi = szi_from_raw(position.szi, market.sz_decimals)
            mark = perp_px_from_raw(raw_mark, market.sz_decimals)
            return VenuePerpPosition(
                coin=coin,
                szi=szi,
                entry_px=entry_px_from_raw(
                    position.entry_ntl, position.szi, market.sz_decimals
                ),
                margin_used=usd_from_raw(summary.margin_used),
                position_value=abs(szi) * mark,
                liquidation_px=None,
                leverage=position.leverage,
                is_cross=not position.is_isolated,
            )
        except ValueError as exc:
            raise CoreVenueError(f"{what}: {exc}") from exc

    def mark_px(self, coin: str) -> Decimal:
        """`markPx` for `coin`. A zero (an unknown or empty market) raises."""
        market = self._market(coin)
        raw = self._read(_READER.mark_px(market.read_index), f"markPx({coin})")
        try:
            return perp_px_from_raw(raw, market.sz_decimals)
        except ValueError as exc:
            raise CoreVenueError(f"markPx({coin}): {exc}") from exc

    def sz_decimals(self, coin: str) -> int:
        """`szDecimals` from `perpAssetInfo`, read at construction."""
        return self._market(coin).sz_decimals

    def funding_since(self, address: str, since_ms: int) -> list[FundingEntry]:
        """Every funding payment to `address` from `since_ms` on, in time order
        (`hl_info.funding_since`)."""
        return hl_info.funding_since(self._info, address, since_ms)

    def pending_state(self) -> CorePendingState:
        """The vault's pending-action state, as its pending-action pre-hook
        sees it (`HyperCorePendingReader.pendingState()`). Not part of
        `CoreVenue`: it is the vault's, and gates every `execute`, spot swaps
        included."""
        state = self._read(self._pending_reader.pending_state(), "pendingState()")
        return CorePendingState(
            is_action_pending=state.pending,
            action_class=state.action_class,
            action_nonce=state.action_nonce,
            pending_until=_time_or_none(state.pending_until),
            timeout_at=_time_or_none(state.timeout_at),
            current_l1_block=state.current_l1_block,
        )

    def core_usdc(self) -> CoreSpotUsdc:
        """The vault's USDC on Core spot (`spotBalance` of token 0): deposited
        to Core, not yet moved to perp margin. Not part of `CoreVenue`, which
        is perp-only. A `hold` over `total` raises `CoreVenueError`: Core
        never reports one.

        The scale is read from `tokenInfo` on every call, as the SDK's
        market-55 valuation does; the constructor resolves perp metadata
        only. Both reads go in one batch (`_read_batch`).

        An account Core does not know reads as 0: probed on mainnet
        (2026-11-03), a random address answers `coreUserExists` false and
        `spotBalance` all zeros, no revert. So `vault-admin status` works
        before the vault's first deposit to Core."""
        what = f"core_usdc({self._vault})"
        balance_call = _READER.spot_balance(self._vault, USDC_TOKEN_INDEX)
        token_call = _READER.token_info(USDC_TOKEN_INDEX)
        results = self._read_batch([balance_call, token_call], what)
        balance = _decoded(balance_call, results[0], f"{what}: spotBalance")
        token = _decoded(token_call, results[1], f"{what}: tokenInfo")
        try:
            return CoreSpotUsdc(
                total=spot_from_raw(balance.total, token.wei_decimals),
                hold=spot_from_raw(balance.hold, token.wei_decimals),
            )
        except ValueError as exc:
            raise CoreVenueError(f"{what}: {exc}") from exc

    # writes

    def order(
        self,
        coin: str,
        is_buy: bool,
        size: Decimal,
        limit_px: Decimal,
        reduce_only: bool = False,
        *,
        cloid: int,
    ) -> SentOrder:
        """Send one IOC order carrying `cloid` as the vault's `execute`, and
        return once the transaction is mined.

        The receipt says only that CoreWriter queued the order: Core runs it in
        a later L1 block. A revert is a refusal (`CoreVenueError`), whether the
        gas estimate or the mined transaction hit it; anything else raised
        while sending leaves the outcome unknown (`CoreVenueUncertainError`).
        That includes a `ValueError`: web3 raises one for an unparsable RPC
        answer, also after the broadcast, so a context with a signer address
        but no key reads as uncertain too (the SDK cannot tell callers whether
        a context holds a key). A context with no signer raises `ValueError`
        before anything is sent.

        `size` and `limit_px` must already be on the venue grid
        (`hl_precision.require_on_grid`)."""
        require_positive("order size", size)
        market = self._market(coin)
        require_on_grid(coin, size, limit_px, market.sz_decimals)
        # Built first, so an invalid cloid raises before anything is sent.
        sent = SentOrder(cloid=cloid, tx=None)
        action = self._order_fuse.enter(
            asset=market.asset,
            is_buy=is_buy,
            limit_px=order_px_int(limit_px),
            sz=order_sz_int(size),
            tif=TimeInForce.IOC,
            cloid=HyperCoreClientOrderId(cloid),
            reduce_only=reduce_only,
        )
        tx = self._send(
            self._plasma_vault.execute([action]), f"{coin} order {cloid_hex(cloid)}"
        )
        return replace(sent, tx=tx)

    def refresh_core_market(self) -> SentTx:
        """Send the vault's `updateMarketsBalances([55])`, so the value it
        stores for market 55 is the Core account's now; return once mined.
        Not part of `CoreVenue`: the market is the vault's.

        An `execute` through a market-55 fuse (an order) refreshes the market
        itself; this is for a tick that sends none. Errors as for `order`: a
        revert (a missing `UPDATE_MARKETS_BALANCES_ROLE`, a pending Core
        action) is a `CoreVenueError`, anything else raised while sending a
        `CoreVenueUncertainError`."""
        return self._send(
            self._plasma_vault.update_markets_balances([HYPERCORE_MARKET]),
            f"market {HYPERCORE_MARKET} refresh",
        )

    def transfer_to_core(self, usdc: Amount) -> SentTransfer:
        """Send up to `usdc` (EVM units, `USDC_DECIMALS` (6)) of the vault's
        USDC to its Core spot balance as the vault's `execute` with the
        market-55 deposit fuse (`HyperCoreDepositFuse`); return once mined,
        with the amount that left the vault. Not part of `CoreVenue`: the USDC
        is the vault's.

        The fuse sends the smaller of `usdc` and the vault's USDC balance, so
        the amount returned, read from the fuse's `HyperCoreDepositFuseEnter`
        event, is the one to account for. A vault with no USDC sends nothing:
        the transaction mines, and this raises `CoreVenueError`. An event that
        does not decode raises `CoreVenueUncertainError`, as USDC may have
        left. Other errors as for `order`; a zero amount raises `ValueError`
        before anything is sent.

        Core credits the transfer a block or more later. A fresh Core account
        pays `CORE_ACTIVATION_FEE_USD` out of its first transfer; the fuse's
        expected credit allows for it. Until the credit
        shows on Core spot, or the transfer times out, the vault's action is
        pending (`pending_state`): its `execute` and `updateMarketsBalances`
        revert."""
        action = self._deposit_fuse.enter(token_index=USDC_TOKEN_INDEX, amount=usdc)
        what = (
            f"transfer of up to ${units_to_str(usdc, hyperevm.USDC_DECIMALS)} to Core"
        )
        receipt = self._send_receipt(self._plasma_vault.execute([action]), what)
        tx = SentTx.from_receipt(receipt)
        try:
            events = [
                event
                for event in find_hypercore_events(receipt, "HyperCoreDepositFuseEnter")
                if event.fuse == hyperevm.HYPERCORE_DEPOSIT_FUSE
            ]
        except HyperCoreEventDecodeError as exc:
            raise CoreVenueUncertainError(
                f"{what}: mined ({tx.tx_hash}), but its deposit event does not "
                f"decode: {exc!r}"
            ) from exc
        if not events:
            raise CoreVenueError(
                f"{what}: mined ({tx.tx_hash}), but sent nothing: the vault "
                "holds no USDC"
            )
        if len(events) > 1:
            raise CoreVenueUncertainError(
                f"{what}: mined ({tx.tx_hash}) with {len(events)} deposit events"
            )
        args = cast(HyperCoreDepositFuseEnterEvent, events[0]).args
        return SentTransfer(usdc=args["amount"], tx=tx)

    def transfer_to_perp(self, usd: Decimal) -> SentTx:
        """Move `usd` of the vault's Core spot USDC to its perp margin as the
        vault's `execute` with the market-55 margin fuse
        (`HyperCoreMarginFuse`); return once mined. Not part of `CoreVenue`:
        the USDC is the vault's.

        `usd` is floored to the fuse's 6 decimals (`usd6_floor`), which drops
        Core spot's 7th and 8th decimals. The fuse moves exactly that or
        reverts: an unactivated account, a move over the market's
        `MaxUsdClassTransferUsd6` cap or over Core spot's free USDC
        (`core_usdc().free`) is a `CoreVenueError`. Other errors as for
        `order`; an amount that floors to zero raises `ValueError` before
        anything is sent.

        The move has no Core credit to wait for: the vault's action is pending
        (`pending_state`) until the market's transfer window
        (`WindowTransferSeconds`) has passed and Core's L1 block has
        advanced."""
        usd6 = usd6_floor(usd)
        action = self._margin_fuse.enter(usd6=usd6, to_perp=True)
        what = f"move of ${units_to_str(usd6, USD6_DECIMALS)} to perp margin"
        return self._send(self._plasma_vault.execute([action]), what)

    def _send(self, call: Call[None], what: str) -> SentTx:
        """Send `call` signed by `ctx` (`_send_receipt`); its hash and gas."""
        return SentTx.from_receipt(self._send_receipt(call, what))

    def _send_receipt(self, call: Call[None], what: str) -> TxReceipt:
        """Send `call` signed by `ctx`, the errors split as `order` describes.
        A context with no signer raises `ValueError` before anything is sent."""
        if self._ctx.signer is None:
            raise ValueError(f"{what} needs a signing context; ctx has no signer")
        try:
            return call.send(self._ctx)
        except ContractLogicError as exc:
            raise CoreVenueError(f"{what} reverts, not sent: {exc!r}") from exc
        except TransactionError as exc:
            raise CoreVenueError(f"{what} reverted on chain: {exc!r}") from exc
        except Exception as exc:
            raise CoreVenueUncertainError(f"{what}: outcome unknown: {exc!r}") from exc
