"""Environment parsing at the composition boundary.

Every value the service reads from the environment gets a test that a
malformed string raises *here*, at startup, naming the variable -- because the
alternative for each of them is a failure far away and wearing a costume: a
float leverage arrives as the exchange's "account does not exist", an infinite
step cap as a rebalance that silently ignores its own bound.
"""

from decimal import Decimal

import pytest

from delta_neutral_alpha.config import (
    DEFAULT_LEVERAGE,
    DEFAULT_MAX_STEP_USD,
    DEFAULT_SLIPPAGE_BPS,
    DEFAULT_TICK_SECONDS,
    PERP_MIN_TRADE_USD,
    ConfigError,
    LogSettings,
    load_config,
    load_log_settings,
    parse_max_step_usd,
    read_secret,
)

MASTER = "0x" + "ab" * 20
VAULT = "0x" + "cd" * 20


def env(**overrides: str) -> dict[str, str]:
    """A complete, valid environment, with `overrides` applied."""
    base = {
        "PROVIDER_URL": "https://rpc.hyperliquid.xyz/evm",
        "PLASMA_VAULT_ADDRESS": VAULT,
        "HL_MASTER_ADDRESS": MASTER,
        "HL_NETWORK": "mainnet",
        "PRIVATE_KEY": "0x" + "11" * 32,
        "HL_AGENT_KEY": "0x" + "22" * 32,
    }
    base.update(overrides)
    return base


def test_defaults_apply_when_optional_vars_are_absent() -> None:
    config = load_config(env())
    assert config.tick_seconds == DEFAULT_TICK_SECONDS
    assert config.max_step_usd == DEFAULT_MAX_STEP_USD
    assert config.perp.leverage == DEFAULT_LEVERAGE
    assert config.perp.perp_slippage_bps == DEFAULT_SLIPPAGE_BPS
    # Checksummed on the way through `_parse_address`; the leg compares lowered.
    assert config.perp.address.lower() == MASTER


def test_optional_vars_are_parsed_when_present() -> None:
    config = load_config(
        env(
            SCHEDULE_INTERVAL_SECONDS="120",
            MAX_STEP_USD="25.50",
            PERP_LEVERAGE="5",
            PERP_SLIPPAGE_BPS="75",
        )
    )
    assert config.tick_seconds == 120
    assert config.max_step_usd == Decimal("25.50")
    assert config.perp.leverage == 5
    assert config.perp.perp_slippage_bps == 75


@pytest.mark.parametrize("missing", ["PROVIDER_URL", "PLASMA_VAULT_ADDRESS"])
def test_a_missing_required_var_is_named(missing: str) -> None:
    broken = env()
    del broken[missing]
    with pytest.raises(ConfigError, match=missing):
        load_config(broken)


def test_every_missing_var_is_reported_at_once() -> None:
    # One startup failure listing everything, rather than the operator fixing
    # them one rerun at a time.
    with pytest.raises(ConfigError) as caught:
        load_config({})
    for name in ("PROVIDER_URL", "PLASMA_VAULT_ADDRESS", "HL_MASTER_ADDRESS"):
        assert name in str(caught.value)


@pytest.mark.parametrize(
    "name, bad",
    [
        ("SCHEDULE_INTERVAL_SECONDS", "sixty"),
        ("SCHEDULE_INTERVAL_SECONDS", "60.0"),
        ("PERP_LEVERAGE", "three"),
        # The one this check exists for: int() rejects "3.0" too, so a float
        # leverage can never reach the msgpack hash that signs it.
        ("PERP_LEVERAGE", "3.0"),
        ("PERP_SLIPPAGE_BPS", "0.5"),
    ],
)
def test_a_non_integer_raises_and_names_its_variable(name: str, bad: str) -> None:
    with pytest.raises(ConfigError, match=name):
        load_config(env(**{name: bad}))


@pytest.mark.parametrize("bad", ["twenty-five", "$25", ""])
def test_a_malformed_max_step_raises(bad: str) -> None:
    if bad == "":
        # An empty value is "unset", which is the default, not an error.
        assert load_config(env(MAX_STEP_USD=bad)).max_step_usd == DEFAULT_MAX_STEP_USD
        return
    with pytest.raises(ConfigError, match="MAX_STEP_USD"):
        load_config(env(MAX_STEP_USD=bad))


@pytest.mark.parametrize("bad", ["Infinity", "-Infinity", "NaN"])
def test_a_non_finite_max_step_raises(bad: str) -> None:
    # Decimal parses all three happily. An infinite cap clamps nothing and
    # sends the whole gap as one order while the operator believes it bounded.
    with pytest.raises(ConfigError, match="MAX_STEP_USD"):
        load_config(env(MAX_STEP_USD=bad))


def test_a_bad_vault_address_raises() -> None:
    with pytest.raises(ConfigError, match="PLASMA_VAULT_ADDRESS"):
        load_config(env(PLASMA_VAULT_ADDRESS="not-an-address"))


@pytest.mark.parametrize(
    "bad",
    [
        "0xdeadbeef",  # right shape, wrong length
        "0x" + "zz" * 20,  # right length, not hex -- passes PerpLegConfig alone
    ],
)
def test_a_bad_master_address_names_its_variable(bad: str) -> None:
    with pytest.raises(ConfigError, match="HL_MASTER_ADDRESS"):
        load_config(env(HL_MASTER_ADDRESS=bad))


@pytest.mark.parametrize("bad", ["0", "-1", "10000"])
def test_an_out_of_range_slippage_raises(bad: str) -> None:
    with pytest.raises(ConfigError, match="PERP_SLIPPAGE_BPS"):
        load_config(env(PERP_SLIPPAGE_BPS=bad))


def test_a_sub_second_tick_raises() -> None:
    with pytest.raises(ConfigError, match="SCHEDULE_INTERVAL_SECONDS"):
        load_config(env(SCHEDULE_INTERVAL_SECONDS="0"))


def test_a_cap_below_the_dust_floor_is_rejected_at_startup() -> None:
    """The livelock guard, and the only place it belongs.

    A cap permanently under a leg's dust floor clamps every step to dust and
    reports no-trade forever. Rejecting it inside `step_towards` was tried and
    reverted: there the same pairing is a legitimate transient for a caller
    deriving its cap from live state. Here the cap is a fixed env value, so
    the pairing is static and knowable before the first tick."""
    below = PERP_MIN_TRADE_USD - 1
    with pytest.raises(ConfigError, match="below the dust floor"):
        load_config(env(MAX_STEP_USD=str(below)))


def test_the_default_cap_clears_the_dust_floor() -> None:
    assert load_config(env()).max_step_usd > PERP_MIN_TRADE_USD


@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1:8545",
        "http://localhost:8545",
        "http://0.0.0.0:8545",
        "http://192.168.1.50:8545",
        "http://10.0.0.7:8545",
    ],
)
def test_mainnet_core_against_a_local_node_is_refused(url: str) -> None:
    """The pairing that shorts real BTC against fork spot.

    Hyper Core has no forks and no chain id to check, and our anvil fork keeps
    HyperEVM's own chain id 999, so nothing downstream can tell a forked vault
    from the real one. This is the only place the two halves are compared."""
    with pytest.raises(ConfigError, match="local PROVIDER_URL"):
        load_config(env(HL_NETWORK="mainnet", PROVIDER_URL=url))


def test_the_refusal_names_the_host_and_not_a_keyed_url() -> None:
    # An RPC URL may carry an API key, and this message goes to the log.
    url = "http://192.168.1.50:8545/v2/s3cr3t"
    with pytest.raises(ConfigError) as caught:
        load_config(env(HL_NETWORK="mainnet", PROVIDER_URL=url))
    assert "192.168.1.50" in str(caught.value)
    assert "s3cr3t" not in str(caught.value)


@pytest.mark.parametrize("url", ["http://127.0.0.1:8545", "http://localhost:8545"])
def test_testnet_core_against_a_local_node_is_fine(url: str) -> None:
    assert not load_config(
        env(HL_NETWORK="testnet", PROVIDER_URL=url)
    ).core_network.is_mainnet


def test_mainnet_core_against_a_remote_node_is_fine() -> None:
    assert load_config(env(HL_NETWORK="mainnet")).core_network.is_mainnet


@pytest.mark.parametrize("value", ["MAINNET", " mainnet ", "testnet"])
def test_the_network_name_is_case_and_space_insensitive(value: str) -> None:
    config = load_config(env(HL_NETWORK=value, PROVIDER_URL="https://example.invalid"))
    assert config.core_network.is_mainnet == (value.strip().lower() == "mainnet")


@pytest.mark.parametrize("bad", ["main", "prod", "fork", "1"])
def test_an_unknown_network_raises(bad: str) -> None:
    with pytest.raises(ConfigError, match="HL_NETWORK"):
        load_config(env(HL_NETWORK=bad))


def test_the_network_has_no_default() -> None:
    # The one variable with no safe default: "mainnet" is where the money is,
    # so a value nobody typed is exactly how a test run signs real orders.
    broken = env()
    del broken["HL_NETWORK"]
    with pytest.raises(ConfigError, match="HL_NETWORK"):
        load_config(broken)


def test_secrets_are_not_stored_on_the_config() -> None:
    """A frozen dataclass prints every field it holds, and this one lives for
    the length of the process -- so a traceback anywhere in the tick loop must
    not be able to print the keys."""
    config = load_config(env(PRIVATE_KEY="0xsecret1", HL_AGENT_KEY="0xsecret2"))
    assert "0xsecret1" not in repr(config)
    assert "0xsecret2" not in repr(config)


def test_a_missing_secret_is_reported_at_load_not_at_first_use() -> None:
    broken = env()
    del broken["HL_AGENT_KEY"]
    with pytest.raises(ConfigError, match="HL_AGENT_KEY"):
        load_config(broken)


def test_read_secret_returns_the_raw_value() -> None:
    assert read_secret("PRIVATE_KEY", env()) == "0x" + "11" * 32
    with pytest.raises(ConfigError, match="PRIVATE_KEY"):
        read_secret("PRIVATE_KEY", {})


# --- LOG_FORMAT and LOG_LEVEL ----------------------------------------------


def test_unset_log_settings_pick_by_terminal_at_info() -> None:
    assert load_log_settings({}) == LogSettings(json_logs=None, level="info")


@pytest.mark.parametrize(
    ("log_format", "json_logs"), [("json", True), ("JSON", True), ("console", False)]
)
def test_log_format_is_read_case_blind(log_format: str, json_logs: bool) -> None:
    assert load_log_settings({"LOG_FORMAT": log_format}).json_logs is json_logs


@pytest.mark.parametrize(
    ("name", "value"), [("LOG_FORMAT", "jsno"), ("LOG_LEVEL", "verbose")]
)
def test_an_unknown_log_setting_is_refused(name: str, value: str) -> None:
    # A typo must not silently change what gets logged.
    with pytest.raises(ConfigError, match=name):
        load_log_settings({name: value})


def test_an_empty_log_setting_means_its_default() -> None:
    # As `.env.example` leaves the optional ones.
    settings = load_log_settings({"LOG_FORMAT": "", "LOG_LEVEL": ""})
    assert settings == LogSettings(json_logs=None, level="info")


def test_the_service_tags_are_read() -> None:
    settings = load_log_settings(
        {"SERVICE_NAME": "dn-alpha", "ENV": "prod", "GIT_SHA": "30b341c"}
    )
    assert (settings.service, settings.env, settings.git_sha) == (
        "dn-alpha",
        "prod",
        "30b341c",
    )


def test_empty_service_tags_mean_their_defaults() -> None:
    settings = load_log_settings({"SERVICE_NAME": "", "ENV": "", "GIT_SHA": ""})
    assert settings == load_log_settings({})
    assert (settings.env, settings.git_sha) == ("dev", None)


def test_log_level_is_lowercased() -> None:
    assert load_log_settings({"LOG_LEVEL": "DEBUG"}).level == "debug"


def test_max_step_usd_alone_defaults_like_load_config():
    assert parse_max_step_usd({}) == DEFAULT_MAX_STEP_USD


@pytest.mark.parametrize("raw", ["-25", "0", "9.99"])
def test_max_step_usd_alone_refuses_what_the_bot_refuses(raw: str):
    # Below PERP_MIN_TRADE_USD ($10) the bot refuses to start; a cap sized
    # from such a step would be sized for a bot that never runs.
    with pytest.raises(ConfigError, match="below the dust floor"):
        parse_max_step_usd({"MAX_STEP_USD": raw})


def test_max_step_usd_alone_accepts_the_dust_floor():
    assert parse_max_step_usd({"MAX_STEP_USD": "10"}) == PERP_MIN_TRADE_USD
