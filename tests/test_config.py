"""Environment parsing at the composition boundary.

Every value the service reads from the environment gets a test that a
malformed string raises *here*, at startup, naming the variable -- because the
alternative for each of them is a failure far away and wearing a costume: an
infinite step cap arrives as a rebalance that silently ignores its own bound.
"""

from decimal import Decimal

import pytest

from delta_neutral_alpha.config import (
    DEFAULT_MAX_STEP_USD,
    DEFAULT_SLIPPAGE_BPS,
    DEFAULT_TICK_SECONDS,
    MIN_TICK_SECONDS,
    PERP_MIN_TRADE_USD,
    ConfigError,
    LogSettings,
    load_config,
    load_log_settings,
    node_identity,
    parse_max_step_usd,
    read_secret,
    refuse_unless_mainnet,
)
from delta_neutral_alpha.hyperevm import CHAIN_ID
from tests.core_stubs import ACCOUNT_ADDRESS

# The stub venue's account, so a `PerpLeg` built from `env()` constructs
# against a default `StubVenue`.
VAULT = ACCOUNT_ADDRESS


def env(**overrides: str) -> dict[str, str]:
    """A complete, valid environment, with `overrides` applied."""
    base = {
        "PROVIDER_URL": "https://rpc.hyperliquid.xyz/evm",
        "PLASMA_VAULT_ADDRESS": VAULT,
        "PRIVATE_KEY": "0x" + "11" * 32,
    }
    base.update(overrides)
    return base


def test_defaults_apply_when_optional_vars_are_absent() -> None:
    config = load_config(env())
    assert config.tick_seconds == DEFAULT_TICK_SECONDS
    assert config.max_step_usd == DEFAULT_MAX_STEP_USD
    assert config.perp.perp_slippage_bps == DEFAULT_SLIPPAGE_BPS
    # The vault is the perp leg's Core account. Checksummed on the way
    # through `_parse_address`; the leg compares lowered.
    assert config.perp.address == config.plasma_vault
    assert config.perp.address.lower() == VAULT


def test_optional_vars_are_parsed_when_present() -> None:
    config = load_config(
        env(
            SCHEDULE_INTERVAL_SECONDS="120",
            MAX_STEP_USD="25.50",
            PERP_SLIPPAGE_BPS="75",
        )
    )
    assert config.tick_seconds == 120
    assert config.max_step_usd == Decimal("25.50")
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
    for name in ("PROVIDER_URL", "PLASMA_VAULT_ADDRESS", "PRIVATE_KEY"):
        assert name in str(caught.value)


@pytest.mark.parametrize(
    "name, bad",
    [
        ("SCHEDULE_INTERVAL_SECONDS", "sixty"),
        ("SCHEDULE_INTERVAL_SECONDS", "60.0"),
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


@pytest.mark.parametrize(
    "bad",
    [
        "not-an-address",
        "0xdeadbeef",  # right shape, wrong length
        "0x" + "zz" * 20,  # right length, not hex -- passes PerpLegConfig alone
    ],
)
def test_a_bad_vault_address_names_its_variable(bad: str) -> None:
    with pytest.raises(ConfigError, match="PLASMA_VAULT_ADDRESS"):
        load_config(env(PLASMA_VAULT_ADDRESS=bad))


@pytest.mark.parametrize("bad", ["0", "-1", "10000"])
def test_an_out_of_range_slippage_raises(bad: str) -> None:
    with pytest.raises(ConfigError, match="PERP_SLIPPAGE_BPS"):
        load_config(env(PERP_SLIPPAGE_BPS=bad))


def test_a_tick_under_the_minimum_raises() -> None:
    with pytest.raises(ConfigError, match=f"at least {MIN_TICK_SECONDS}"):
        load_config(env(SCHEDULE_INTERVAL_SECONDS=str(MIN_TICK_SECONDS - 1)))


def test_the_minimum_tick_is_accepted() -> None:
    config = load_config(env(SCHEDULE_INTERVAL_SECONDS=str(MIN_TICK_SECONDS)))
    assert config.tick_seconds == MIN_TICK_SECONDS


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


def test_secrets_are_not_stored_on_the_config() -> None:
    """A frozen dataclass prints every field it holds, and this one lives for
    the length of the process -- so a traceback anywhere in the tick loop must
    not be able to print the key."""
    config = load_config(env(PRIVATE_KEY="0xsecret1"))
    assert "0xsecret1" not in repr(config)


@pytest.mark.parametrize("value", [None, ""], ids=["absent", "empty"])
def test_a_missing_secret_is_reported_at_load_not_at_first_use(
    value: str | None,
) -> None:
    # Empty is what `.env.example` ships, and counts as unset.
    broken = env()
    if value is None:
        del broken["PRIVATE_KEY"]
    else:
        broken["PRIVATE_KEY"] = value
    with pytest.raises(ConfigError, match="PRIVATE_KEY"):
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
        {"SERVICE_NAME": "dn-alpha", "DEPLOY_ENV": "prod", "GIT_SHA": "30b341c"}
    )
    assert (settings.service, settings.env, settings.git_sha) == (
        "dn-alpha",
        "prod",
        "30b341c",
    )


def test_empty_service_tags_mean_their_defaults() -> None:
    settings = load_log_settings({"SERVICE_NAME": "", "DEPLOY_ENV": "", "GIT_SHA": ""})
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


# --- refusing anything but HyperEVM mainnet ---------------------------------

MAINNET_RPC = "https://rpc.hyperliquid.xyz/evm"
MAINNET_NODE = (CHAIN_ID, "hyperliquid evm Mainnet")


def test_refuses_another_chain() -> None:
    with pytest.raises(ConfigError, match="not HyperEVM"):
        refuse_unless_mainnet(MAINNET_RPC, lambda: (1, "hyperliquid evm Mainnet"))


@pytest.mark.parametrize(
    "url",
    [
        "http://localhost:8545",
        "http://127.0.0.1:8545",
        "http://0.0.0.0:8545",
        "http://10.0.0.2:8545",
        "http://192.168.1.50:8545",
    ],
)
def test_refuses_a_local_node_before_connecting(url: str) -> None:
    def identify() -> tuple[int, str]:
        raise AssertionError("refused before connecting")

    # Our anvil fork keeps chain id 999: the URL is the only tell here.
    with pytest.raises(ConfigError, match="local node"):
        refuse_unless_mainnet(url, identify)


def test_refuses_a_node_that_is_not_hyperevm_s() -> None:
    # Chain id 999 alone proves nothing: our anvil fork keeps it.
    with pytest.raises(ConfigError, match="not HyperEVM's node"):
        refuse_unless_mainnet(MAINNET_RPC, lambda: (CHAIN_ID, "anvil/v1.0.0"))


def test_accepts_mainnet() -> None:
    refuse_unless_mainnet(MAINNET_RPC, lambda: MAINNET_NODE)


def test_the_refusal_names_the_host_and_not_a_keyed_url() -> None:
    # An RPC URL may carry an API key, and the message reaches a terminal.
    with pytest.raises(ConfigError) as caught:
        refuse_unless_mainnet("http://192.168.1.50:8545/v2/s3cr3t")
    assert "192.168.1.50" in str(caught.value)
    assert "s3cr3t" not in str(caught.value)


def test_a_node_that_does_not_answer_is_a_config_error() -> None:
    # Nothing listens on port 1; the keyed path must not reach the message.
    with pytest.raises(ConfigError, match="did not answer") as caught:
        node_identity("http://127.0.0.1:1/v2/s3cr3t")
    assert "s3cr3t" not in str(caught.value)
