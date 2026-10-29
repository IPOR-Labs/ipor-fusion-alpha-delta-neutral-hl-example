"""Provision a USDC vault for both legs, from an empty chain to a vault the
bot can trade through: the spot leg's swapper and the hedge's Hyper Core
market (55), where the vault is its own Core account.

Clone from the Fusion factory, grant roles, add the swapper, Hyper Core and
balance fuses, grant market substrates, wire the balance dependency graph and
the Hyper Core pre-hooks, register price sources. The fork sandbox and the
mainnet vault run this same sequence; they differ only in its inputs: price
sources, name, symbol and the Hyper Core guards (`HyperCoreGuards`).

The signer becomes the vault's owner and holds every role granted here, so one
key both provisions the vault and runs the bot; the vault also holds
UPDATE_MARKETS_BALANCES, for the Hyper Core capital-flow pre-hook. Custody
separation is out of scope.

On mainnet the clone needs the signer's big-block flag: it deploys the whole
vault stack (~9M gas) and HyperEVM's small blocks cap at 3M. Everything after
it fits a small block, and the flag should be off again before the bot runs,
since it routes every transaction from that key into the ~1/min big blocks.

Not resumable. A vault can be neither deleted nor renamed, so a run that fails
part-way leaves a half-provisioned one behind, and rerunning clones a fresh
vault. Price sources are registered last: a vault that prices UBTC was
provisioned completely. `verify` reads a vault back and reports what differs.

`provision` runs `clone_vault` and then `configure_vault`. They are separate
functions so that a caller can act between the two: on mainnet only the clone
needs a big block, so the signer's big-block flag goes off after it and before
the rest.
"""

from __future__ import annotations

import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TypeVar

from eth_typing import ChecksumAddress
from ipor_fusion import (
    AccessManager,
    AccessManagerAddress,
    Call,
    FusionFactory,
    FuseAddress,
    FusionInstance,
    IporFusionMarkets,
    MarketId,
    OracleMappingReader,
    Period,
    PlasmaVault,
    PlasmaVaultAddress,
    PriceOracleMiddlewareManager,
    Roles,
    UniversalTokenSwapperSubstrates,
    Web3Context,
    decode_substrate,
)
from ipor_fusion.hypercore import (
    HYPERCORE_MARKET,
    USD6_DECIMALS,
    USDC_TOKEN_INDEX,
    HyperCoreConfigKey,
    HyperCorePreHookWiring,
    HyperCoreSubstrates,
)
from web3.types import TxReceipt

from delta_neutral_alpha import hyperevm
from delta_neutral_alpha.logging_config import URLLIB3_URL_PATH

SWAPPER_MARKET = MarketId(IporFusionMarkets.UNIVERSAL_TOKEN_SWAPPER_V2)
ERC20_MARKET = MarketId(IporFusionMarkets.ERC20_VAULT_BALANCE)
NO_DELAY = Period(0)

GRANTED_ROLES = (
    Roles.ATOMIST_ROLE,
    Roles.FUSE_MANAGER_ROLE,
    Roles.PRE_HOOKS_MANAGER_ROLE,
    Roles.ALPHA_ROLE,
    Roles.WHITELIST_ROLE,
    # PRICE_ORACLE_MIDDLEWARE_MANAGER and UPDATE_MARKETS_BALANCES are
    # administered by ATOMIST, so they must be granted after it. The second is
    # for the bot's refresh of market 55 in a tick that sends no order.
    Roles.PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE,
    Roles.UPDATE_MARKETS_BALANCES_ROLE,
)


def plain_substrate(address: str) -> bytes:
    """Untyped substrate format: the address left-padded to bytes32."""
    return b"\x00" * 12 + bytes.fromhex(address.removeprefix("0x"))


SWAPPER_SUBSTRATES = (
    UniversalTokenSwapperSubstrates.token(hyperevm.USDC),
    UniversalTokenSwapperSubstrates.token(hyperevm.UBTC),
    UniversalTokenSwapperSubstrates.target(hyperevm.USDC),
    # UBTC as a target too: the fuse validates every *targets[i]* entry against
    # Target substrates specifically (not Token), and a decrease (UBTC -> USDC)
    # batch's first call is UBTC.approve(router, amount) -- so UBTC must be
    # granted here, not just as a swap Token.
    UniversalTokenSwapperSubstrates.target(hyperevm.UBTC),
    UniversalTokenSwapperSubstrates.target(hyperevm.PROJECTX_ROUTER),
    UniversalTokenSwapperSubstrates.slippage(hyperevm.SLIPPAGE_WAD),
)
ERC20_SUBSTRATES = (plain_substrate(hyperevm.USDC), plain_substrate(hyperevm.UBTC))
SWAPPER_DEPENDENCIES = (ERC20_MARKET,)

HYPERCORE_FUSES = (
    hyperevm.HYPERCORE_DEPOSIT_FUSE,
    hyperevm.HYPERCORE_MARGIN_FUSE,
    hyperevm.HYPERCORE_ORDER_FUSE,
    hyperevm.HYPERCORE_CANCEL_FUSE,
)
FUSES = (hyperevm.SWAPPER_FUSE, *HYPERCORE_FUSES)
# Core's USDC, priced through the EVM token; the deposit fuse checks it against
# CoreDepositWallet.token() on every deposit.
HYPERCORE_SPOT_TOKEN = HyperCoreSubstrates.spot_token(USDC_TOKEN_INDEX, hyperevm.USDC)
HYPERCORE_PRE_HOOKS = HyperCorePreHookWiring(
    capital_flow_hook=hyperevm.HYPERCORE_CAPITAL_FLOW_PRE_HOOK,
    pending_action_hook=hyperevm.HYPERCORE_PENDING_ACTION_PRE_HOOK,
)
# Market 55 values the Core account only; the USDC it moves leaves or reaches
# the vault's EVM balance, which market 7 holds.
HYPERCORE_DEPENDENCIES = (ERC20_MARKET,)
# Each market's balance fuse: what `configure_vault` adds, and what
# `vault-admin` values a market by.
BALANCE_FUSES: dict[MarketId, FuseAddress] = {
    SWAPPER_MARKET: hyperevm.SWAPPER_BALANCE_FUSE,
    ERC20_MARKET: hyperevm.ERC20_BALANCE_FUSE,
    HYPERCORE_MARKET: hyperevm.HYPERCORE_BALANCE_FUSE,
}

USD6 = 10**USD6_DECIMALS
# One step plus the mark's drift between sizing and admission. Covers a buy's
# limit price too: a reducing buy is admitted at mark x (1 + PERP_SLIPPAGE_BPS),
# below 2 steps for any slippage config accepts.
ORDER_CAP_STEPS = 2
# NavJumpFloorUsd6 is V / NAV_JUMP_FLOOR_DIVISOR: the contracts' README asks
# for 0.5-1 % of the expected TVL.
NAV_JUMP_FLOOR_DIVISOR = 100


def order_cap_usd6(max_step_usd: Decimal) -> int:
    """The smallest per-order cap that admits a full step: `ORDER_CAP_STEPS`
    steps of `max_step_usd`, in USD with 6 decimals, rounded up."""
    return math.ceil(ORDER_CAP_STEPS * max_step_usd * USD6)


@dataclass(frozen=True, slots=True)
class HyperCoreGuards:
    """The limits granted to market 55, in USD with 6 decimals.

    Two numbers determine them all: `expected_tvl_usd6` (V, the TVL the vault
    is provisioned for) caps the BTC position and one margin transfer, and
    sets the NAV-jump floor at V / `NAV_JUMP_FLOOR_DIVISOR`; `max_order_usd6`
    caps one BTC order
    (`order_cap_usd6` of the bot's step), at most the position cap. Every
    other config key keeps its default. `read_back` recovers both from a
    granted set, so `verify` needs neither."""

    expected_tvl_usd6: int
    max_order_usd6: int

    def __post_init__(self) -> None:
        if self.expected_tvl_usd6 < USD6:
            # A sanity floor against a mistyped V, well above where the
            # NAV-jump floor would round to its "unset" value, 0.
            raise ValueError(
                f"expected TVL must be at least $1, got {self.expected_tvl_usd6} USD6"
            )
        if self.max_order_usd6 <= 0:
            raise ValueError(f"order cap must be positive, got {self.max_order_usd6}")
        if self.max_order_usd6 > self.expected_tvl_usd6:
            raise ValueError(
                f"order cap {self.max_order_usd6} USD6 is above the position cap"
                f" {self.expected_tvl_usd6} USD6"
            )
        # The SDK range-checks each field as it encodes: refuse here, before
        # provisioning sends anything, not after the clone.
        self.substrates()

    @property
    def nav_jump_floor_usd6(self) -> int:
        return self.expected_tvl_usd6 // NAV_JUMP_FLOOR_DIVISOR

    def substrates(self) -> tuple[bytes, ...]:
        """Market 55's whole substrate set: USDC as the one Core spot token,
        the BTC perp with its caps, and the two required config keys."""
        btc = hyperevm.BTC_PERP_ASSET
        return (
            HYPERCORE_SPOT_TOKEN,
            HyperCoreSubstrates.perp_market(btc, self.max_order_usd6),
            HyperCoreSubstrates.perp_position_cap(btc, self.expected_tvl_usd6),
            HyperCoreSubstrates.config(
                HyperCoreConfigKey.MAX_USD_CLASS_TRANSFER_USD6, self.expected_tvl_usd6
            ),
            HyperCoreSubstrates.config(
                HyperCoreConfigKey.NAV_JUMP_FLOOR_USD6, self.nav_jump_floor_usd6
            ),
        )

    @classmethod
    def read_back(cls, granted: Sequence[bytes]) -> HyperCoreGuards:
        """The guards `granted` was built from: V from its BTC PerpPositionCap,
        the order cap from its BTC PerpMarket. `ValueError`, saying why, if it
        does not hold exactly one of each, or if they decode to values
        `__post_init__` refuses. Says nothing about the rest of `granted`:
        compare it with `substrates()`."""
        btc = str(hyperevm.BTC_PERP_ASSET)
        order_caps: list[int] = []
        position_caps: list[int] = []
        for raw in granted:
            info = decode_substrate(raw, HYPERCORE_MARKET)
            if info.is_error or info.extra.get("asset") != btc:
                continue
            if info.type_label == "PERP_MARKET":
                order_caps.append(int(info.extra["max_notional_usd6"]))
            elif info.type_label == "PERP_POSITION_CAP":
                position_caps.append(int(info.extra["max_position_notional_usd6"]))
        for name, found in (
            ("BTC PerpMarket", order_caps),
            ("BTC PerpPositionCap", position_caps),
        ):
            if len(found) != 1:
                raise ValueError(f"expected one {name}, found {len(found)}")
        return cls(expected_tvl_usd6=position_caps[0], max_order_usd6=order_caps[0])


@dataclass(frozen=True, slots=True)
class PriceSources:
    """Chainlink-style feeds the vault's own price manager reads."""

    usdc: ChecksumAddress
    ubtc: ChecksumAddress

    def by_symbol(self) -> dict[str, tuple[ChecksumAddress, ChecksumAddress]]:
        """(asset, source) per asset symbol."""
        return {"USDC": (hyperevm.USDC, self.usdc), "UBTC": (hyperevm.UBTC, self.ubtc)}


@dataclass(frozen=True, slots=True)
class VaultStack:
    """The contracts of a vault stack that `verify` reads.

    A `FusionInstance` names all of them but can only be decoded from the clone
    receipt; this can also be rebuilt later from two addresses. The price
    manager is not read back from the vault, since the vault's middleware
    address is what `verify` checks it against."""

    plasma_vault: PlasmaVaultAddress
    access_manager: AccessManagerAddress
    price_manager: ChecksumAddress

    @classmethod
    def from_instance(cls, instance: FusionInstance) -> VaultStack:
        """The three addresses `verify` needs, from a decoded clone receipt."""
        return cls(
            plasma_vault=instance.plasma_vault,
            access_manager=instance.access_manager,
            price_manager=instance.price_manager,
        )

    @classmethod
    def read(
        cls,
        ctx: Web3Context,
        plasma_vault: PlasmaVaultAddress,
        price_manager: ChecksumAddress,
    ) -> VaultStack:
        """The stack of an existing vault, reading its access manager from the
        vault; the price manager is taken as given, see the class docstring."""
        access_manager = PlasmaVault(plasma_vault).get_access_manager_address()
        return cls(
            plasma_vault=plasma_vault,
            access_manager=access_manager.call(ctx),
            price_manager=price_manager,
        )


@dataclass(frozen=True, slots=True)
class Verification:
    """What `verify` found: every problem, none when the vault checks out, and
    the Hyper Core guards it read back, None if they could not be."""

    problems: list[str]
    guards: HyperCoreGuards | None


@dataclass(frozen=True, slots=True)
class Provisioned:
    """The vault stack created, and the gas of every transaction sent, by
    label, in sending order."""

    instance: FusionInstance
    gas_used: dict[str, int]


def provision(
    ctx: Web3Context,
    *,
    name: str,
    symbol: str,
    price_sources: PriceSources,
    guards: HyperCoreGuards,
) -> Provisioned:
    """Clone and configure a vault in one go, owned by and granted to the
    signer."""
    gas_used: dict[str, int] = {}
    instance = clone_vault(ctx, name=name, symbol=symbol, gas_used=gas_used)
    configure_vault(ctx, instance, price_sources, guards, gas_used=gas_used)
    return Provisioned(instance=instance, gas_used=gas_used)


def clone_vault(
    ctx: Web3Context, *, name: str, symbol: str, gas_used: dict[str, int]
) -> FusionInstance:
    """Deploy the vault stack, owned by the signer; the one transaction that
    needs a big block on mainnet. Records its gas in `gas_used`."""
    owner = _require_signer(ctx)
    factory = FusionFactory(hyperevm.FUSION_FACTORY)
    # From the receipt rather than a `.call(ctx)` preview: a clone by anyone else
    # landing in between would shift the previewed CREATE addresses.
    return factory.decode_clone_receipt(
        _send(
            ctx,
            "clone",
            factory.clone(
                asset_name=name,
                asset_symbol=symbol,
                underlying_token=hyperevm.USDC,
                redemption_delay_seconds=NO_DELAY,
                owner=owner,
            ),
            gas_used,
        )
    )


def configure_vault(
    ctx: Web3Context,
    instance: FusionInstance,
    price_sources: PriceSources,
    guards: HyperCoreGuards,
    *,
    gas_used: dict[str, int],
) -> None:
    """Everything after the clone, each transaction small-block sized.
    Records the gas of each in `gas_used`, by label, in sending order."""
    owner = _require_signer(ctx)

    access_manager = AccessManager(instance.access_manager)
    for role in GRANTED_ROLES:
        _send(
            ctx,
            f"grant {role.name}",
            access_manager.grant_role(role, owner, NO_DELAY),
            gas_used,
        )
    # The capital-flow hook refreshes market 55 through the vault's own
    # updateMarketsBalances: without this role, held with no delay, every
    # deposit and exit reverts.
    _send(
        ctx,
        f"grant {Roles.UPDATE_MARKETS_BALANCES_ROLE.name} to the vault",
        access_manager.grant_role(
            Roles.UPDATE_MARKETS_BALANCES_ROLE, instance.plasma_vault, NO_DELAY
        ),
        gas_used,
    )

    vault = PlasmaVault(instance.plasma_vault)
    _send(ctx, "add fuses", vault.add_fuses(FUSES), gas_used)
    _send(
        ctx,
        "add swapper balance fuse",
        vault.add_balance_fuse(SWAPPER_MARKET, BALANCE_FUSES[SWAPPER_MARKET]),
        gas_used,
    )
    _send(
        ctx,
        "add ERC20 balance fuse",
        vault.add_balance_fuse(ERC20_MARKET, BALANCE_FUSES[ERC20_MARKET]),
        gas_used,
    )
    _send(
        ctx,
        "add Hyper Core balance fuse",
        vault.add_balance_fuse(HYPERCORE_MARKET, BALANCE_FUSES[HYPERCORE_MARKET]),
        gas_used,
    )
    _send(
        ctx,
        "grant swapper substrates",
        vault.grant_market_substrates(SWAPPER_MARKET, list(SWAPPER_SUBSTRATES)),
        gas_used,
    )
    _send(
        ctx,
        "grant ERC20 substrates",
        vault.grant_market_substrates(ERC20_MARKET, list(ERC20_SUBSTRATES)),
        gas_used,
    )
    _send(
        ctx,
        "grant Hyper Core substrates",
        vault.grant_market_substrates(HYPERCORE_MARKET, list(guards.substrates())),
        gas_used,
    )
    _send(
        ctx,
        "wire dependency graph",
        vault.update_dependency_balance_graphs(
            [SWAPPER_MARKET, HYPERCORE_MARKET],
            [list(SWAPPER_DEPENDENCIES), list(HYPERCORE_DEPENDENCIES)],
        ),
        gas_used,
    )
    _send(
        ctx,
        "wire Hyper Core pre-hooks",
        HYPERCORE_PRE_HOOKS.set_pre_hook_implementations(vault),
        gas_used,
    )

    # Last, so that a priced UBTC means every step above landed.
    price_manager = PriceOracleMiddlewareManager(instance.price_manager)
    pairs = price_sources.by_symbol().values()
    _send(
        ctx,
        "register price sources",
        price_manager.set_assets_price_sources(
            [asset for asset, _ in pairs], [source for _, source in pairs]
        ),
        gas_used,
    )


def _require_signer(ctx: Web3Context) -> ChecksumAddress:
    """The signer's address; `ValueError` if `ctx` cannot sign."""
    if ctx.signer is None:
        raise ValueError("provisioning sends transactions; ctx needs a signer")
    return ctx.signer


def _send(
    ctx: Web3Context, label: str, call: Call, gas_used: dict[str, int]
) -> TxReceipt:
    """Send `call`, recording its gas in `gas_used` under `label`."""
    receipt = call.send(ctx)
    gas_used[label] = receipt["gasUsed"]
    return receipt


def scrub_urls(text: str) -> str:
    """`text` with every http(s) URL masked: an RPC URL may carry an API key.

    The path-only form urllib3 writes is masked too, quoted or not."""
    text = re.sub(r"https?://\S+", "<url>", text)
    return URLLIB3_URL_PATH.sub(r"url: \g<quote><path>", text)


T = TypeVar("T")


def verify(
    ctx: Web3Context,
    stack: VaultStack,
    price_sources: PriceSources,
    *,
    max_step_usd: Decimal,
) -> Verification:
    """Read a vault back and list how it differs from what `provision` sets up,
    one problem per entry; no problems means it checks out.

    The Hyper Core guards are read back from the vault
    (`HyperCoreGuards.read_back`) rather than given, so a wrong V passes as
    long as the guards agree with each other; the result carries them, for
    the caller to show. The order cap is checked against `max_step_usd`, the
    bot's `MAX_STEP_USD`: a cap below a full step would revert its orders.
    Without readable guards, only the part of market 55 that does not depend
    on them (the USDC spot token) is compared.

    A failed read is a problem too, not an exception, so the caller gets the
    whole picture rather than the first miss. Feed freshness is not checked:
    the mainnet USDC feed is a hardcoded $1 that reports `updatedAt` 0, and no
    Fusion contract reads it.
    """
    owner = ctx.signer
    if owner is None:
        raise ValueError("verify checks the signer's roles; ctx needs a signer")
    problems: list[str] = []

    def read_or_report(label: str, call: Call[T]) -> T | None:
        """The call's result, or None after appending its failure, URLs
        scrubbed, to `problems`."""
        try:
            return call.call(ctx)
        except Exception as exc:
            message = scrub_urls(str(exc))
            problems.append(f"{label}: read failed: {type(exc).__name__}: {message}")
            return None

    access_manager = AccessManager(stack.access_manager)
    for role in GRANTED_ROLES:
        status = read_or_report(role.name, access_manager.has_role(role, owner))
        if status is not None and not status.is_member:
            problems.append(f"{owner} lacks {role.name}")
    vault_role = Roles.UPDATE_MARKETS_BALANCES_ROLE
    status = read_or_report(
        f"vault's {vault_role.name}",
        access_manager.has_role(vault_role, stack.plasma_vault),
    )
    if status is not None:
        if not status.is_member:
            problems.append(f"vault {stack.plasma_vault} lacks {vault_role.name}")
        elif status.execution_delay != NO_DELAY:
            problems.append(
                f"vault {stack.plasma_vault} holds {vault_role.name} with an"
                f" execution delay of {status.execution_delay} s, expected 0"
            )

    vault = PlasmaVault(stack.plasma_vault)
    for selector, expected_hook in zip(
        HYPERCORE_PRE_HOOKS.selectors, HYPERCORE_PRE_HOOKS.implementations, strict=True
    ):
        label = f"pre-hook of 0x{selector.hex()}"
        hook = read_or_report(label, vault.get_pre_hook_implementation(selector))
        if hook is not None and hook != expected_hook:
            problems.append(f"{label} is {hook}, expected {expected_hook}")
    fuses = read_or_report("fuses", vault.get_fuses())
    if fuses is not None:
        for fuse in FUSES:
            if fuse not in fuses:
                problems.append(f"fuse {fuse} not added")

    def compare_substrates(
        name: str, granted: Sequence[bytes], expected: Sequence[bytes]
    ) -> None:
        """Append the difference of two substrate sets, if any, to `problems`."""
        if set(granted) != set(expected):
            missing = sorted("0x" + s.hex() for s in set(expected) - set(granted))
            unexpected = sorted("0x" + s.hex() for s in set(granted) - set(expected))
            problems.append(
                f"{name} substrates: missing {missing}, unexpected {unexpected}"
            )

    for name, market, expected in (
        ("swapper", SWAPPER_MARKET, SWAPPER_SUBSTRATES),
        ("ERC20", ERC20_MARKET, ERC20_SUBSTRATES),
    ):
        granted = read_or_report(
            f"{name} substrates", vault.get_market_substrates(market)
        )
        if granted is not None:
            compare_substrates(name, granted, expected)

    guards: HyperCoreGuards | None = None
    hypercore_granted = read_or_report(
        "Hyper Core substrates", vault.get_market_substrates(HYPERCORE_MARKET)
    )
    if hypercore_granted is not None:
        try:
            guards = HyperCoreGuards.read_back(hypercore_granted)
        except ValueError as exc:
            problems.append(f"Hyper Core substrates: no guards to read back: {exc}")
            if HYPERCORE_SPOT_TOKEN not in hypercore_granted:
                problems.append(
                    f"Hyper Core substrates: missing the USDC spot token"
                    f" 0x{HYPERCORE_SPOT_TOKEN.hex()}"
                )
        else:
            required = order_cap_usd6(max_step_usd)
            if guards.max_order_usd6 < required:
                problems.append(
                    f"BTC order cap {guards.max_order_usd6} USD6 is below"
                    f" {ORDER_CAP_STEPS} x MAX_STEP_USD ({required} USD6)"
                )
            compare_substrates("Hyper Core", hypercore_granted, guards.substrates())

    for name, market in (
        ("swapper", SWAPPER_MARKET),
        ("ERC20", ERC20_MARKET),
        ("Hyper Core", HYPERCORE_MARKET),
    ):
        fuse = BALANCE_FUSES[market]
        supported = read_or_report(
            f"{name} balance fuse", vault.is_balance_fuse_supported(market, fuse)
        )
        if supported is not None and not supported:
            problems.append(f"{name} market's balance fuse is not {fuse}")

    for name, market, expected_dependencies in (
        ("swapper", SWAPPER_MARKET, SWAPPER_DEPENDENCIES),
        ("Hyper Core", HYPERCORE_MARKET, HYPERCORE_DEPENDENCIES),
    ):
        dependencies = read_or_report(
            f"{name} dependencies", vault.get_dependency_balance_graph(market)
        )
        if dependencies is not None and list(dependencies) != list(
            expected_dependencies
        ):
            problems.append(
                f"{name} market depends on {dependencies},"
                f" expected {list(expected_dependencies)}"
            )

    # The swapper fuse reads PlasmaVaultLib.getPriceOracleMiddleware() for its
    # USD value cap. If that were the global middleware rather than this
    # vault's manager, our feeds would be registered where nothing reads them.
    middleware = read_or_report(
        "price oracle middleware", vault.get_price_oracle_middleware_address()
    )
    if middleware is not None and middleware != stack.price_manager:
        problems.append(
            f"vault prices through {middleware},"
            f" not its own price manager {stack.price_manager}"
        )

    price_manager = PriceOracleMiddlewareManager(stack.price_manager)
    # Revert-safe feed probes that return None and drop the cause: the SDK
    # exposes no public AggregatorV3 wrapper to put through `read`.
    feeds = OracleMappingReader(ctx, stack.price_manager)
    expected_sources = price_sources.by_symbol()
    configured = read_or_report(
        "configured assets", price_manager.get_configured_assets()
    )
    expected_assets = {asset for asset, _ in expected_sources.values()}
    if configured is not None and set(configured) != expected_assets:
        problems.append(
            f"price manager overrides {sorted(configured)},"
            f" expected {sorted(expected_assets)}"
        )
    for symbol, (asset, source) in expected_sources.items():
        registered = read_or_report(
            f"{symbol} price source", price_manager.get_source_of_asset_price(asset)
        )
        if registered is not None and registered != source:
            problems.append(f"{symbol} price source is {registered}, expected {source}")
        if feeds.feed_decimals(source) is None:
            problems.append(f"{symbol} feed {source} does not answer decimals()")
        round_data = feeds.feed_latest_round_data(source)
        if round_data is None:
            problems.append(f"{symbol} feed {source} does not answer latestRoundData()")
        elif round_data[1] <= 0:
            problems.append(f"{symbol} feed {source} answers {round_data[1]}")
        price = read_or_report(f"{symbol} price", price_manager.get_asset_price(asset))
        if price is not None and price.amount <= 0:
            problems.append(f"{symbol} priced at {price.amount}")

    return Verification(problems=problems, guards=guards)
