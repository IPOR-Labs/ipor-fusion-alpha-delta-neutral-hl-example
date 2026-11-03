"""Structured logging: `configure()` once per entry point, `get_logger()` everywhere.

One JSON object per line on stderr: `ts` (RFC 3339 UTC), `level`
(lowercase), `logger`, `msg` (a constant event string),
`exception` (the whole traceback), context as flat top-level keys -- or a
console rendering for a person at a terminal. Library loggers go through the
same chain via the stdlib bridge.

Every value of every line is redacted last (see `redact`), so no call site has
to remember it: the fields before rendering, and the rendered line once more,
which also covers values that are not strings.

Nothing here is specific to one service: the format, the level, the tags on
every line (service, env, git_sha), the secret variable names and the loggers
to quiet are parameters of `configure`, parsed by the caller. The environment
is read here only for the secrets' values (see `_needles`).
"""

from __future__ import annotations

import logging
import os
import re
import sys
from collections.abc import Iterable
from datetime import UTC, datetime
from decimal import Decimal
from fractions import Fraction
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import structlog
from structlog.typing import EventDict, FilteringBoundLogger, Processor

LEVELS = ("debug", "info", "warning", "error", "critical")


def get_logger(name: str) -> FilteringBoundLogger:
    return structlog.get_logger(name)


def units_to_str(raw: int, decimals: int) -> str:
    """An on-chain amount as the logs carry it: a decimal string at the token's
    full precision, the unit named by the key (`value_usdc`)."""
    return decimal_to_str(Decimal(raw).scaleb(-decimals))


def decimal_to_str(value: Decimal) -> str:
    """A `Decimal` amount as the logs carry it: exact, at the precision it
    carries (`Decimal("1.50000000")` keeps its zeros), never in exponent
    notation."""
    return f"{value:f}"


def usd_to_str(value: Fraction | Decimal) -> str:
    """A USD figure as the logs carry it: a decimal string to the cent."""
    # Exact, unlike `float`: half to even on the true value.
    return f"{Fraction(value):.2f}"


def utc_time(seconds: int) -> str:
    """Epoch seconds as RFC 3339 UTC, to the second."""
    return datetime.fromtimestamp(seconds, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def configure(
    *,
    service: str,
    env: str = "dev",
    git_sha: str | None = None,
    json_logs: bool | None = None,
    level: str = "info",
    secret_names: Iterable[str] = (),
    quiet_loggers: Iterable[str] = (),
) -> None:
    """Configure structlog and the stdlib bridge.

    `service`, `env` and `git_sha` (when not None) tag every line. `json_logs`
    None picks JSON unless stderr is a terminal. `level` is one of `LEVELS`.
    `secret_names` are env variables masked whatever their name;
    `quiet_loggers` never log below WARNING. An uncaught exception is logged
    too."""
    if json_logs is None:
        json_logs = not sys.stderr.isatty()
    log_level = logging.getLevelNamesMapping()[level.upper()]
    _set_redaction(secret_names)

    service_fields = {"service": service, "env": env}
    if git_sha is not None:
        service_fields["git_sha"] = git_sha

    def add_service_fields(
        _logger: Any, _method: str, event_dict: EventDict
    ) -> EventDict:
        for key, value in service_fields.items():
            event_dict.setdefault(key, value)
        return event_dict

    shared_processors: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_logger_name,
        structlog.stdlib.add_log_level,
        structlog.processors.TimeStamper(fmt="iso", utc=True, key="ts"),
        add_service_fields,
        structlog.processors.StackInfoRenderer(),
        structlog.processors.format_exc_info,
        structlog.processors.UnicodeDecoder(),
    ]
    if json_logs:
        renderer: Processor = structlog.processors.JSONRenderer()
        shared_processors.append(structlog.processors.EventRenamer("msg"))
    else:
        renderer = structlog.dev.ConsoleRenderer(colors=sys.stderr.isatty())
    shared_processors.append(_redact_secrets)

    structlog.configure(
        processors=shared_processors
        + [structlog.stdlib.ProcessorFormatter.wrap_for_formatter],
        wrapper_class=structlog.make_filtering_bound_logger(log_level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        # Off so that `structlog.testing.capture_logs` also reaches loggers
        # created at import time.
        cache_logger_on_first_use=False,
    )

    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=shared_processors,
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            renderer,
            _redact_rendered,
        ],
    )
    handler = logging.StreamHandler(sys.stderr)
    handler.setFormatter(formatter)

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(log_level)

    for name in quiet_loggers:
        logging.getLogger(name).setLevel(max(logging.WARNING, log_level))

    sys.excepthook = _log_uncaught


def _log_uncaught(
    exc_type: type[BaseException],
    exc: BaseException,
    traceback: TracebackType | None,
) -> None:
    """A crash through the same chain as every other line: as one JSON line,
    and redacted -- Python's default hook prints neither."""
    if issubclass(exc_type, KeyboardInterrupt):
        sys.__excepthook__(exc_type, exc, traceback)
        return
    get_logger("uncaught").critical(
        "uncaught exception", exc_info=(exc_type, exc, traceback)
    )


def _redact_secrets(_logger: Any, _method: str, event_dict: EventDict) -> EventDict:
    """Mask secret material in every value of every log line.

    Placed last in the shared chain, so it also covers rendered tracebacks and
    any field a future call site adds. A per-call-site redaction would have to
    be repeated and would be forgotten.
    """
    return redact_value(event_dict)


# `rendered` is the renderer's string; typed `Any` to fit `Processor`, which
# declares every processor's input as an event dict.
def _redact_rendered(_logger: Any, _method: str, rendered: Any) -> str:
    """The rendered line once more, for what `_redact_secrets` cannot see: a
    value that is not a string (an exception, a dataclass) is rendered by its
    `repr`, after the fields were redacted.

    Not a replacement for the field pass: JSON escapes a traceback's newlines
    as `\\n`, which the URL shape then runs into."""
    return redact(rendered)


# --- Redaction ----------------------------------------------------------------
#
# Mask secret material before it reaches the logs. Two layers, both pure
# string work:
#
# 1. Value-based -- every environment variable whose *name* looks sensitive
#    (`*_TOKEN`, `*_PROVIDER_URL`, `DATABASE_URL`, ...) or is listed in
#    `configure`'s `secret_names` contributes its value as a literal needle.
# 2. Shape-based -- prefixed token shapes, long opaque URL path/query segments
#    and urllib3's path-only URL, for secrets the process does not hold in its
#    own env.
#
# Deliberately NOT redacted by shape: bare `0x` + 64 hex. That shape is an EVM
# private key *and* a transaction hash, and logs quote transaction hashes
# constantly. A private key the process holds is masked by the value layer, as
# long as its variable is named sensitive or listed in `secret_names` -- in any
# case, with or without its `0x`, and as `bytes`.
#
# URL-shaped secrets keep scheme and host and lose the rest.

MASK = "[redacted]"

# An env var whose name matches contributes its value as a literal needle.
_SENSITIVE_NAME = re.compile(
    r"TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|PRIVATE_KEY|API_?KEY|PROVIDER_URLS?|DATABASE_URL|DSN",
    re.IGNORECASE,
)

# Values shorter than this cannot be a secret worth masking, and masking them would
# shred unrelated text ("1", "true", a bare port).
_MIN_SECRET_LEN = 8

_URL_SCHEME = re.compile(r"^[a-z][a-z0-9+.\-]*://", re.IGNORECASE)
_HEX_VALUE = re.compile(r"^(?:0[xX])?(?P<body>[0-9a-fA-F]+)$")

# urllib3 writes a URL's path alone, as `url: /v2/<key>` -- no scheme, so the
# URL shape below never sees it. An opening quote (`url: '/v2/<key>'`, `\"`
# in JSON, more backslashes in a nested repr) is captured as `quote`, for the
# replacement to keep. Bounded, as the rendered line is redacted too: the
# path ends at a quote or a bracket, and at a backslash or an escape character
# as `_URL_CHAR` does (`\"` in JSON, colors on the console); the mask itself
# is the first alternative, so a second pass leaves it alone.
URLLIB3_URL_PATH = re.compile(
    rf"\burl: (?P<quote>\\*[\"']|)(?:{re.escape(MASK)}|[^\s\"'()\[\]\\\x1b]+)"
)

# Prefixed shapes: zero false positives, so they can be masked outright.
_TOKEN_SHAPES = re.compile(
    r"""(
        sk-ant-[A-Za-z0-9_-]{16,}
      | xox[abposr]-[A-Za-z0-9-]{10,}
      | tskey-[A-Za-z0-9-]{10,}
      | ghp_[A-Za-z0-9]{20,}
      | gho_[A-Za-z0-9]{20,}
      | github_pat_[A-Za-z0-9_]{20,}
      | eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}
    )""",
    re.VERBOSE,
)

# `scheme://user:pass@host` -- the password half of any DSN.
_URL_USERINFO = re.compile(
    r"(?P<scheme>[a-z][a-z0-9+.\-]*://)(?P<user>[^:/@\s]+):[^@/\s]+@", re.IGNORECASE
)

# Long opaque path/query segments, looked for inside a URL only -- the same
# pattern loose in the text would shred file paths and class names. ws(s) too:
# a Chainstack endpoint is a wss:// URL with the key as its path. A URL ends at
# a backslash or an escape character as well: the rendered line has `\"` from
# JSON and ANSI colors from the console, and either glued to a key would hide
# it. An IPv6 host is taken whole, brackets included.
_URL_CHAR = r"[^\s'\"<>(),;\]\\\x1b]"
_HTTP_URL = re.compile(
    rf"(?:https?|wss?)://(?:\[[0-9A-Fa-f:.]+\]{_URL_CHAR}*|{_URL_CHAR}+)"
)
_URL_SEGMENT = re.compile(r"(?P<sep>[/=])(?P<segment>[A-Za-z0-9_-]{20,})(?=[/?&#]|$)")
_HEX_ONLY = re.compile(r"^[0-9a-fA-F]+$")
# 0x + hex: a transaction, block hash or address -- what an explorer link is for.
_ONCHAIN_ID = re.compile(r"^0x[0-9a-fA-F]+$")
# The path word before a bare hex segment that makes it an identifier: a commit
# SHA after `commit`, a hash after `tx`. Anywhere else a bare hex segment is a
# key -- Infura's /v3/<32 hex>, Ankr's /eth/<64 hex>, Chainstack's /<32 hex>.
_ID_CONTEXT = frozenset(
    {
        "commit",
        "commits",
        "tree",
        "blob",
        "compare",
        "tx",
        "txs",
        "address",
        "block",
        "blocks",
        # No "token", unlike the analyzer's original: a token *address* is 0x
        # hex, kept anyway, so the word would only keep bare hex after
        # `/token/` -- the shape of an auth token in a URL path.
    }
)
_CODE_HOSTS = ("github.com", "gitlab.com", "bitbucket.org", "githubusercontent.com")

_secret_names: frozenset[str] = frozenset()
_cached_needles: list[tuple[re.Pattern[str], str]] | None = None


def _set_redaction(secret_names: Iterable[str]) -> None:
    global _secret_names
    _secret_names = frozenset(secret_names)
    reset_env_cache()


def _url_mask(value: str, name: str) -> str:
    """Keep scheme and host, drop everything that can carry the key."""
    try:
        parts = urlsplit(value)
        port = f":{parts.port}" if parts.port else ""
    except ValueError:  # a malformed host or port: keep nothing
        return _mask_for(name)
    if not parts.scheme or not parts.netloc:
        return _mask_for(name)
    host = parts.hostname or ""
    return f"{parts.scheme}://{host}{port}/{_mask_for(name)}"


def _mask_for(name: str) -> str:
    """Name the variable in the mask: the name is not secret and it is what an
    operator needs to see to know which value has to be rotated."""
    return f"[redacted:{name}]" if name else MASK


def _has_nothing_to_mask(url: str) -> bool:
    """Scheme, host and port alone: nothing there carries a key, and the mask
    of such a URL would contain the URL, so every pass would mask it again."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.path in ("", "/") and not (
        parts.query or parts.fragment or parts.username or parts.password
    )


def _bytes_needles(hex_body: str) -> list[re.Pattern[str]]:
    """A hex key held as `bytes`, as `LocalAccount` holds it: its repr, nested
    in a value, escaped to any depth (JSON, a repr of a repr); and, as a field
    of its own, what `UnicodeDecoder` makes of it (only the bytes that are
    not UTF-8 are replaced)."""
    if len(hex_body) % 2:
        return []
    raw = bytes.fromhex(hex_body)
    needles = [re.compile(_escaped_to_any_depth(repr(raw)))]
    decoded = raw.decode("utf-8", "replace")
    if len(decoded) >= _MIN_SECRET_LEN:
        needles.append(re.compile(re.escape(decoded)))
    return needles


def _escaped_to_any_depth(text: str) -> str:
    """A pattern for `text` whose backslashes and quotes may each carry any
    number of backslashes, as every level of repr or JSON adds them."""
    return "".join(
        r"\\+" if char == "\\" else r"\\*[\"']" if char in "'\"" else re.escape(char)
        for char in text
    )


def _needles() -> list[tuple[re.Pattern[str], str]]:
    """(needle, replacement) pairs from the environment, longest value first so
    a shorter value that is a substring of a longer one cannot shadow it.

    A hex value matches in any case and without its `0x`: a key comes back
    from `HexBytes.hex()` bare, and checksummed or not. It matches as `bytes`
    too (see `_bytes_needles`).

    Read once, at the first redaction: the environment must be complete (a
    `.env` loaded) before the first log line."""
    global _cached_needles
    if _cached_needles is None:
        pairs: dict[str, tuple[re.Pattern[str], str]] = {}
        for name, raw in os.environ.items():
            if name not in _secret_names and not _SENSITIVE_NAME.search(name):
                continue
            # `*_PROVIDER_URLS` holds a comma-separated list; each entry is a
            # secret. Any other value is one secret, spaces or commas included.
            if name.upper().endswith("_URLS"):
                values = re.split(r"[,\s]+", raw.strip())
            else:
                values = [raw.strip()]
            for value in values:
                hex_value = _HEX_VALUE.match(value)
                secret = hex_value.group("body") if hex_value else value
                if len(secret) < _MIN_SECRET_LEN:
                    continue
                if _URL_SCHEME.match(value):
                    if _has_nothing_to_mask(value):
                        continue
                    needle = re.compile(re.escape(value))
                    pairs[value] = (needle, _url_mask(value, name))
                elif hex_value:
                    needle = re.compile(re.escape(secret), re.IGNORECASE)
                    pairs[secret] = (needle, _mask_for(name))
                    for bytes_needle in _bytes_needles(secret):
                        pairs[bytes_needle.pattern] = (bytes_needle, _mask_for(name))
                else:
                    pairs[value] = (re.compile(re.escape(value)), _mask_for(name))
        _cached_needles = [
            pairs[value] for value in sorted(pairs, key=len, reverse=True)
        ]
    return _cached_needles


def reset_env_cache() -> None:
    """Re-read the environment on the next redact() call. For tests."""
    global _cached_needles
    _cached_needles = None


def _mask_url_segments(match: re.Match[str]) -> str:
    """Mask the opaque segments of one URL, and keep the identifiers.

    Kept: on-chain identifiers (0x + hex) -- transaction, block and address
    links -- and bare hex that is named by its path or sits on a code host,
    which is a commit SHA. Masked: every other opaque segment, bare hex
    included, because that is the shape of an Infura, Ankr, Chainstack or
    QuickNode key.
    """
    whole = match.group(0)
    # Sentence punctuation after a URL is not part of it; left on, it hides a
    # final key segment from `_URL_SEGMENT`'s lookahead.
    url = whole.rstrip(".,:;!?")
    try:
        host = (urlsplit(url).hostname or "").lower()
    except ValueError:  # a malformed host: not a code host, nothing kept for it
        host = ""
    code_host = any(host == h or host.endswith("." + h) for h in _CODE_HOSTS)

    def one(segment: re.Match[str]) -> str:
        value = segment.group("segment")
        if _ONCHAIN_ID.match(value):
            return segment.group(0)
        if _HEX_ONLY.match(value):
            before = url[: segment.start()].rstrip("/").rsplit("/", 1)[-1].lower()
            if code_host or before in _ID_CONTEXT:
                return segment.group(0)
            return f"{segment.group('sep')}{MASK}"
        if not (re.search(r"\d", value) and re.search(r"[A-Za-z]", value)):
            return segment.group(0)
        return f"{segment.group('sep')}{MASK}"

    return _URL_SEGMENT.sub(one, url) + whole[len(url) :]


def redact(text: str) -> str:
    """Return `text` with known secret values and secret-shaped substrings masked.

    Idempotent: applying it to already-redacted text changes nothing. Never
    raises: a redaction that raised would crash the logging call's caller, or,
    on the stdlib path, have the record's raw arguments printed instead. Text
    it cannot handle comes back as `MASK` whole.
    """
    if not text:
        return text
    try:
        return _redact(text)
    except Exception:
        return MASK


def _redact(text: str) -> str:
    for needle, replacement in _needles():
        text = needle.sub(lambda _match: replacement, text)
    text = URLLIB3_URL_PATH.sub(rf"url: \g<quote>{MASK}", text)
    text = _TOKEN_SHAPES.sub(MASK, text)
    # Segments before userinfo: the userinfo mask's `[` would end the URL shape
    # early and hide a key in the path after it.
    text = _HTTP_URL.sub(_mask_url_segments, text)
    return _URL_USERINFO.sub(rf"\g<scheme>\g<user>:{MASK}@", text)


def redact_value(value: Any, *, _depth: int = 0) -> Any:
    """redact() applied to every string inside a log event, however nested."""
    if _depth > 6:
        return value
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {
            key: redact_value(item, _depth=_depth + 1) for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        rebuilt = [redact_value(item, _depth=_depth + 1) for item in value]
        # A plain tuple even for a namedtuple, whose constructor takes fields.
        return tuple(rebuilt) if isinstance(value, tuple) else rebuilt
    return value
