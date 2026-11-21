"""The log pipeline end to end: what reaches stderr, as JSON or for a console."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from collections import namedtuple
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from decimal import Decimal
from fractions import Fraction
from typing import Any

import pytest
import structlog

from delta_neutral_alpha import logging_config
from delta_neutral_alpha.config import (
    LOG_QUIET_LOGGERS,
    LOG_SERVICE_NAME,
    SECRET_VARS,
    apply_log_settings,
    load_log_settings,
)
from delta_neutral_alpha.logging_config import redact, redact_value

# Shaped like the real ones, so only the value layer can catch them: a key in
# a 0x+64-hex shape that the shape layer keeps (it is a tx hash's shape too),
# and an RPC key too short to look opaque.
SIGNER_KEY = "0x" + "c0" * 32
# A keyed RPC URL, as a provider hands one out.
PROVIDER_URL = "https://rpc.example/v2/s3cr3t"
TX_HASH = "0x" + "ab" * 32

ReadLogs = Callable[[], list[dict[str, Any]]]


@pytest.fixture(autouse=True)
def restore_logging() -> Iterator[None]:
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    sys.excepthook = sys.__excepthook__
    structlog.reset_defaults()
    root.handlers[:] = handlers
    root.setLevel(level)
    for name in LOG_QUIET_LOGGERS:
        logging.getLogger(name).setLevel(logging.NOTSET)
    logging_config.reset_env_cache()


def configure(json_logs: bool | None, level: str = "info") -> None:
    """As `main.py` configures it, from this process's environment."""
    settings = load_log_settings(os.environ)
    apply_log_settings(replace(settings, json_logs=json_logs, level=level))


@pytest.fixture
def bare_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """No environment at all, so no needle comes from the host's shell."""
    for name in list(os.environ):
        monkeypatch.delenv(name)
    logging_config.reset_env_cache()


@pytest.fixture
def secrets_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A secret of each kind in the environment, and known service tags."""
    monkeypatch.setenv("PRIVATE_KEY", SIGNER_KEY)
    monkeypatch.setenv("PROVIDER_URL", PROVIDER_URL)
    monkeypatch.setenv("DEPLOY_ENV", "test")
    monkeypatch.delenv("SERVICE_NAME", raising=False)
    monkeypatch.delenv("GIT_SHA", raising=False)


@pytest.fixture
def read_json_logs(secrets_env: None, capsys: pytest.CaptureFixture[str]) -> ReadLogs:
    """The JSON lines written so far. The test configures logging itself: a
    handler made here would bind the setup phase's stderr, not the one
    `capsys` reads in the test."""

    def read() -> list[dict[str, Any]]:
        return [json.loads(line) for line in capsys.readouterr().err.splitlines()]

    return read


def test_a_line_carries_the_standard_keys(read_json_logs: ReadLogs) -> None:
    configure(json_logs=True)
    logging_config.get_logger("AlphaBot").info("tick", nonce=7)
    [line] = read_json_logs()
    assert line["msg"] == "tick"
    assert line["level"] == "info"
    assert line["logger"] == "AlphaBot"
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(\.\d+)?Z", line["ts"])
    assert (line["service"], line["env"], line["nonce"]) == (
        LOG_SERVICE_NAME,
        "test",
        7,
    )
    assert "git_sha" not in line
    assert "event" not in line


def test_the_service_tags_come_from_the_environment(
    read_json_logs: ReadLogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVICE_NAME", "dn-alpha")
    monkeypatch.setenv("GIT_SHA", "30b341c")
    configure(json_logs=True)
    logging_config.get_logger("x").info("hello")
    [line] = read_json_logs()
    assert (line["service"], line["git_sha"]) == ("dn-alpha", "30b341c")


def test_a_library_logger_comes_out_the_same(read_json_logs: ReadLogs) -> None:
    configure(json_logs=True)
    logging.getLogger("some.library").warning("disk %s", "full")
    [line] = read_json_logs()
    assert (line["msg"], line["level"], line["logger"]) == (
        "disk full",
        "warning",
        "some.library",
    )


def test_a_library_line_is_redacted(read_json_logs: ReadLogs) -> None:
    configure(json_logs=True)
    logging.getLogger("web3.providers").warning("POST %s failed", PROVIDER_URL)
    [line] = read_json_logs()
    assert "s3cr3t" not in line["msg"]


def test_quiet_loggers_drop_below_warning(read_json_logs: ReadLogs) -> None:
    # At DEBUG web3 logs every request's keyed URL and full response.
    configure(json_logs=True)
    logging.getLogger("web3.providers").info("request")
    logging.getLogger("urllib3").warning("retrying")
    assert [line["msg"] for line in read_json_logs()] == ["retrying"]


@pytest.mark.parametrize("name", SECRET_VARS)
def test_the_config_secrets_are_masked_by_name(
    name: str, monkeypatch: pytest.MonkeyPatch, read_json_logs: ReadLogs
) -> None:
    # Nothing catches a hex key's shape: only its variable's name does.
    key = "0x" + "d1" * 32
    monkeypatch.setenv(name, key)
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=f"reset by {PROVIDER_URL}", detail=f"key {key}"
    )
    [line] = read_json_logs()
    assert "s3cr3t" not in json.dumps(line)
    assert key not in json.dumps(line)
    assert f"[redacted:{name}]" in line["detail"]
    assert line["error"].startswith("reset by https://rpc.example/")


def test_a_tx_hash_is_kept(read_json_logs: ReadLogs) -> None:
    configure(json_logs=True)
    logging_config.get_logger("x").info("swapped", tx_hash=TX_HASH)
    assert read_json_logs()[0]["tx_hash"] == TX_HASH


def test_urllib3s_path_only_url_is_masked(read_json_logs: ReadLogs) -> None:
    # No scheme, so neither the value layer nor the URL layer sees a URL.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error="Max retries exceeded with url: /v2/anotherkey (Caused by ...)"
    )
    assert "anotherkey" not in read_json_logs()[0]["error"]


def test_a_traceback_is_one_redacted_string(read_json_logs: ReadLogs) -> None:
    configure(json_logs=True)
    try:
        raise ConnectionError(f"reset by {PROVIDER_URL}")
    except ConnectionError:
        logging_config.get_logger("x").exception("boom")
    [line] = read_json_logs()
    assert "ConnectionError" in line["exception"]
    assert "s3cr3t" not in line["exception"]


def test_a_crash_is_logged_through_the_pipeline(read_json_logs: ReadLogs) -> None:
    # A raising tick stops the process on purpose; its traceback must still be
    # one redacted line, not Python's default multi-line print.
    configure(json_logs=True)
    try:
        raise ConnectionError(f"reset by {PROVIDER_URL}")
    except ConnectionError as exc:
        sys.excepthook(type(exc), exc, exc.__traceback__)
    [line] = read_json_logs()
    assert (line["msg"], line["level"]) == ("uncaught exception", "critical")
    assert "s3cr3t" not in line["exception"]


def test_ctrl_c_is_left_to_python(capsys: pytest.CaptureFixture[str]) -> None:
    configure(json_logs=True)
    sys.excepthook(KeyboardInterrupt, KeyboardInterrupt(), None)
    err = capsys.readouterr().err
    assert "KeyboardInterrupt" in err
    assert "uncaught exception" not in err


@dataclass(frozen=True)
class Holder:
    provider_url: str


def test_a_value_that_is_not_a_string_is_redacted_too(read_json_logs: ReadLogs) -> None:
    # Both are rendered by their repr, after the field pass has run.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=ConnectionError(PROVIDER_URL), config=Holder(PROVIDER_URL)
    )
    [line] = read_json_logs()
    assert "s3cr3t" not in json.dumps(line)
    assert "ConnectionError" in line["error"]


def test_quiet_loggers_follow_a_higher_level(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure(json_logs=True, level="error")
    logging.getLogger("urllib3").warning("retrying")
    logging.getLogger("urllib3").error("gave up")
    lines = capsys.readouterr().err.splitlines()
    assert [json.loads(line)["msg"] for line in lines] == ["gave up"]


def test_the_level_filters_our_loggers(
    capsys: pytest.CaptureFixture[str],
) -> None:
    configure(json_logs=True, level="warning")
    logging_config.get_logger("x").info("hidden")
    logging_config.get_logger("x").warning("shown")
    lines = capsys.readouterr().err.splitlines()
    assert [json.loads(line)["msg"] for line in lines] == ["shown"]


def test_the_console_format_is_not_json(capsys: pytest.CaptureFixture[str]) -> None:
    configure(json_logs=False)
    logging_config.get_logger("x").info("tick", nonce=7)
    err = capsys.readouterr().err
    assert "tick" in err and "nonce=7" in err
    with pytest.raises(json.JSONDecodeError):
        json.loads(err)


def test_units_to_str_keeps_the_full_precision() -> None:
    assert logging_config.units_to_str(12_340_000, 6) == "12.340000"
    assert logging_config.units_to_str(0, 8) == "0.00000000"
    # A signed amount, such as a funding payment, keeps its sign.
    assert logging_config.units_to_str(-1_234_567, 6) == "-1.234567"


def test_decimal_to_str_keeps_the_value_s_own_precision() -> None:
    assert logging_config.decimal_to_str(Decimal("1.50000000")) == "1.50000000"
    # What a zero Core balance scales to: no exponent notation.
    assert logging_config.decimal_to_str(Decimal(0).scaleb(-8)) == "0.00000000"
    assert logging_config.decimal_to_str(Decimal("-0.0123")) == "-0.0123"


def test_usd_to_str_rounds_to_the_cent() -> None:
    assert logging_config.usd_to_str(Fraction(100_000)) == "100000.00"
    assert logging_config.usd_to_str(Fraction(1, 3)) == "0.33"
    assert logging_config.usd_to_str(Decimal("43.075")) == "43.08"
    assert logging_config.usd_to_str(Fraction(-30)) == "-30.00"
    # Negative by at most half a cent: the sign stays (half-even rounding).
    assert logging_config.usd_to_str(Fraction(-1, 1000)) == "-0.00"
    assert logging_config.usd_to_str(Fraction(-1, 200)) == "-0.00"


# --- redact(), layer by layer ----------------------------------------------

HEX32 = "0123456789abcdef" * 2
INFURA_URL = f"https://mainnet.infura.io/v3/{HEX32}"


@pytest.mark.usefixtures("bare_env")
@pytest.mark.parametrize(
    ("text", "secret"),
    [
        (INFURA_URL, HEX32),
        (f"could not reach {INFURA_URL}.", HEX32),
        (f"{INFURA_URL}: timeout", HEX32),
        (f"wss://nd-123-456.p2pify.com/{HEX32}", HEX32),
        ("https://eth.g.alchemy.com/v2/AbCdEf1234567890GhIjKl", "AbCdEf1234567890"),
        ("postgres://app:hunter2pass@db.example/x", "hunter2pass"),
        ("https://app:hunter2pass@db.example/x", "hunter2pass"),
        (f"https://app:hunter2pass@db.example/v3/{HEX32}", HEX32),
        (f"rpc at http://[::1]:8545/{HEX32} refused", HEX32),
        ("token ghp_" + "A1" * 18, "A1A1A1A1"),
        (f"https://api.example/token/{HEX32}", HEX32),
        ("auth eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0.SflKxwRJSMeKKF2QT4f", "SflKxwRJ"),
        ("Max retries exceeded with url: '/v2/anotherkey'", "anotherkey"),
        ('Max retries exceeded with url: "/v2/anotherkey"', "anotherkey"),
    ],
)
def test_a_secret_shape_is_masked(text: str, secret: str) -> None:
    assert secret not in redact(text)


@pytest.mark.usefixtures("bare_env")
def test_punctuation_after_a_url_stays() -> None:
    assert redact(f"down: {INFURA_URL}.").endswith("/[redacted].")


@pytest.mark.usefixtures("bare_env")
@pytest.mark.parametrize(
    "text",
    [
        f"https://hyperevmscan.io/tx/{TX_HASH}",
        f"https://hyperevmscan.io/address/0x{'ab' * 20}",
        f"https://hyperevmscan.io/token/0x{'ab' * 20}",
        f"https://hyperevmscan.io/block/{HEX32}",
        f"https://github.com/IPOR-Labs/ipor-fusion.py/commit/{HEX32}abcd1234",
        "https://docs.example/a-long-plain-lowercase-slug-for-a-page",
        f"swapped, tx {TX_HASH}",
    ],
)
def test_an_identifier_is_kept(text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize(
    "text",
    [
        f"{INFURA_URL} and {PROVIDER_URL}",
        f"key {SIGNER_KEY}",
        "postgres://app:hunter2pass@db.example/x",
        "Max retries exceeded with url: /v2/anotherkey",
        "Max retries exceeded with url: '/v2/anotherkey'",
        'Max retries exceeded with url: \\"/v2/anotherkey\\"',
        "Max retries exceeded with url: \\\\'/v2/anotherkey\\\\'",
    ],
)
@pytest.mark.usefixtures("secrets_env")
def test_redact_is_idempotent(text: str) -> None:
    configure(json_logs=True)
    once = redact(text)
    assert redact(once) == once


@pytest.mark.usefixtures("bare_env")
def test_a_quoted_path_keeps_its_quotes() -> None:
    assert redact("with url: '/v2/anotherkey')") == "with url: '[redacted]')"


@pytest.mark.usefixtures("bare_env")
def test_a_url_with_nothing_to_mask_is_left_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Its mask would contain it, so each pass would append another mask.
    monkeypatch.setenv("PROVIDER_URL", "http://anvil:8545")
    configure(json_logs=True)
    assert (
        redact("rpc at http://anvil:8545 refused") == "rpc at http://anvil:8545 refused"
    )


@pytest.mark.usefixtures("bare_env")
def test_a_listed_secret_is_masked_whatever_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A name no sensitive-name pattern matches, so only the list catches it.
    # `configure` directly: the helper passes the config's own list.
    monkeypatch.setenv("HOT_WALLET", SIGNER_KEY)
    logging_config.configure(service="test", json_logs=True)
    assert SIGNER_KEY in redact(f"key {SIGNER_KEY}")
    logging_config.configure(
        service="test", json_logs=True, secret_names=["HOT_WALLET"]
    )
    assert redact(f"key {SIGNER_KEY}") == "key 0x[redacted:HOT_WALLET]"


@pytest.mark.usefixtures("bare_env")
@pytest.mark.parametrize(
    "spelling",
    [
        SIGNER_KEY,
        SIGNER_KEY[2:],
        SIGNER_KEY.upper(),
        SIGNER_KEY[2:].upper(),
    ],
    ids=["as set", "bare", "upper", "bare upper"],
)
def test_a_hex_key_is_masked_in_any_spelling(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    monkeypatch.setenv("PRIVATE_KEY", SIGNER_KEY)
    configure(json_logs=True)
    masked = redact(f"key {spelling}")
    assert "c0c0" not in masked.lower()
    assert "[redacted:PRIVATE_KEY]" in masked


# A key as `LocalAccount` holds it. The quote makes its repr `b"..."`, the
# backslash doubles under JSON, and `KEY_WORD` is what decoding keeps readable.
KEY_WORD = "secret"
KEY_BYTES = f"it's a \\ {KEY_WORD}".encode() + b"\xc0" * 17


@pytest.mark.usefixtures("bare_env")
@pytest.mark.parametrize(
    "spelling",
    [
        repr(KEY_BYTES),
        json.dumps(repr(KEY_BYTES))[1:-1],
        repr(repr(KEY_BYTES))[1:-1],
        json.dumps(repr(repr(KEY_BYTES))[1:-1])[1:-1],
        KEY_BYTES.decode("utf-8", "replace"),
    ],
    ids=["repr", "repr in JSON", "repr of a repr", "repr of a repr in JSON", "decoded"],
)
def test_a_hex_key_is_masked_as_bytes(
    monkeypatch: pytest.MonkeyPatch, spelling: str
) -> None:
    monkeypatch.setenv("PRIVATE_KEY", KEY_BYTES.hex())
    configure(json_logs=True)
    assert redact(f"key {spelling}") == "key [redacted:PRIVATE_KEY]"


def test_a_key_as_bytes_is_masked_in_the_line(
    read_json_logs: ReadLogs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A field of its own is decoded before redaction; nested, it is repr'd, and
    # in an exception's message repr'd twice.
    monkeypatch.setenv("PRIVATE_KEY", "0x" + KEY_BYTES.hex())
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom",
        key=KEY_BYTES,
        keys=(KEY_BYTES,),
        error=ValueError(f"bad key {KEY_BYTES!r}"),
    )
    [line] = read_json_logs()
    assert KEY_WORD not in json.dumps(line)


@pytest.mark.usefixtures("bare_env")
def test_nested_values_are_redacted_and_tuples_stay_tuples() -> None:
    pair = namedtuple("pair", "url note")(INFURA_URL, "x")
    redacted = redact_value({"a": [INFURA_URL], "t": (INFURA_URL,), "n": pair})
    assert HEX32 not in str(redacted)
    assert isinstance(redacted["t"], tuple)
    assert isinstance(redacted["n"], tuple)


@pytest.mark.usefixtures("bare_env")
def test_every_entry_of_a_url_list_is_masked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(
        "FALLBACK_PROVIDER_URLS", "https://a.example/k1, https://b.example/k2"
    )
    logging_config.reset_env_cache()
    masked = redact("tried https://a.example/k1 then https://b.example/k2")
    assert "k1" not in masked and "k2" not in masked
    assert "https://a.example/" in masked


@pytest.mark.usefixtures("bare_env")
def test_a_short_value_is_not_a_needle(monkeypatch: pytest.MonkeyPatch) -> None:
    # Masking "true" or a port would shred unrelated text.
    monkeypatch.setenv("SOME_TOKEN", "true")
    logging_config.reset_env_cache()
    assert redact("enabled: true") == "enabled: true"


@pytest.mark.usefixtures("bare_env")
@pytest.mark.parametrize(
    "text",
    ["see https://[abc/x", "rpc at http://[::1]:8545 refused", "https://h:99999/x"],
)
def test_redact_never_raises(text: str) -> None:
    # A raise would crash the logging call's caller.
    assert isinstance(redact(text), str)


@pytest.mark.usefixtures("bare_env")
def test_text_redact_cannot_handle_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(_match: re.Match[str]) -> str:
        raise ValueError("a rule this module did not foresee")

    monkeypatch.setattr(logging_config, "_mask_url_segments", broken)
    assert redact(f"see {INFURA_URL}") == logging_config.MASK


@pytest.mark.usefixtures("bare_env")
def test_a_malformed_secret_url_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PROVIDER_URL", "https://h:99999/v2/key12345")
    configure(json_logs=True)
    masked = redact("reset by https://h:99999/v2/key12345")
    assert masked == "reset by [redacted:PROVIDER_URL]"


@pytest.mark.usefixtures("bare_env")
def test_a_short_hex_key_is_not_a_needle(monkeypatch: pytest.MonkeyPatch) -> None:
    # Its `0x` does not count towards the length: a 6-digit needle would mask
    # inside every hash that happens to contain it.
    monkeypatch.setenv("PRIVATE_KEY", "0x123456")
    configure(json_logs=True)
    text = f"tx 0x{'ab' * 10}123456{'ab' * 19}"
    assert redact(text) == text


@pytest.mark.usefixtures("bare_env")
def test_an_upper_case_0x_prefix_is_stripped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PRIVATE_KEY", "0X" + SIGNER_KEY[2:])
    configure(json_logs=True)
    assert "c0c0" not in redact(f"key {SIGNER_KEY[2:]}")


@pytest.mark.usefixtures("bare_env")
def test_a_secret_with_spaces_is_one_needle(monkeypatch: pytest.MonkeyPatch) -> None:
    # Only a `*_URLS` value is a list; split, these words would each be too
    # short to mask.
    monkeypatch.setenv("SOME_PASSWORD", "correct horse battery staple")
    logging_config.reset_env_cache()
    masked = redact("pw is correct horse battery staple")
    assert masked == "pw is [redacted:SOME_PASSWORD]"


def test_a_library_line_that_would_trip_the_parser_stays_redacted(
    read_json_logs: ReadLogs,
) -> None:
    # Were `redact` to raise here, stdlib would print the raw arguments.
    configure(json_logs=True)
    logging.getLogger("web3.providers").warning("POST %s at https://[x", PROVIDER_URL)
    [line] = read_json_logs()
    assert "s3cr3t" not in line["msg"]


def test_a_path_at_the_end_of_a_value_keeps_the_line_json(
    read_json_logs: ReadLogs,
) -> None:
    # The rendered pass must not run past the value into the JSON around it.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error="Max retries exceeded with url: /v2/anotherkey"
    )
    [line] = read_json_logs()
    assert line["error"] == "Max retries exceeded with url: [redacted]"


def test_a_path_before_an_escaped_quote_keeps_the_line_json(
    read_json_logs: ReadLogs,
) -> None:
    # The apostrophe makes the repr end in `"`, which JSON renders `\"`: only
    # the rendered pass sees the path, and it must stop at the backslash.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=ConnectionError("it's url: /v2/anotherkey")
    )
    [line] = read_json_logs()
    assert line["error"] == 'ConnectionError("it\'s url: [redacted]")'


def test_a_path_in_escaped_quotes_is_masked(read_json_logs: ReadLogs) -> None:
    # The repr keeps the inner `"` as is, which JSON renders `\"`.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=ConnectionError('url: "/v2/anotherkey"')
    )
    [line] = read_json_logs()
    assert line["error"] == """ConnectionError('url: "[redacted]"')"""


def test_a_path_in_doubly_escaped_quotes_is_masked(read_json_logs: ReadLogs) -> None:
    # Both quotes in the text: the repr escapes `'` as `\'`, and JSON renders
    # that `\\'`.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=ConnectionError("it\"s url: '/v2/anotherkey'")
    )
    [line] = read_json_logs()
    assert line["error"] == """ConnectionError('it"s url: \\'[redacted]\\'')"""


def test_a_shape_after_an_escaped_quote_is_masked(read_json_logs: ReadLogs) -> None:
    # The repr of this value has `"` around the text, which JSON renders `\"`.
    configure(json_logs=True)
    logging_config.get_logger("x").error(
        "boom", error=ConnectionError(f"it's {INFURA_URL}")
    )
    [line] = read_json_logs()
    assert HEX32 not in line["error"]


class BareUrl:
    def __repr__(self) -> str:
        return INFURA_URL


@pytest.mark.usefixtures("secrets_env")
def test_on_a_terminal_the_console_is_colored_and_redacted(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Unset LOG_FORMAT picks by terminal; colors glue an escape code to the
    # end of a value, here a URL only the rendered pass sees.
    monkeypatch.setattr(sys.stderr, "isatty", lambda: True)
    configure(json_logs=None)
    logging_config.get_logger("x").error("boom", endpoint=BareUrl(), url=PROVIDER_URL)
    err = capsys.readouterr().err
    assert "\x1b[" in err
    assert HEX32 not in err and "s3cr3t" not in err


@pytest.mark.usefixtures("secrets_env")
def test_off_a_terminal_the_output_is_json(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(sys.stderr, "isatty", lambda: False)
    configure(json_logs=None)
    logging_config.get_logger("x").info("hello")
    assert json.loads(capsys.readouterr().err)["msg"] == "hello"
