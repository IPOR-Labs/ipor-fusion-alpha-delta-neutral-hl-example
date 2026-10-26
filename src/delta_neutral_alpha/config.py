"""Environment to typed configuration, parsed once before the first tick.

Every value the service takes from the environment is parsed and range-checked
here. A `SCHEDULE_INTERVAL_SECONDS` of `"sixty"` or a `PERP_LEVERAGE` of `"3.0"`
then fails while the operator is still watching the terminal, rather than deep
inside a tick that was supposed to hedge -- and the float leverage in
particular fails *here* rather than as the exchange's "account does not exist",
which is a signing error message for a typing mistake.

Secrets are deliberately absent from `AppConfig`. A frozen dataclass prints
every field it holds, and this one lives for the length of the process, so a
traceback anywhere in the tick loop would print the keys. `load_config` checks
that the secret variables are *set* (so one startup failure lists everything
missing) and `read_secret` hands the raw string straight to the signer that
consumes it, without it ever being stored.

Chain facts -- token addresses, decimals, the router, fee tiers -- come from
`hyperevm`, not from the environment: an operator retyping a token address is a
way to lose money that no amount of validation catches.
"""

from __future__ import annotations

import ipaddress
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Mapping
from urllib.parse import urlparse

from eth_typing import ChecksumAddress
from ipor_fusion import PlasmaVaultAddress
from web3 import Web3

from delta_neutral_alpha import dex
from delta_neutral_alpha import hyperevm
from delta_neutral_alpha import logging_config
from delta_neutral_alpha.core_venue import NetworkConfig
from delta_neutral_alpha.perp_leg import PerpLegConfig
from delta_neutral_alpha.spot_leg import SpotLegConfig

# The coin is not configurable: changing it means changing the spot token, the
# route and the feeds too, so an env var would only let the two halves of the
# strategy disagree about what they are hedging.
PERP_COIN = "BTC"

# Three USD limits bound one quantity -- the notional a leg moves in a tick --
# from two directions, which is why their names sit together here:
#
#   SPOT_MIN_TRADE_USD }  floors: below this a leg sends nothing, because the
#   PERP_MIN_TRADE_USD }  trade would cost more than it is worth (per leg)
#   MAX_STEP_USD          ceiling: the most either leg may move in one tick
#
# The ceiling is an env value and must clear both floors, or every step clamps
# to dust and nothing trades; AppConfig.__post_init__ enforces that.
#
# The floors differ because the venues do. The perp's is Hyper Core's own ~$10
# minimum order value -- going below it just moves the rejection from us to the
# exchange. The spot's is ours: the DEX has no minimum, but a swap worth less
# than this pays two hops of route fee to move nothing worth moving.
SPOT_MIN_TRADE_USD = 5.0
PERP_MIN_TRADE_USD = Decimal(10)

DEFAULT_TICK_SECONDS = 60
DEFAULT_LEVERAGE = 3
# ~50 bps of offset from mid against a $1-2 BTC spread: wide enough that the
# IOC crosses, narrow enough that it cannot walk the book far.
DEFAULT_SLIPPAGE_BPS = 50
DEFAULT_MAX_STEP_USD = Decimal(25)

CORE_NETWORKS = {"mainnet": NetworkConfig.mainnet, "testnet": NetworkConfig.testnet}

# Read from the environment but never stored: see the module docstring.
SECRET_VARS = ("PRIVATE_KEY", "HL_AGENT_KEY")
REQUIRED_VARS = (
    "PROVIDER_URL",
    "PLASMA_VAULT_ADDRESS",
    "HL_MASTER_ADDRESS",
    # Required rather than defaulted, and the one variable with no safe
    # default: "mainnet" is where the money is, and a default nobody typed is
    # exactly how a test run ends up signing real orders.
    "HL_NETWORK",
)


class ConfigError(RuntimeError):
    """A missing or malformed environment variable.

    Distinct from the `ValueError`s the leg configs raise, so the composition
    root can report an operator mistake as one rather than as a stack trace
    through a dataclass it did not know existed."""


@dataclass(frozen=True)
class AppConfig:
    """Everything the tick loop needs that is not a secret."""

    provider_url: str
    plasma_vault: PlasmaVaultAddress
    core_network: NetworkConfig
    tick_seconds: int
    max_step_usd: Decimal
    spot: SpotLegConfig
    perp: PerpLegConfig

    def __post_init__(self) -> None:
        if self.tick_seconds < 1:
            raise ConfigError(
                f"SCHEDULE_INTERVAL_SECONDS must be at least 1; got {self.tick_seconds}"
            )
        # The two halves of the strategy must be on the same side of the
        # real-money line. Hyper Core has no forks and no chain id to check: an
        # order signed for mainnet Core executes against real depth whatever
        # the EVM side is pointed at, and our anvil fork keeps HyperEVM's own
        # chain id 999, so nothing downstream can tell the two apart. Pairing
        # mainnet Core with a forked EVM would hedge spot that does not exist
        # -- shorting real BTC against fork USDC, every tick, unbounded.
        #
        # A loopback or private-range RPC is the heuristic, and it covers the
        # way we actually run a fork (anvil in a container on localhost). It
        # proves nothing about a fork served from a public address; it is a
        # guardrail on the likely mistake, not a chain-identity check.
        if self.core_network.is_mainnet and is_local_rpc(self.provider_url):
            raise ConfigError(
                f"HL_NETWORK=mainnet with a local PROVIDER_URL "
                f"(host {_host(self.provider_url)}): orders would be signed "
                f"against real Hyper Core while the vault side runs on a fork. "
                f"Use HL_NETWORK=testnet against a local node."
            )
        # A cap permanently below a leg's dust floor is a livelock: every tick
        # clamps the step to dust, reports direction="none" with
        # clamped_by="max_step", and never trades -- no order, no error, no
        # progress. It is checked here and NOT inside either `step_towards`,
        # because the same pairing is a legitimate transient for a caller that
        # derives its cap from live state, and raising inside a tick turns a
        # reportable state into a dead tick. Our cap is a fixed env value, so
        # the pairing is knowable once, here, statically.
        floor = self.min_trade_usd
        if self.max_step_usd < floor:
            raise ConfigError(
                f"MAX_STEP_USD {self.max_step_usd} is below the dust floor {floor} "
                f"(spot {self.spot.min_trade_usd}, perp {self.perp.min_trade_usd}); "
                f"every step would clamp to dust and no leg would ever trade"
            )

    @property
    def min_trade_usd(self) -> Decimal:
        """The larger of the two legs' `min_trade_usd`.

        The binding one, since a notional under it stops *some* leg from
        trading. Spot's is a float by its dataclass, hence the `str` round
        trip rather than `Decimal(float)`, which would carry binary noise in."""
        return max(Decimal(str(self.spot.min_trade_usd)), self.perp.min_trade_usd)

    @property
    def max_hedge_lag_usd(self) -> Decimal:
        """How far the hedge may trail the spot leg before the spot leg stops
        growing: exactly what the perp leg is prepared to trade.

        Below its own dust floor the perp leg sends nothing, so a delta under
        that floor is the resting state and there is nothing to wait for;
        above it the leg will act, so a delta that persists means it could
        not. The threshold therefore states something true -- the hedge is
        behind by more than the hedge is willing to fix -- rather than naming
        a number chosen for headroom.

        It is the perp floor and not `max_step_usd`: the tolerable lag is set
        by what the hedge can trade, not by how fast capital moves. Scaling it
        with the cap would let the unhedged position grow with the cap, and at
        a large cap the guard stops firing at all, because the delta settles
        just under the threshold and parks there while the spot leg keeps
        buying.

        Being the perp floor is also what makes the guard unable to deadlock:
        any delta wide enough to hold the spot leg back is, by construction,
        wide enough for the perp leg to trade away."""
        return self.perp.min_trade_usd


def read_secret(name: str, env: Mapping[str, str]) -> str:
    """One secret, straight from the environment to its consumer.

    Never assign the result to anything that outlives the call that needs it:
    the point of not putting these on `AppConfig` is that they do not sit in a
    frame a traceback can print."""
    value = env.get(name)
    if not value:
        raise ConfigError(f"{name} is not set")
    return value


def _missing(env: Mapping[str, str], names: tuple[str, ...]) -> list[str]:
    return [name for name in names if not env.get(name)]


def is_local_rpc(url: str) -> bool:
    """Whether `url` points at this machine or a private network.

    A heuristic for refusing to act on mainnet Core while the EVM side is
    probably a fork: in `AppConfig` and in `vault_admin`. A hostname that does
    not resolve to a literal address is treated as remote, since guessing is
    worse than the check it feeds admitting its own limits."""
    host = urlparse(url).hostname
    if host is None:
        return False
    if host in ("localhost", "0.0.0.0"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback or (
            ipaddress.ip_address(host).is_private
        )
    except ValueError:
        return False


def _host(url: str) -> str | None:
    # An RPC URL may carry an API key in its path or query; the host does not.
    return urlparse(url).hostname


def _parse_core_network(env: Mapping[str, str]) -> NetworkConfig:
    raw = env["HL_NETWORK"].strip().lower()
    if raw not in CORE_NETWORKS:
        raise ConfigError(
            f"HL_NETWORK must be one of {', '.join(sorted(CORE_NETWORKS))}; got {raw!r}"
        )
    return CORE_NETWORKS[raw]()


def _parse_int(env: Mapping[str, str], name: str, default: int) -> int:
    raw = env.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError as exc:
        # int() rejects "3.0" as well as "three", which is the point: a float
        # leverage reaches the venue as a float and signs to the wrong address.
        raise ConfigError(f"{name} must be a whole number; got {raw!r}") from exc


def _parse_decimal(env: Mapping[str, str], name: str, default: Decimal) -> Decimal:
    raw = env.get(name)
    if not raw:
        return default
    try:
        value = Decimal(raw)
    except InvalidOperation as exc:
        raise ConfigError(f"{name} must be a number; got {raw!r}") from exc
    if not value.is_finite():
        # Decimal happily parses "NaN" and "Infinity"; either would defeat the
        # step cap rather than fail, which is the one thing a cap must not do.
        raise ConfigError(f"{name} must be finite; got {raw!r}")
    return value


def _parse_address(env: Mapping[str, str], name: str) -> ChecksumAddress:
    raw = env[name]
    try:
        return Web3.to_checksum_address(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} is not an EVM address; got {raw!r}") from exc


def _spot_config() -> SpotLegConfig:
    return SpotLegConfig(
        usdc=hyperevm.USDC,
        ubtc=hyperevm.UBTC,
        usdc_decimals=hyperevm.USDC_DECIMALS,
        ubtc_decimals=hyperevm.UBTC_DECIMALS,
        swapper_fuse=hyperevm.SWAPPER_FUSE,
        router=hyperevm.PROJECTX_ROUTER,
        increase_path=dex.encode_path(
            [hyperevm.USDC, hyperevm.WHYPE, hyperevm.UBTC],
            [hyperevm.FEE_USDC_WHYPE, hyperevm.FEE_WHYPE_UBTC],
        ),
        decrease_path=dex.encode_path(
            [hyperevm.UBTC, hyperevm.WHYPE, hyperevm.USDC],
            [hyperevm.FEE_WHYPE_UBTC, hyperevm.FEE_USDC_WHYPE],
        ),
        min_trade_usd=SPOT_MIN_TRADE_USD,
    )


def _perp_config(env: Mapping[str, str]) -> PerpLegConfig:
    try:
        return PerpLegConfig(
            coin=PERP_COIN,
            # Through the same parse as the vault address: PerpLegConfig only
            # checks the 0x prefix and the length, so a 42-character non-hex
            # string would otherwise reach the venue and come back as an
            # agent-list mismatch rather than as a config error naming this
            # variable. Checksum casing is harmless -- the leg compares lowered.
            address=_parse_address(env, "HL_MASTER_ADDRESS"),
            leverage=_parse_int(env, "PERP_LEVERAGE", DEFAULT_LEVERAGE),
            perp_slippage_bps=_parse_int(
                env, "PERP_SLIPPAGE_BPS", DEFAULT_SLIPPAGE_BPS
            ),
            min_trade_usd=PERP_MIN_TRADE_USD,
        )
    except ValueError as exc:
        # The leg config's own message says what is wrong with the value; this
        # adds which variables could have carried it, since the dataclass has
        # no idea it was built from an environment.
        raise ConfigError(
            f"perp configuration rejected (from HL_MASTER_ADDRESS, PERP_LEVERAGE, "
            f"PERP_SLIPPAGE_BPS): {exc}"
        ) from exc


def load_config(env: Mapping[str, str]) -> AppConfig:
    """Parse and validate the whole environment, or raise `ConfigError`.

    Takes the mapping rather than reading `os.environ` so the parse can be
    tested value by value without a process-wide side effect."""
    missing = _missing(env, REQUIRED_VARS + SECRET_VARS)
    if missing:
        raise ConfigError(
            f"required environment variables are not set: {', '.join(missing)}"
        )
    return AppConfig(
        provider_url=env["PROVIDER_URL"],
        plasma_vault=PlasmaVaultAddress(_parse_address(env, "PLASMA_VAULT_ADDRESS")),
        core_network=_parse_core_network(env),
        tick_seconds=_parse_int(env, "SCHEDULE_INTERVAL_SECONDS", DEFAULT_TICK_SECONDS),
        max_step_usd=parse_max_step_usd(env),
        spot=_spot_config(),
        perp=_perp_config(env),
    )


def parse_max_step_usd(env: Mapping[str, str]) -> Decimal:
    """`MAX_STEP_USD` as `load_config` reads it, for a command that needs only
    this value (the vault's per-order cap is sized from it); `ConfigError`
    below the legs' dust floor, which the alpha bot refuses too, so that no
    cap is sized from a step it never runs with."""
    value = _parse_decimal(env, "MAX_STEP_USD", DEFAULT_MAX_STEP_USD)
    floor = max(Decimal(str(SPOT_MIN_TRADE_USD)), PERP_MIN_TRADE_USD)
    if value < floor:
        raise ConfigError(f"MAX_STEP_USD {value} is below the dust floor {floor}")
    return value


LOG_SERVICE_NAME = "ipor-fusion-alpha-delta-neutral"
# At DEBUG, web3 logs every request's keyed URL and full response, and urllib3
# a line per connection; urllib3's retries come at WARNING.
LOG_QUIET_LOGGERS = ("web3", "urllib3", "schedule")


@dataclass(frozen=True)
class LogSettings:
    json_logs: bool | None  # None: JSON unless stderr is a terminal
    level: str  # one of `logging_config.LEVELS`
    # Tags on every line.
    service: str = LOG_SERVICE_NAME
    env: str = "dev"
    git_sha: str | None = None


def load_log_settings(env: Mapping[str, str]) -> LogSettings:
    """`LOG_FORMAT`, `LOG_LEVEL`, `SERVICE_NAME`, `ENV` and `GIT_SHA`, or raise
    `ConfigError`. Each is optional, and set empty means unset.

    The first two are validated rather than falling back to a default: a typo
    in either would otherwise change what gets logged without a word."""
    log_format = env.get("LOG_FORMAT", "").lower()
    if log_format not in ("", "json", "console"):
        raise ConfigError(
            f"LOG_FORMAT must be json or console (or unset); got {env['LOG_FORMAT']!r}"
        )
    level = (env.get("LOG_LEVEL") or "info").lower()
    if level not in logging_config.LEVELS:
        raise ConfigError(
            f"LOG_LEVEL must be one of {', '.join(logging_config.LEVELS)}; "
            f"got {env['LOG_LEVEL']!r}"
        )
    return LogSettings(
        json_logs=None if log_format == "" else log_format == "json",
        level=level,
        service=env.get("SERVICE_NAME") or LOG_SERVICE_NAME,
        env=env.get("ENV") or "dev",
        git_sha=env.get("GIT_SHA") or None,
    )


def apply_log_settings(settings: LogSettings) -> None:
    """Configure logging for this service: `settings` plus what this repo
    passes to `logging_config.configure` -- its secrets, the loggers to
    quiet."""
    logging_config.configure(
        service=settings.service,
        env=settings.env,
        git_sha=settings.git_sha,
        json_logs=settings.json_logs,
        level=settings.level,
        secret_names=SECRET_VARS,
        quiet_loggers=LOG_QUIET_LOGGERS,
    )
