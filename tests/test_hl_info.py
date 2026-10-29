"""`hl_info.funding_since` against a canned `Info` -- paging, the overlap
between pages, and the raise-on-malformed contract, with no Core reachable."""

from typing import Any

import pytest

from hyperliquid.utils.error import ServerError

from delta_neutral_alpha.core_venue import CoreVenueError
from delta_neutral_alpha.hl_info import FUNDING_PAGE_SIZE, funding_since
from tests.core_stubs import funding_entry, funding_record

ADDRESS = "0x" + "ab" * 20


class FakeInfo:
    """The one `Info` read the pager makes: one canned `userFunding` response
    per call, in order; an exception is raised instead of returned."""

    def __init__(self, pages: list[Any]) -> None:
        self._pages = list(pages)
        self.calls: list[tuple[str, int]] = []

    def user_funding_history(
        self, user: str, startTime: int, endTime: int | None = None
    ) -> Any:
        self.calls.append((user, startTime))
        if not self._pages:
            raise AssertionError("more funding reads than canned pages")
        page = self._pages.pop(0)
        if isinstance(page, Exception):
            raise page
        return page


def _read(pages: list[Any], since_ms: int = 0) -> tuple[list[Any], FakeInfo]:
    info = FakeInfo(pages)
    # The fake stands in for `Info` structurally; the pager calls nothing else.
    entries = funding_since(info, ADDRESS, since_ms)  # pyright: ignore[reportArgumentType]
    return entries, info


def test_funding_since_parses_a_page() -> None:
    # The second page is the re-read from the latest timestamp that ends it.
    first = [funding_record(1_000, "0.000091"), funding_record(2_000, "-0.000445")]
    entries, info = _read([first, first[1:]], since_ms=500)
    assert entries == [
        funding_entry(1_000, "0.000091", funding_rate="0.0000103496"),
        funding_entry(2_000, "-0.000445", funding_rate="0.0000103496"),
    ]
    assert info.calls == [(ADDRESS, 500), (ADDRESS, 2_000)]


def test_funding_since_an_empty_ledger_is_empty() -> None:
    entries, info = _read([[]])
    assert entries == []
    assert len(info.calls) == 1


def test_funding_since_pages_from_the_latest_timestamp_inclusive() -> None:
    """A full page ends inside a group of payments sharing one timestamp, as
    mainnet pages do. Starting the next page after that timestamp would drop
    the rest of the group; starting at it re-reads the part already seen."""
    last = FUNDING_PAGE_SIZE - 2
    first_page = [funding_record(t) for t in range(last)] + [
        funding_record(last, coin="BTC"),
        funding_record(last, coin="ETH"),
    ]
    second_page = [
        funding_record(last, coin="BTC"),
        funding_record(last, coin="ETH"),
        funding_record(last, coin="SOL"),
        funding_record(last + 1),
    ]
    entries, info = _read([first_page, second_page, [funding_record(last + 1)]])
    assert [call[1] for call in info.calls] == [0, last, last + 1]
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
    entries, info = _read(
        [
            [funding_record(1)],
            [funding_record(1), funding_record(2)],
            [funding_record(2)],
        ]
    )
    assert [e.time_ms for e in entries] == [1, 2]
    assert [call[1] for call in info.calls] == [0, 1, 2]


def test_funding_since_pages_from_the_latest_time_on_an_unordered_page() -> None:
    entries, info = _read(
        [
            [funding_record(5), funding_record(9), funding_record(7)],
            [funding_record(9)],
        ]
    )
    assert [e.time_ms for e in entries] == [5, 7, 9]
    assert [call[1] for call in info.calls] == [0, 9]


def test_funding_since_drops_a_repeat_within_one_page() -> None:
    entries, _ = _read([[funding_record(3), funding_record(3)], [funding_record(3)]])
    assert [e.time_ms for e in entries] == [3]


def test_funding_since_refuses_a_full_page_it_cannot_page_past() -> None:
    # More payments at one timestamp than a page holds: re-asking from that
    # timestamp returns the same page, so looping would never end.
    stuck = [funding_record(7, coin=f"C{i}") for i in range(FUNDING_PAGE_SIZE)]
    with pytest.raises(CoreVenueError, match="cannot page past"):
        _read([stuck, stuck])


def test_funding_since_refuses_a_payment_from_before_its_start() -> None:
    # Out-of-window payments would be summed as if they belonged to it.
    with pytest.raises(CoreVenueError, match="before its start"):
        _read([[funding_record(499)]], since_ms=500)


@pytest.mark.parametrize(
    "record",
    [
        {"time": 1, "delta": {"type": "funding", "coin": "BTC"}},
        {"time": "later", "delta": funding_record(1)["delta"]},
        {"time": 1.5, "delta": funding_record(1)["delta"]},
        {"time": True, "delta": funding_record(1)["delta"]},
        {"time": 1, "delta": {**funding_record(1)["delta"], "usdc": "NaN"}},
        {"time": 1, "delta": {**funding_record(1)["delta"], "type": "deposit"}},
        "not a record",
    ],
)
def test_funding_since_raises_on_a_malformed_record(record: Any) -> None:
    with pytest.raises(CoreVenueError):
        _read([[record]])


def test_funding_since_raises_on_a_response_that_is_not_a_list() -> None:
    with pytest.raises(CoreVenueError, match="returned"):
        _read([{"error": "nope"}])


def test_funding_since_wraps_an_sdk_failure() -> None:
    with pytest.raises(CoreVenueError, match="read failed"):
        _read([ServerError(503, "unavailable")])


def test_funding_since_raises_when_a_later_page_fails() -> None:
    # The first page alone would read as a complete, smaller total.
    with pytest.raises(CoreVenueError, match="read failed"):
        _read([[funding_record(1)], ServerError(503, "unavailable")])
