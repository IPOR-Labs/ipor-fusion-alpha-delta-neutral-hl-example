"""`CoreVenue` over the official Hyperliquid SDK.

Split from `core_venue.py` so that importing the `CoreVenue` protocol, its
value objects and `NetworkConfig` costs nothing but two string constants.
Everything that needs `Exchange`, `Info`, `eth_account` and their
transitive `requests` / `msgpack` / `websockets` stack lives here, and only the
composition root imports it.

Every *venue* failure raises `CoreVenueError`, so a caller that never imports
the SDK can still catch what this module throws. Writes additionally
distinguish `CoreVenueUncertainError`, the half whose outcome the venue never
reported; reads do not, because a read changes nothing and so has no uncertain
outcome -- either we learned the state or we did not.

Argument errors are the deliberate exception and raise `ValueError` before
anything is sent: a non-positive size, a price off the venue grid. Those are
bugs in the caller, not outcomes at the venue, and a tick loop that reported
and retried them would retry the same bug forever.
"""

from __future__ import annotations

import time
from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from eth_account.signers.local import LocalAccount
from hyperliquid.exchange import Exchange
from hyperliquid.info import Info
from hyperliquid.utils.error import ClientError, ServerError
from hyperliquid.utils.signing import OrderType
from hyperliquid.utils.types import Cloid

from delta_neutral_alpha.core_venue import (
    CoreVenueError,
    CoreVenueUncertainError,
    FundingEntry,
    NetworkConfig,
    SentOrder,
    VenuePerpPosition,
    require_plain_int,
    require_positive,
)
from delta_neutral_alpha.hl_precision import normalize_px, normalize_sz, to_decimal


# The venue's wording for an IOC that found nothing to cross. Benign and
# expected, unlike every other `error` status, so it passes as sent.
# Matching on prose is fragile (Hyper Core returns no error codes), but it
# fails in the safe direction: a reworded message raises rather than silently
# reading as "no fill".
_NO_CROSS_MESSAGE = "could not immediately match against any resting orders"

# Order type for every write here: immediate-or-cancel. Hyper Core has no
# fill-or-kill, and nothing rests, so there is no open-order state to track.
_IOC: OrderType = {"limit": {"tif": "Ioc"}}

# The most entries one `userFunding` response carries, measured on mainnet.
# Only the stuck-page guard relies on it: paging ends on a page with nothing
# new, never on a short one.
FUNDING_PAGE_SIZE = 500

# Long enough to cross a millisecond boundary, so a re-stamped nonce differs.
_NONCE_RETRY_PAUSE_S = 0.002

# Socket timeout for every SDK call. The SDK's default is None -- no timeout at
# all -- so a stalled POST would block the caller forever, which for a tick loop
# means no progress and no error, the one failure the convergent design cannot
# recover from by re-reading next tick.
HTTP_TIMEOUT_S = 10.0


def _to_decimal(raw: Any, field: str) -> Decimal:
    """Parse a venue number into `Decimal`.

    Via `str` so a float that slipped in keeps its printed value. A value that
    is not a finite number is a response-shape change, which we surface rather
    than coerce: `Decimal` accepts `"NaN"` and `"Infinity"` happily, and either
    would travel on as a plausible price or balance -- an infinite account value
    passes a funded check, and a NaN raises `InvalidOperation` from whatever
    compares it next, far from here."""
    try:
        value = to_decimal(raw)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise CoreVenueError(f"{field} is not a number: {raw!r}") from exc
    if not value.is_finite():
        raise CoreVenueError(f"{field} is not finite: {raw!r}")
    return value


def _check_order_response(result: Any) -> None:
    """Raise unless an `order` response is a fill or a clean no-cross. The two
    are not told apart: `CoreVenue.order` reports what was sent."""
    try:
        statuses = result["response"]["data"]["statuses"]
    except (KeyError, TypeError) as exc:
        raise CoreVenueError(f"unparseable order response: {result!r}") from exc
    if len(statuses) != 1:
        # One order per action is sent, so anything else means the response does
        # not belong to the request we think it does.
        raise CoreVenueError(f"expected one order status, got {statuses!r}")
    status = statuses[0]
    if not isinstance(status, dict):
        # Trigger orders answer with bare strings ("waitingForTrigger"); an IOC
        # never should.
        raise CoreVenueError(f"unexpected order status: {status!r}")

    if status.get("filled"):
        return

    error = status.get("error")
    if error:
        if _NO_CROSS_MESSAGE in error:
            return
        raise CoreVenueError(f"Hyper Core rejected the order: {error}")

    if status.get("resting"):
        # Unreachable while the tif stays Ioc; if it ever fires, an order is
        # sitting on the book that nothing in this service tracks or cancels.
        raise CoreVenueError(f"IOC order rested instead of crossing: {status!r}")
    raise CoreVenueError(f"unrecognized order status: {status!r}")


def _margin(position: Any) -> tuple[int, bool]:
    """The leverage of a clearinghouse position and whether it is cross margin.

    Checked whole here, so a bad venue value is a `CoreVenueError` rather than
    the `ValueError` `VenuePerpPosition` keeps for caller bugs."""
    try:
        leverage = position["leverage"]
        value, mode = leverage["value"], leverage["type"]
        require_plain_int("leverage.value", value)
    except (KeyError, TypeError, ValueError) as exc:
        raise CoreVenueError(f"unparseable leverage in {position!r}") from exc
    if value < 1:
        raise CoreVenueError(f"leverage.value below 1 in {position!r}")
    if mode not in ("cross", "isolated"):
        raise CoreVenueError(f"unknown margin mode {mode!r} in {position!r}")
    return value, mode == "cross"


def _funding_entry(raw: Any) -> FundingEntry:
    """Parse one `userFunding` record, raising on anything but a funding delta."""
    try:
        delta = raw["delta"]
        if delta["type"] != "funding":
            raise CoreVenueError(f"not a funding record: {raw!r}")
        require_plain_int("time", raw["time"])
        return FundingEntry(
            time_ms=raw["time"],
            coin=str(delta["coin"]),
            usdc=_to_decimal(delta["usdc"], "usdc"),
            szi=_to_decimal(delta["szi"], "szi"),
            funding_rate=_to_decimal(delta["fundingRate"], "fundingRate"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CoreVenueError(f"unparseable funding record: {raw!r}") from exc


def _require_agent_of(info: Info, signer: str, master: str) -> None:
    """Assert the venue itself says `signer` is an approved agent of `master`.

    Without this the pairing is never checked against anything: the master is a
    string the caller supplies and `account_address` echoes it back, so a
    comparison of the two only catches a typo between two config fields. A key
    approved by a *different* master passes that comparison, and then reads name
    the master we asked for while every signed write lands on the one the key
    belongs to -- so the leg sees a flat account, sells the gap, and sells it
    again next tick. `max_step_usd` bounds a tick, not the sum.

    Fails closed, and names what it did find: an agent list that does not
    contain the signer is the same symptom as an expired key or the wrong
    network ("does not exist"), and the difference is only visible here."""
    try:
        agents = info.extra_agents(master)
    except (ClientError, ServerError, OSError) as exc:
        raise CoreVenueError(
            f"could not read the agent list for {master}: {exc!r}"
        ) from exc
    if not isinstance(agents, list):
        raise CoreVenueError(f"extraAgents for {master} is not a list: {agents!r}")
    for agent in agents:
        if (
            isinstance(agent, dict)
            and str(agent.get("address", "")).lower() == signer.lower()
        ):
            return
    known = ", ".join(
        f"{a.get('name') or '<unnamed>'}={a.get('address')} (valid until {a.get('validUntil')})"
        for a in agents
        if isinstance(a, dict)
    )
    raise CoreVenueError(
        f"{signer} is not an approved agent of {master}; writes would act on a "
        f"different account than reads. Approved agents: {known or '(none)'}"
    )


class CoreVenueHL:
    """`CoreVenue` over the official Hyperliquid SDK -- `Info` for reads,
    `Exchange` for writes.

    Reads take an explicit `address`; writes take none -- the account they act
    on is fixed at construction by the signing key. The two are normally
    *different accounts*: the signer is an agent (API) wallet, the address is
    the master account it acts for. A read issued against an agent address comes
    back as an empty state rather than an error, so confusing the two yields
    plausible zeros, not a failure -- `require_funded` turns that into a clear
    failure before anything is signed."""

    def __init__(self, info: Info, exchange: Exchange) -> None:
        """Takes both SDK clients so a test can pass canned ones;
        `from_account` is the constructor production uses."""
        self._info = info
        self._exchange = exchange

    @classmethod
    def from_account(
        cls,
        config: NetworkConfig,
        wallet: LocalAccount,
        account_address: str | None = None,
        timeout: float = HTTP_TIMEOUT_S,
    ) -> CoreVenueHL:
        """`wallet` is the agent (API) wallet, as `Account.from_key` returns it;
        `account_address` is the master it signs for, which the SDK needs for
        its own state lookups.

        It takes the account rather than the key string so the raw key never
        enters this frame: construction spans two network round trips, and a
        traceback captured with locals would print a key held here verbatim. A
        `LocalAccount` still holds the key, but it has no `__repr__` that shows
        it, so the exposure ends at the caller's own line.

        Construction is network-bound: each client loads the asset metadata
        (coin -> asset index, `szDecimals`) once and caches it for its lifetime,
        so an asset listed afterwards needs a fresh instance. The metadata is
        per network -- indices on testnet are not mainnet's, which is why
        nothing here hardcodes one."""
        info = Info(config.api_url, skip_ws=True, timeout=timeout)
        # Exchange derives its `source` flag from base_url, so NetworkConfig's
        # is_mainnet/api_url pairing is what keeps signing on the right network.
        exchange = Exchange(
            wallet, config.api_url, account_address=account_address, timeout=timeout
        )
        if account_address is not None:
            _require_agent_of(info, wallet.address, account_address)
        return cls(info, exchange)

    @property
    def account_address(self) -> str:
        """The account the writes act on: the master the agent signs for, or
        the signer itself when `from_account` was given no separate master."""
        return self._exchange.account_address or self._exchange.wallet.address

    @property
    def signer_address(self) -> str:
        """The address writes are signed by -- the agent wallet, not the master.
        Assert it against the agent you approved before trading: a wrong key, a
        wrong network and an expired agent all report "does not exist"."""
        return self._exchange.wallet.address

    # reads

    @staticmethod
    def _read_wrapped(read: Callable[[], Any], what: str) -> Any:
        """Run one info read, translating the SDK's exceptions into the
        protocol's own.

        Everything maps to plain `CoreVenueError`, with no uncertain variant:
        a read changes nothing at the venue, so the only outcomes are "we
        learned the state" and "we did not", and the next tick asks again. The
        `OSError` catch is `requests`' exception hierarchy, as in
        `_send_wrapped`."""
        try:
            return read()
        except (ClientError, ServerError, OSError) as exc:
            raise CoreVenueError(f"Hyper Core read failed ({what}): {exc!r}") from exc
        except Exception as exc:
            # The SDK's own error handling can raise before its typed errors do:
            # `_handle_exception` indexes `err["code"]` on a parsed 4xx body, so
            # a body without that key raises KeyError (a JSON scalar,
            # AttributeError). Uncaught, those escape the protocol's error type
            # and kill a tick that catches only CoreVenueError.
            raise CoreVenueError(f"Hyper Core read failed ({what}): {exc!r}") from exc

    def _user_state(self, address: str) -> dict[str, Any]:
        state = self._read_wrapped(
            lambda: self._info.user_state(address), f"user_state({address})"
        )
        if not isinstance(state, dict):
            raise CoreVenueError(f"user_state({address}) returned {state!r}")
        return state

    def account_value(self, address: str) -> Decimal:
        """USD equity (collateral plus unrealized PnL). An address with no Core
        account reads as 0 rather than raising -- Core has nothing to say about
        an account that was never funded."""
        state = self._user_state(address)
        try:
            raw = state["marginSummary"]["accountValue"]
        except (KeyError, TypeError) as exc:
            raise CoreVenueError(f"no marginSummary.accountValue in {state!r}") from exc
        return _to_decimal(raw, "accountValue")

    def venue_position(self, address: str, coin: str) -> VenuePerpPosition | None:
        """The venue-merged `coin` position, or None when flat in it."""
        state = self._user_state(address)
        for entry in state.get("assetPositions", []):
            position = entry.get("position", {})
            if position.get("coin") != coin:
                continue
            szi = _to_decimal(position.get("szi"), "szi")
            if szi == 0:
                # Core reports a closed position as a zero row for a while; that
                # is flat, and flat is None (see VenuePerpPosition).
                return None
            liquidation_px = position.get("liquidationPx")
            leverage, is_cross = _margin(position)
            return VenuePerpPosition(
                coin=coin,
                szi=szi,
                entry_px=_to_decimal(position.get("entryPx"), "entryPx"),
                margin_used=_to_decimal(position.get("marginUsed"), "marginUsed"),
                position_value=_to_decimal(
                    position.get("positionValue"), "positionValue"
                ),
                liquidation_px=(
                    None
                    if liquidation_px is None
                    else _to_decimal(liquidation_px, "liquidationPx")
                ),
                leverage=leverage,
                is_cross=is_cross,
            )
        return None

    def mark_px(self, coin: str) -> Decimal:
        """`markPx` for `coin`, from the asset contexts (`metaAndAssetCtxs`).

        The contexts are a list parallel to the `universe` returned with them;
        the coin is found by name in that universe, so the read pairs a price
        with its coin from one response and needs nothing cached."""
        response = self._read_wrapped(
            lambda: self._info.meta_and_asset_ctxs(), "meta_and_asset_ctxs"
        )
        try:
            meta, ctxs = response
            names = [asset["name"] for asset in meta["universe"]]
            if coin not in names:
                raise CoreVenueError(f"no mark price for {coin}")
            raw = ctxs[names.index(coin)]["markPx"]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            # The type and the error, not the response: that is the whole
            # universe, logged every tick while it stays malformed.
            raise CoreVenueError(
                f"malformed meta_and_asset_ctxs ({type(response).__name__}): {exc!r}"
            ) from exc
        return _to_decimal(raw, f"markPx({coin})")

    def sz_decimals(self, coin: str) -> int:
        """`szDecimals` from the metadata cached at construction."""
        try:
            return self._info.asset_to_sz_decimals[self._info.name_to_asset(coin)]
        except KeyError as exc:
            raise CoreVenueError(f"unknown coin {coin!r}") from exc

    def funding_since(self, address: str, since_ms: int) -> list[FundingEntry]:
        """Every funding payment to `address` from `since_ms` on, in time order.

        Paged, since the venue caps a response. Each page after the first
        starts *at* the previous page's latest timestamp, not after it:
        payments on several coins share one timestamp, and a page can end
        inside such a group. The overlap is dropped by `(time, coin)`, which is
        unique -- one payment per coin per funding event.

        The ledger ends at the first page with nothing new, not at a page
        shorter than the cap: a cap that shrinks, or a response trimmed under
        load, would otherwise end it early and return a total that is short
        without any error. The price is one extra request per call."""
        entries: list[FundingEntry] = []
        seen: set[tuple[int, str]] = set()
        start = since_ms
        while True:
            page = self._read_wrapped(
                lambda: self._info.user_funding_history(address, start),
                f"user_funding_history({address}, {start})",
            )
            if not isinstance(page, list):
                raise CoreVenueError(
                    f"user_funding_history({address}, {start}) returned {page!r}"
                )
            parsed = [_funding_entry(raw) for raw in page]
            early = [e for e in parsed if e.time_ms < start]
            if early:
                raise CoreVenueError(
                    f"user_funding_history({address}, {start}) returned a "
                    f"payment from before its start: {early[0]!r}"
                )
            fresh: list[FundingEntry] = []
            for entry in parsed:
                if (entry.time_ms, entry.coin) not in seen:
                    seen.add((entry.time_ms, entry.coin))
                    fresh.append(entry)
            if not fresh:
                if len(page) >= FUNDING_PAGE_SIZE:
                    # A full page of one timestamp already seen: starting at
                    # it again would return the same page forever.
                    raise CoreVenueError(
                        f"user_funding_history({address}) returned a full page "
                        f"at {start} with nothing new; cannot page past it"
                    )
                return sorted(entries, key=lambda e: e.time_ms)
            entries.extend(fresh)
            start = max(e.time_ms for e in parsed)

    # writes

    @staticmethod
    def _send_wrapped(send: Callable[[], Any]) -> Any:
        """Run one exchange call, translating the SDK's exceptions into the
        protocol's own so that writes raise `CoreVenueError` and nothing else.

        The split matters more than the wrapping. A 4xx means the venue
        answered and refused, so the action did not apply; a 5xx, or a
        transport failure, leaves the outcome unknown -- the request may have
        been processed after the connection died. `requests`' exceptions are
        caught as `OSError`, which they subclass: `requests` is declared for
        the tests only, so importing it here would leave production code
        relying on the Hyperliquid SDK's transitive install."""
        try:
            return send()
        except ClientError as exc:
            raise CoreVenueError(
                f"Hyper Core refused the request (HTTP {exc.status_code}): "
                f"{exc.error_message}"
            ) from exc
        except (ServerError, OSError) as exc:
            raise CoreVenueUncertainError(
                f"Hyper Core did not report the outcome of a write: {exc!r}"
            ) from exc
        except Exception as exc:
            # Anything the SDK raises before its typed errors do -- KeyError from
            # `_handle_exception` indexing a 4xx body that lacks `code`, a bare
            # ValueError from `float_to_wire`. Uncertain rather than refused: the
            # exception came from inside the send, so whether the venue saw the
            # action is exactly what we do not know.
            raise CoreVenueUncertainError(
                f"Hyper Core write failed before the outcome was known: {exc!r}"
            ) from exc

    def _write(self, send: Callable[[], Any]) -> Any:
        """Run an exchange write, re-sending once on a nonce collision.

        The SDK stamps `int(time.time() * 1000)` as the nonce, so two writes
        within the same millisecond collide and the venue rejects the second.
        Pausing past the millisecond boundary and re-sending is the entire fix.
        This is one re-stamp, not a polling loop: nothing here waits on venue
        state, and a second collision raises like any other rejection."""
        result = self._send_wrapped(send)
        if (
            isinstance(result, dict)
            and result.get("status") != "ok"
            and "nonce" in str(result.get("response", "")).lower()
        ):
            time.sleep(_NONCE_RETRY_PAUSE_S)
            result = self._send_wrapped(send)
        return result

    @staticmethod
    def _require_ok(result: Any) -> Any:
        if not isinstance(result, dict) or result.get("status") != "ok":
            raise CoreVenueError(f"Hyper Core rejected the action: {result!r}")
        return result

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
        """Send one IOC order carrying `cloid`.

        Returns a `SentOrder` with no transaction (Core is reached off-chain),
        whether the order filled or crossed nothing; a rejection raises.

        `size` and `limit_px` must already be on the venue grid: they are
        re-rounded here and a value that *moves* raises, rather than being
        quietly floored into an order the caller did not ask for. The caller
        rounds because it is the one that must then reconcile the residual."""
        require_positive("order size", size)
        sz_decimals = self.sz_decimals(coin)
        rounded_size = normalize_sz(size, sz_decimals)
        rounded_px = normalize_px(limit_px, sz_decimals)
        if rounded_size != size:
            raise ValueError(
                f"size {size} is off the lot grid for {coin} "
                f"(szDecimals={sz_decimals}); normalize_sz gives {rounded_size}"
            )
        if rounded_px != limit_px:
            raise ValueError(
                f"limit_px {limit_px} is off the tick grid for {coin} "
                f"(szDecimals={sz_decimals}); normalize_px gives {rounded_px}"
            )
        # Built first, so an invalid cloid raises before anything is sent.
        sent = SentOrder(cloid=cloid, tx_hash=None, gas_used=None)
        result = self._write(
            # float() is safe only because the values are already quantized: the
            # SDK's float_to_wire rejects anything past 8 decimal places, and a
            # Decimal's trailing zeros would hash wrong if passed through as-is.
            lambda: self._exchange.order(
                coin,
                is_buy,
                float(rounded_size),
                float(rounded_px),
                _IOC,
                reduce_only=reduce_only,
                cloid=Cloid.from_int(cloid),
            )
        )
        self._require_ok(result)
        _check_order_response(result)
        return sent
