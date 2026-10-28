"""`CoreVenueHL` against canned SDK clients -- response parsing and the
raise-on-rejection contract, with no Core reachable.

The fakes here answer with recorded Hyper Core payloads and nothing else: no
book, no balances, no state that changes between calls. That is deliberate --
a stateful Core fake would be a plausible-but-wrong venue, and the signing and
round-trip it would pretend to cover belong to `test_core_venue_mainnet.py`,
against the real exchange.
"""

from decimal import Decimal
from typing import Any

import pytest

import requests
from hyperliquid.utils.error import ClientError, ServerError

from delta_neutral_alpha.core_venue import (
    CoreVenue,
    CoreVenueError,
    CoreVenueUncertainError,
    SentOrder,
    cloid_hex,
    require_funded,
)
from delta_neutral_alpha.core_venue_hl import FUNDING_PAGE_SIZE, CoreVenueHL
from tests.core_stubs import STUB_CLOID, funding_entry

# The cloid every order here carries.
CLOID = STUB_CLOID

BTC_SZ_DECIMALS = 5
MASTER_ADDRESS = "0x" + "ab" * 20
SIGNER_ADDRESS = "0x" + "cd" * 20


class FakeInfo:
    """The `Info` surface the wrapper reads, plus the metadata maps the SDK
    builds at construction."""

    def __init__(
        self,
        state: Any = None,
        asset_ctxs: Any = None,
        sz_decimals: int = BTC_SZ_DECIMALS,
        raises: Exception | None = None,
        funding_pages: list[Any] | None = None,
    ) -> None:
        self._state = (
            {"marginSummary": {"accountValue": "1000.5"}} if state is None else state
        )
        self._asset_ctxs = (
            [{"universe": [{"name": "BTC"}]}, [{"markPx": "97123.5"}]]
            if asset_ctxs is None
            else asset_ctxs
        )
        self.asset_to_sz_decimals = {0: sz_decimals}
        self.user_state_calls: list[str] = []
        # raised by every read, the way a blip on the info endpoint behaves
        self._raises = raises
        # one canned `userFunding` response per call, in order; an exception
        # is raised instead of returned
        self._funding_pages = list(funding_pages or [])
        self.funding_calls: list[tuple[str, int]] = []

    def user_state(self, address: str, dex: str = "") -> Any:
        self.user_state_calls.append(address)
        if self._raises is not None:
            raise self._raises
        return self._state

    def user_funding_history(
        self, user: str, startTime: int, endTime: int | None = None
    ) -> Any:
        self.funding_calls.append((user, startTime))
        if self._raises is not None:
            raise self._raises
        if not self._funding_pages:
            raise AssertionError("more funding reads than canned pages")
        page = self._funding_pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page

    def meta_and_asset_ctxs(self) -> Any:
        if self._raises is not None:
            raise self._raises
        return self._asset_ctxs

    def name_to_asset(self, name: str) -> int:
        if name != "BTC":
            raise KeyError(name)
        return 0


class FakeWallet:
    """The one attribute the wrapper reads off the SDK's signing wallet."""

    def __init__(self, address: str) -> None:
        self.address = address


class FakeExchange:
    """Records what was sent and replays canned responses, one per call.

    A canned entry that is an exception is *raised* instead of returned, which
    is how the SDK reports an HTTP or transport failure."""

    def __init__(
        self,
        responses: list[Any],
        account_address: str | None = None,
        signer_address: str = SIGNER_ADDRESS,
    ) -> None:
        self._responses = list(responses)
        self.orders: list[tuple[Any, ...]] = []
        self.account_address = account_address
        self.wallet = FakeWallet(signer_address)

    def _next(self) -> Any:
        if not self._responses:
            raise AssertionError("more venue calls than canned responses")
        response = self._responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    def order(
        self,
        name: str,
        is_buy: bool,
        sz: float,
        limit_px: float,
        order_type: Any,
        reduce_only: bool = False,
        cloid: Any = None,
        builder: Any = None,
    ) -> Any:
        self.orders.append((name, is_buy, sz, limit_px, order_type, reduce_only, cloid))
        return self._next()


def _venue(
    responses: list[Any] | None = None,
    state: Any = None,
    asset_ctxs: Any = None,
    sz_decimals: int = BTC_SZ_DECIMALS,
    account_address: str | None = MASTER_ADDRESS,
    read_raises: Exception | None = None,
    funding_pages: list[Any] | None = None,
) -> tuple[CoreVenueHL, FakeInfo, FakeExchange]:
    info = FakeInfo(
        state=state,
        asset_ctxs=asset_ctxs,
        sz_decimals=sz_decimals,
        raises=read_raises,
        funding_pages=funding_pages,
    )
    exchange = FakeExchange(responses or [], account_address=account_address)
    # The fakes stand in for the SDK clients structurally; the wrapper only ever
    # calls the methods above.
    venue = CoreVenueHL(info, exchange)  # pyright: ignore[reportArgumentType]
    return venue, info, exchange


def _order_response(status: Any) -> dict[str, Any]:
    return {
        "status": "ok",
        "response": {"type": "order", "data": {"statuses": [status]}},
    }


def _filled(avg_px: str = "97120.0", total_sz: str = "0.001", oid: int = 77) -> Any:
    return {"filled": {"avgPx": avg_px, "totalSz": total_sz, "oid": oid}}


def test_satisfies_the_protocol() -> None:
    # The annotation below IS the test: it asserts, to the type checker, that
    # CoreVenueHL satisfies CoreVenue, so a signature drift fails `pyright`
    # rather than the first live order failing with an AttributeError. The call
    # only keeps the binding alive -- at runtime the annotation is erased and
    # CoreVenue is not runtime_checkable, so this catches drift only when the
    # type checker runs.
    venue, _, _ = _venue()
    as_core_venue: CoreVenue = venue
    assert as_core_venue.sz_decimals("BTC") == BTC_SZ_DECIMALS


def test_account_value_is_decimal() -> None:
    venue, info, _ = _venue()
    assert venue.account_value("0xmaster") == Decimal("1000.5")
    assert info.user_state_calls == ["0xmaster"]


def test_account_value_raises_on_missing_field() -> None:
    # A response-shape change must surface; a 0 here would read as "funded
    # account, no money", which is a different and much quieter kind of wrong.
    venue, _, _ = _venue(state={"assetPositions": []})
    with pytest.raises(CoreVenueError):
        venue.account_value("0xmaster")


def test_account_value_raises_on_a_non_finite_number() -> None:
    # Decimal parses "Infinity" and "NaN" without complaint, so an infinite
    # account value would pass a funded check and a NaN would blow up whatever
    # compares it next, far from the response that produced it.
    for raw in ("Infinity", "NaN"):
        venue, _, _ = _venue(state={"marginSummary": {"accountValue": raw}})
        with pytest.raises(CoreVenueError, match="not finite"):
            venue.account_value("0xmaster")


def test_require_funded_returns_the_value() -> None:
    venue, _, _ = _venue()
    assert require_funded(venue, "0xmaster") == Decimal("1000.5")


def test_require_funded_raises_on_an_empty_account() -> None:
    # What an unfunded account and a mistakenly-passed agent address both look
    # like: a well-formed state full of zeros, no error in sight.
    venue, _, _ = _venue(state={"marginSummary": {"accountValue": "0.0"}})
    with pytest.raises(CoreVenueError, match="no funded Core account"):
        require_funded(venue, "0xagent")


def test_venue_position_parses_a_short() -> None:
    venue, _, _ = _venue(
        state={
            "assetPositions": [
                {
                    "position": {
                        "coin": "BTC",
                        "szi": "-0.01",
                        "entryPx": "97000.0",
                        "marginUsed": "97.0",
                        "positionValue": "970.0",
                        "liquidationPx": "120000.0",
                        "leverage": {"type": "cross", "value": 20},
                    }
                }
            ]
        }
    )
    position = venue.venue_position("0xmaster", "BTC")
    assert position is not None
    assert position.is_short
    assert position.size_abs == Decimal("0.01")
    assert position.liquidation_px == Decimal("120000.0")
    assert position.leverage == 20
    assert position.is_cross


def test_venue_position_parses_isolated_margin() -> None:
    position = {
        "coin": "BTC",
        "szi": "-0.01",
        "entryPx": "97000.0",
        "marginUsed": "97.0",
        "positionValue": "970.0",
        "liquidationPx": None,
        "leverage": {"type": "isolated", "value": 5, "rawUsd": "1067.0"},
    }
    venue, _, _ = _venue(state={"assetPositions": [{"position": position}]})
    parsed = venue.venue_position("0xmaster", "BTC")
    assert parsed is not None
    assert not parsed.is_cross


@pytest.mark.parametrize("leverage", [{"value": 20}, {"type": "Cross", "value": 20}])
def test_venue_position_raises_on_a_bad_margin_mode(leverage: Any) -> None:
    position = {
        "coin": "BTC",
        "szi": "-0.01",
        "entryPx": "97000.0",
        "marginUsed": "97.0",
        "positionValue": "970.0",
        "liquidationPx": None,
        "leverage": leverage,
    }
    venue, _, _ = _venue(state={"assetPositions": [{"position": position}]})
    with pytest.raises(CoreVenueError, match="unparseable leverage|margin mode"):
        venue.venue_position("0xmaster", "BTC")


@pytest.mark.parametrize(
    "leverage",
    [
        None,
        {"type": "cross"},
        {"type": "cross", "value": "20"},
        {"type": "cross", "value": 20.0},
        {"type": "cross", "value": True},
        {"type": "cross", "value": 0},
    ],
)
def test_venue_position_raises_on_a_bad_leverage(leverage: Any) -> None:
    position = {
        "coin": "BTC",
        "szi": "-0.01",
        "entryPx": "97000.0",
        "marginUsed": "97.0",
        "positionValue": "970.0",
        "liquidationPx": None,
    }
    if leverage is not None:
        position["leverage"] = leverage
    venue, _, _ = _venue(state={"assetPositions": [{"position": position}]})
    with pytest.raises(CoreVenueError, match="leverage"):
        venue.venue_position("0xmaster", "BTC")


def test_venue_position_accepts_null_liquidation_px() -> None:
    venue, _, _ = _venue(
        state={
            "assetPositions": [
                {
                    "position": {
                        "coin": "BTC",
                        "szi": "-0.01",
                        "entryPx": "97000.0",
                        "marginUsed": "97.0",
                        "positionValue": "970.0",
                        "liquidationPx": None,
                        "leverage": {"type": "cross", "value": 20},
                    }
                }
            ]
        }
    )
    position = venue.venue_position("0xmaster", "BTC")
    assert position is not None
    assert position.liquidation_px is None


def test_venue_position_flat_is_none() -> None:
    zero_row = {
        "position": {
            "coin": "BTC",
            "szi": "0.0",
            "entryPx": "97000.0",
            "marginUsed": "0.0",
            "positionValue": "0.0",
            "liquidationPx": None,
        }
    }
    venue, _, _ = _venue(state={"assetPositions": [zero_row]})
    assert venue.venue_position("0xmaster", "BTC") is None

    venue, _, _ = _venue(state={"assetPositions": []})
    assert venue.venue_position("0xmaster", "BTC") is None


def test_venue_position_ignores_other_coins() -> None:
    venue, _, _ = _venue(
        state={
            "assetPositions": [
                {
                    "position": {
                        "coin": "ETH",
                        "szi": "-1.0",
                        "entryPx": "3000.0",
                        "marginUsed": "300.0",
                        "positionValue": "3000.0",
                        "liquidationPx": "4000.0",
                    }
                }
            ]
        }
    )
    assert venue.venue_position("0xmaster", "BTC") is None


def test_mark_px_and_sz_decimals() -> None:
    venue, _, _ = _venue()
    assert venue.mark_px("BTC") == Decimal("97123.5")
    assert venue.sz_decimals("BTC") == BTC_SZ_DECIMALS


def test_mark_px_finds_the_coin_by_name_in_the_universe() -> None:
    # BTC sits at index 1, so a read that ignored the name would price it off
    # ETH.
    venue, _, _ = _venue(
        asset_ctxs=[
            {"universe": [{"name": "ETH"}, {"name": "BTC"}]},
            [{"markPx": "3500.1"}, {"markPx": "97123.5"}],
        ]
    )
    assert venue.mark_px("BTC") == Decimal("97123.5")


def test_unknown_coin_raises() -> None:
    venue, _, _ = _venue()
    with pytest.raises(CoreVenueError, match="no mark price"):
        venue.mark_px("DOGE")
    with pytest.raises(CoreVenueError):
        venue.sz_decimals("DOGE")


@pytest.mark.parametrize(
    "asset_ctxs",
    [
        {"universe": [{"name": "BTC"}]},  # not the [meta, ctxs] pair
        [{"universe": [{"name": "BTC"}]}],  # ctxs missing
        [{}, [{"markPx": "97123.5"}]],  # no universe
        [{"universe": [{"name": "BTC"}]}, []],  # ctxs shorter than the universe
        [{"universe": [{"name": "BTC"}]}, [{"midPx": "97123.5"}]],  # no markPx
    ],
)
def test_malformed_asset_ctxs_raise(asset_ctxs: Any) -> None:
    venue, _, _ = _venue(asset_ctxs=asset_ctxs)
    with pytest.raises(CoreVenueError, match="malformed"):
        venue.mark_px("BTC")


# None because the SDK types markPx as optional; NaN and Infinity because
# Decimal parses them without complaint.
@pytest.mark.parametrize("raw", [None, "", "NaN", "Infinity"])
def test_a_mark_px_that_is_not_a_price_raises(raw: Any) -> None:
    venue, _, _ = _venue(
        asset_ctxs=[{"universe": [{"name": "BTC"}]}, [{"markPx": raw}]]
    )
    with pytest.raises(CoreVenueError, match="markPx"):
        venue.mark_px("BTC")


def test_order_sends_ioc_with_the_cloid() -> None:
    venue, _, exchange = _venue([_order_response(_filled())])
    sent = venue.order(
        "BTC",
        is_buy=False,
        size=Decimal("0.001"),
        limit_px=Decimal("97120"),
        reduce_only=False,
        cloid=CLOID,
    )
    # Off-chain: no transaction, and nothing about the fill.
    assert sent == SentOrder(cloid=CLOID, tx_hash=None, gas_used=None)
    name, is_buy, sz, limit_px, order_type, reduce_only, cloid = exchange.orders[0]
    assert (name, is_buy, reduce_only) == ("BTC", False, False)
    # Floats only at the wire boundary, and only for already-quantized values.
    assert (sz, limit_px) == (0.001, 97120.0)
    assert order_type == {"limit": {"tif": "Ioc"}}
    # The venue sees the cloid the caller passed, as Core writes it.
    assert str(cloid) == cloid_hex(CLOID)


def test_order_reduce_only_is_forwarded() -> None:
    venue, _, exchange = _venue([_order_response(_filled())])
    venue.order(
        "BTC",
        is_buy=True,
        size=Decimal("0.001"),
        limit_px=Decimal("97130"),
        reduce_only=True,
        cloid=CLOID,
    )
    assert exchange.orders[0][5] is True


def test_order_that_crosses_nothing_is_sent_not_raised() -> None:
    # The one benign `error` status: an IOC priced away from the book. The leg
    # re-reads and steps again next tick, so this must not raise.
    venue, _, _ = _venue(
        [
            _order_response(
                {
                    "error": "Order could not immediately match against any "
                    "resting orders. asset=0"
                }
            )
        ]
    )
    sent = venue.order(
        "BTC",
        is_buy=False,
        size=Decimal("0.001"),
        limit_px=Decimal("90000"),
        cloid=CLOID,
    )
    assert sent == SentOrder(cloid=CLOID, tx_hash=None, gas_used=None)


def test_order_rejection_raises() -> None:
    venue, _, _ = _venue([_order_response({"error": "Order has invalid price."})])
    with pytest.raises(CoreVenueError, match="invalid price"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )


def test_order_filled_without_fields_raises() -> None:
    # A fill is recognized by a non-empty `filled`; an empty one is no status
    # we know, and passing it would report an order nothing describes.
    venue, _, _ = _venue([_order_response({"filled": {}})])
    with pytest.raises(CoreVenueError, match="unrecognized"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )


def test_order_resting_raises() -> None:
    # Unreachable while the tif is Ioc -- but a resting order nothing tracks is
    # worse than a loud failure.
    venue, _, _ = _venue([_order_response({"resting": {"oid": 5}})])
    with pytest.raises(CoreVenueError):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )


def test_order_action_level_error_raises() -> None:
    venue, _, _ = _venue([{"status": "err", "response": "Insufficient margin."}])
    with pytest.raises(CoreVenueError, match="Insufficient margin"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )


def test_order_rejects_off_grid_values() -> None:
    # Loud, not floored: a silently shrunk size leaves a residual the caller
    # never hears about, and an adjusted price is an order it did not choose.
    venue, _, exchange = _venue([])
    with pytest.raises(ValueError, match="lot grid"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.0000123"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )
    with pytest.raises(ValueError, match="tick grid"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120.55"),
            cloid=CLOID,
        )
    assert exchange.orders == []


def test_order_rejects_non_positive_size() -> None:
    venue, _, exchange = _venue([])
    with pytest.raises(ValueError):
        venue.order(
            "BTC", is_buy=False, size=Decimal(0), limit_px=Decimal("97120"), cloid=CLOID
        )
    # Rejected before the wire, not by the venue.
    assert exchange.orders == []


def test_order_rejects_a_zero_cloid_before_sending() -> None:
    venue, _, exchange = _venue([])
    with pytest.raises(ValueError, match="cloid"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=0,
        )
    assert exchange.orders == []


def test_order_trailing_zeros_are_still_on_grid() -> None:
    # Decimal("0.00100") == Decimal("0.001"): the grid check compares numbers,
    # so a value carrying trailing zeros is not mistaken for an off-grid one.
    venue, _, exchange = _venue([_order_response(_filled())])
    venue.order(
        "BTC",
        is_buy=False,
        size=Decimal("0.00100"),
        limit_px=Decimal("97120.0"),
        cloid=CLOID,
    )
    assert exchange.orders[0][2] == 0.001


def test_nonce_collision_is_resent_once() -> None:
    venue, _, exchange = _venue(
        [
            {"status": "err", "response": "Invalid nonce: nonce already used"},
            _order_response(_filled()),
        ]
    )
    sent = venue.order(
        "BTC",
        is_buy=False,
        size=Decimal("0.001"),
        limit_px=Decimal("97120"),
        cloid=CLOID,
    )
    assert sent.cloid == CLOID
    assert len(exchange.orders) == 2
    # The re-send is the same order: the first was refused, so the cloid is
    # free.
    assert [str(order[6]) for order in exchange.orders] == [cloid_hex(CLOID)] * 2


def test_second_nonce_collision_raises() -> None:
    collision = {"status": "err", "response": "Invalid nonce: nonce already used"}
    venue, _, exchange = _venue([collision, collision])
    with pytest.raises(CoreVenueError, match="nonce"):
        venue.order(
            "BTC",
            is_buy=False,
            size=Decimal("0.001"),
            limit_px=Decimal("97120"),
            cloid=CLOID,
        )
    assert len(exchange.orders) == 2


# which account, and what the SDK's exceptions become


def test_account_address_is_the_master_when_one_was_given() -> None:
    # Reads take an address, writes do not: this is how a caller checks that
    # the account it reads is the account the venue trades.
    venue, _, _ = _venue()
    assert venue.account_address == MASTER_ADDRESS
    assert venue.signer_address == SIGNER_ADDRESS  # the agent, a different one


def test_account_address_falls_back_to_the_signer() -> None:
    # No separate master: the signing wallet is the account, so the two agree.
    venue, _, _ = _venue(account_address=None)
    assert venue.account_address == SIGNER_ADDRESS


def test_a_4xx_is_a_refusal_not_an_uncertain_write() -> None:
    # The venue answered, so the action did not apply; the caller may step
    # again from the same state rather than re-reading first.
    venue, _, _ = _venue([ClientError(422, 1, "bad request", None, None)])
    with pytest.raises(CoreVenueError) as caught:
        venue.order("BTC", True, Decimal("0.001"), Decimal("97120"), cloid=CLOID)
    assert not isinstance(caught.value, CoreVenueUncertainError)
    assert "422" in str(caught.value)


def test_a_5xx_is_an_uncertain_write() -> None:
    # The venue never reported an outcome, so the action may have applied.
    venue, _, _ = _venue([ServerError(503, "unavailable")])
    with pytest.raises(CoreVenueUncertainError):
        venue.order("BTC", True, Decimal("0.001"), Decimal("97120"), cloid=CLOID)


def test_a_transport_failure_is_an_uncertain_write() -> None:
    # `requests` exceptions subclass OSError, which is how the wrapper catches
    # them without depending on `requests` directly -- assert that, since the
    # whole uncertain/refused split rests on it.
    assert issubclass(requests.exceptions.RequestException, OSError)
    venue, _, _ = _venue(
        [requests.exceptions.ConnectionError("connection reset")],
        sz_decimals=BTC_SZ_DECIMALS,
    )
    with pytest.raises(CoreVenueUncertainError):
        venue.order("BTC", True, Decimal("0.001"), Decimal("97120"), cloid=CLOID)


def test_a_timeout_after_the_post_is_an_uncertain_write() -> None:
    # The canonical case: the order may be resting on the venue while we see
    # only a dead socket.
    venue, _, _ = _venue([requests.exceptions.ReadTimeout("timed out")])
    with pytest.raises(CoreVenueUncertainError):
        venue.order("BTC", False, Decimal("0.001"), Decimal("97120"), cloid=CLOID)


# reads fail as plainly as writes refuse


def test_a_read_transport_failure_is_a_plain_core_venue_error() -> None:
    # A caller that never imports the SDK must still be able to catch this;
    # before the reads were wrapped, a `requests` exception escaped the
    # protocol and killed whatever tick it happened in.
    venue, _, _ = _venue(read_raises=requests.exceptions.ConnectionError("reset"))
    with pytest.raises(CoreVenueError) as caught:
        venue.account_value(MASTER_ADDRESS)
    assert not isinstance(caught.value, CoreVenueUncertainError)


def test_a_read_5xx_is_not_uncertain() -> None:
    # The uncertain/certain split is about writes. A read changes nothing, so
    # a failed one is simply a read we do not have -- ask again next tick.
    venue, _, _ = _venue(read_raises=ServerError(503, "unavailable"))
    with pytest.raises(CoreVenueError) as caught:
        venue.mark_px("BTC")
    assert not isinstance(caught.value, CoreVenueUncertainError)


def test_a_read_4xx_is_wrapped_too() -> None:
    venue, _, _ = _venue(read_raises=ClientError(429, 1, "slow down", None, None))
    with pytest.raises(CoreVenueError, match="read failed"):
        venue.venue_position(MASTER_ADDRESS, "BTC")


# funding


def _funding(time_ms: int, usdc: str = "0.000445", coin: str = "BTC") -> Any:
    """One `userFunding` record, shaped as mainnet returns it."""
    return {
        "time": time_ms,
        "hash": "0x" + "00" * 32,
        "delta": {
            "type": "funding",
            "coin": coin,
            "usdc": usdc,
            "szi": "-0.00051",
            "fundingRate": "0.0000103496",
            "nSamples": None,
        },
    }


def test_funding_since_parses_a_page() -> None:
    # The second page is the re-read from the latest timestamp that ends it.
    first = [_funding(1_000, "0.000091"), _funding(2_000, "-0.000445")]
    venue, info, _ = _venue(funding_pages=[first, first[1:]])
    assert venue.funding_since(MASTER_ADDRESS, 500) == [
        funding_entry(1_000, "0.000091", funding_rate="0.0000103496"),
        funding_entry(2_000, "-0.000445", funding_rate="0.0000103496"),
    ]
    assert info.funding_calls == [(MASTER_ADDRESS, 500), (MASTER_ADDRESS, 2_000)]


def test_funding_since_an_empty_ledger_is_empty() -> None:
    venue, info, _ = _venue(funding_pages=[[]])
    assert venue.funding_since(MASTER_ADDRESS, 0) == []
    assert len(info.funding_calls) == 1


def test_funding_since_pages_from_the_latest_timestamp_inclusive() -> None:
    """A full page ends inside a group of payments sharing one timestamp, as
    mainnet pages do. Starting the next page after that timestamp would drop
    the rest of the group; starting at it re-reads the part already seen."""
    last = FUNDING_PAGE_SIZE - 2
    first_page = [_funding(t) for t in range(last)] + [
        _funding(last, coin="BTC"),
        _funding(last, coin="ETH"),
    ]
    second_page = [
        _funding(last, coin="BTC"),
        _funding(last, coin="ETH"),
        _funding(last, coin="SOL"),
        _funding(last + 1),
    ]
    venue, info, _ = _venue(
        funding_pages=[first_page, second_page, [_funding(last + 1)]]
    )
    entries = venue.funding_since(MASTER_ADDRESS, 0)
    assert [call[1] for call in info.funding_calls] == [0, last, last + 1]
    assert len(entries) == FUNDING_PAGE_SIZE + 2
    assert [(e.time_ms, e.coin) for e in entries[-4:]] == [
        (last, "BTC"),
        (last, "ETH"),
        (last, "SOL"),
        (last + 1, "BTC"),
    ]


def test_funding_since_reads_on_past_a_short_page() -> None:
    # A page under the cap is not taken as the end: a trimmed response would
    # otherwise return a total that is short with no error.
    venue, info, _ = _venue(
        funding_pages=[[_funding(1)], [_funding(1), _funding(2)], [_funding(2)]]
    )
    assert [e.time_ms for e in venue.funding_since(MASTER_ADDRESS, 0)] == [1, 2]
    assert [call[1] for call in info.funding_calls] == [0, 1, 2]


def test_funding_since_pages_from_the_latest_time_on_an_unordered_page() -> None:
    venue, info, _ = _venue(
        funding_pages=[[_funding(5), _funding(9), _funding(7)], [_funding(9)]]
    )
    assert [e.time_ms for e in venue.funding_since(MASTER_ADDRESS, 0)] == [5, 7, 9]
    assert [call[1] for call in info.funding_calls] == [0, 9]


def test_funding_since_drops_a_repeat_within_one_page() -> None:
    venue, _, _ = _venue(funding_pages=[[_funding(3), _funding(3)], [_funding(3)]])
    assert [e.time_ms for e in venue.funding_since(MASTER_ADDRESS, 0)] == [3]


def test_funding_since_refuses_a_full_page_it_cannot_page_past() -> None:
    # More payments at one timestamp than a page holds: re-asking from that
    # timestamp returns the same page, so looping would never end.
    stuck = [_funding(7, coin=f"C{i}") for i in range(FUNDING_PAGE_SIZE)]
    venue, _, _ = _venue(funding_pages=[stuck, stuck])
    with pytest.raises(CoreVenueError, match="cannot page past"):
        venue.funding_since(MASTER_ADDRESS, 0)


def test_funding_since_refuses_a_payment_from_before_its_start() -> None:
    # Out-of-window payments would be summed as if they belonged to it.
    venue, _, _ = _venue(funding_pages=[[_funding(499)]])
    with pytest.raises(CoreVenueError, match="before its start"):
        venue.funding_since(MASTER_ADDRESS, 500)


@pytest.mark.parametrize(
    "record",
    [
        {"time": 1, "delta": {"type": "funding", "coin": "BTC"}},
        {"time": "later", "delta": _funding(1)["delta"]},
        {"time": 1.5, "delta": _funding(1)["delta"]},
        {"time": True, "delta": _funding(1)["delta"]},
        {"time": 1, "delta": {**_funding(1)["delta"], "usdc": "NaN"}},
        {"time": 1, "delta": {**_funding(1)["delta"], "type": "deposit"}},
        "not a record",
    ],
)
def test_funding_since_raises_on_a_malformed_record(record: Any) -> None:
    venue, _, _ = _venue(funding_pages=[[record]])
    with pytest.raises(CoreVenueError):
        venue.funding_since(MASTER_ADDRESS, 0)


def test_funding_since_raises_on_a_response_that_is_not_a_list() -> None:
    venue, _, _ = _venue(funding_pages=[{"error": "nope"}])
    with pytest.raises(CoreVenueError, match="returned"):
        venue.funding_since(MASTER_ADDRESS, 0)


def test_funding_since_wraps_an_sdk_failure() -> None:
    venue, _, _ = _venue(read_raises=ServerError(503, "unavailable"))
    with pytest.raises(CoreVenueError, match="read failed"):
        venue.funding_since(MASTER_ADDRESS, 0)


def test_funding_since_returns_nothing_when_a_later_page_fails() -> None:
    # The first page alone would read as a complete, smaller total.
    venue, _, _ = _venue(funding_pages=[[_funding(1)], ServerError(503, "unavailable")])
    with pytest.raises(CoreVenueError, match="read failed"):
        venue.funding_since(MASTER_ADDRESS, 0)
