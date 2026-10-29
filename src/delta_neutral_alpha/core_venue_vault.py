"""The read half of `CoreVenue`, for a Plasma Vault's own Hyper Core account.

Core state comes from the read precompiles on HyperEVM, through the SDK's
`HyperCoreReader`; the funding ledger, which no precompile carries, from the
info API (`hl_info`). Reads only: the class has no `order`, so it does not
satisfy `CoreVenue`.

Every failure of a read raises `CoreVenueError`, as in `core_venue_hl.py`, and
so does a venue value that does not parse (a zero mark price, a coin Core
names differently from the info API). An argument error (a malformed address)
raises `ValueError`, as there.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TypeVar

from eth_typing import ChecksumAddress
from hyperliquid.info import Info
from ipor_fusion import Call, Multicall3, Web3Context, parse_checksum_address
from ipor_fusion.fuses.hypercore import NATIVE_PERP_DEX, perp_dex_of
from ipor_fusion.hypercore import HyperCoreAsset, HyperCoreReader, precompile_index_of

from delta_neutral_alpha import hl_info, hyperevm
from delta_neutral_alpha.core_scales import (
    entry_px_from_raw,
    perp_px_from_raw,
    szi_from_raw,
    usd_from_raw,
)
from delta_neutral_alpha.core_venue import (
    MAINNET_API_URL,
    CoreVenueError,
    FundingEntry,
    VenuePerpPosition,
)
from delta_neutral_alpha.hl_precision import PERP_MAX_DECIMALS, check_sz_decimals

_T = TypeVar("_T")

_READER = HyperCoreReader()


@dataclass(frozen=True)
class _Market:
    """What the precompiles need to read one perp, resolved once."""

    read_index: int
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
    """The read half of `CoreVenue`, for the Core account a Plasma Vault holds
    through its market-55 fuses; the account is the vault's own address.

    Reads take an `address` like every `CoreVenue`, so any Core account can be
    read; the bot reads the vault's."""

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
        return _Market(read_index=read_index, sz_decimals=asset_info.sz_decimals)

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
        the mark -- go in one Multicall3 `aggregate3` call, so they see one Core
        state: read apart, a fill between them would pair a new size with an
        old margin. The raw call, not `Multicall3Batch`: the batch re-reads
        each value alone when `aggregate3` answers nothing, and this raises
        instead. No precompile reports a liquidation price, so it is None.

        `margin_used` is the account's, across all its venue positions, also
        for an isolated one: the same as the venue position's while the
        account holds no other and margins it cross."""
        market = self._market(coin)
        user = parse_checksum_address(address)
        what = f"venue_position({address}, {coin})"
        position_call = _READER.position(user, market.read_index)
        summary_call = _READER.account_margin_summary(NATIVE_PERP_DEX, user)
        mark_call = _READER.mark_px(market.read_index)
        results = self._read(
            Multicall3(self._ctx).aggregate3([position_call, summary_call, mark_call]),
            what,
        )
        if len(results) != 3:
            raise CoreVenueError(f"{what}: {len(results)} answers to 3 reads")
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
