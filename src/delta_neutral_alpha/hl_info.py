"""Hyperliquid's info API and the read wrapper for Core.

`funding_since` pages the funding ledger, which no precompile carries;
`read_venue` turns any failure of a Core read, an info-API request or a
precompile call alike, into `CoreVenueError`. Kept apart from
`core_venue_vault.py` so that the paging rules and their tests stand alone.
This imports the Hyperliquid SDK, so only venue implementations import it.

Every failure raises `CoreVenueError`; a read changes nothing at the venue, so
none is uncertain.
"""

from __future__ import annotations

from decimal import Decimal, InvalidOperation
from typing import Any, Callable

from hyperliquid.info import Info
from hyperliquid.utils.error import ClientError, ServerError

from delta_neutral_alpha.core_venue import CoreVenueError, FundingEntry
from delta_neutral_alpha.hl_precision import to_decimal
from delta_neutral_alpha.validation import require_plain_int

# Socket timeout for every SDK call. The SDK's default is None -- no timeout at
# all -- so a stalled POST would block the caller forever, which for a tick loop
# means no progress and no error, the one failure the convergent design cannot
# recover from by re-reading next tick.
HTTP_TIMEOUT_S = 10.0

# The most entries one `userFunding` response carries, measured on mainnet.
# Only the stuck-page guard relies on it: paging ends on a page with nothing
# new, never on a short one.
FUNDING_PAGE_SIZE = 500


def venue_decimal(raw: Any, field: str) -> Decimal:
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


def read_venue(read: Callable[[], Any], what: str) -> Any:
    """Run one read of the venue -- an info-API request or a HyperEVM call to
    a Core precompile -- translating whatever it raises into the protocol's
    own exception.

    Everything maps to plain `CoreVenueError`, with no uncertain variant:
    a read changes nothing at the venue, so the only outcomes are "we
    learned the state" and "we did not", and the next tick asks again. The
    `OSError` catch is `requests`' exception hierarchy."""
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
            usdc=venue_decimal(delta["usdc"], "usdc"),
            szi=venue_decimal(delta["szi"], "szi"),
            funding_rate=venue_decimal(delta["fundingRate"], "fundingRate"),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise CoreVenueError(f"unparseable funding record: {raw!r}") from exc


def funding_since(info: Info, address: str, since_ms: int) -> list[FundingEntry]:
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
        page = read_venue(
            lambda: info.user_funding_history(address, start),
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
