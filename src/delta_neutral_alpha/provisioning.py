"""Provision a USDC vault for the spot leg, from an empty chain to a vault the
bot can trade through.

Clone from the Fusion factory, grant roles, add the swapper and balance fuses,
grant market substrates, wire the balance dependency graph, register price
sources. The fork sandbox and the mainnet vault run this same sequence; they
differ only in its inputs: price sources, name and symbol.

The signer becomes the vault's owner and holds every role granted here, so one
key both provisions the vault and runs the bot. Custody separation is out of
scope.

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

import re
from dataclasses import dataclass
from typing import TypeVar

from eth_typing import ChecksumAddress
from ipor_fusion import (
    AccessManager,
    AccessManagerAddress,
    Call,
    FusionFactory,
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
    Roles.ALPHA_ROLE,
    Roles.WHITELIST_ROLE,
    # Admin of this role is ATOMIST, so it must be granted after it.
    Roles.PRICE_ORACLE_MIDDLEWARE_MANAGER_ROLE,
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
class Provisioned:
    """The vault stack created, and the gas of every transaction sent, by
    label, in sending order."""

    instance: FusionInstance
    gas_used: dict[str, int]


def provision(
    ctx: Web3Context, *, name: str, symbol: str, price_sources: PriceSources
) -> Provisioned:
    """Clone and configure a vault in one go, owned by and granted to the
    signer."""
    gas_used: dict[str, int] = {}
    instance = clone_vault(ctx, name=name, symbol=symbol, gas_used=gas_used)
    configure_vault(ctx, instance, price_sources, gas_used=gas_used)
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

    vault = PlasmaVault(instance.plasma_vault)
    _send(ctx, "add swapper fuse", vault.add_fuses([hyperevm.SWAPPER_FUSE]), gas_used)
    _send(
        ctx,
        "add swapper balance fuse",
        vault.add_balance_fuse(SWAPPER_MARKET, hyperevm.SWAPPER_BALANCE_FUSE),
        gas_used,
    )
    _send(
        ctx,
        "add ERC20 balance fuse",
        vault.add_balance_fuse(ERC20_MARKET, hyperevm.ERC20_BALANCE_FUSE),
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
        "wire dependency graph",
        vault.update_dependency_balance_graphs(
            [SWAPPER_MARKET], [list(SWAPPER_DEPENDENCIES)]
        ),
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
    ctx: Web3Context, stack: VaultStack, price_sources: PriceSources
) -> list[str]:
    """Read a vault back and list how it differs from what `provision` sets up,
    one problem per entry; empty means it checks out.

    A failed read is a problem too, not an exception, so the caller gets the
    whole picture rather than the first miss. Balance fuses are not checked:
    their only SDK read replays events from block 0, past what public RPCs
    serve. Feed freshness is not checked either: the mainnet USDC feed is a
    hardcoded $1 that reports `updatedAt` 0, and no Fusion contract reads it.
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

    vault = PlasmaVault(stack.plasma_vault)
    fuses = read_or_report("fuses", vault.get_fuses())
    if fuses is not None and hyperevm.SWAPPER_FUSE not in fuses:
        problems.append(f"swapper fuse {hyperevm.SWAPPER_FUSE} not added")

    for name, market, expected in (
        ("swapper", SWAPPER_MARKET, SWAPPER_SUBSTRATES),
        ("ERC20", ERC20_MARKET, ERC20_SUBSTRATES),
    ):
        granted = read_or_report(
            f"{name} substrates", vault.get_market_substrates(market)
        )
        if granted is not None and set(granted) != set(expected):
            missing = sorted("0x" + s.hex() for s in set(expected) - set(granted))
            unexpected = sorted("0x" + s.hex() for s in set(granted) - set(expected))
            problems.append(
                f"{name} substrates: missing {missing}, unexpected {unexpected}"
            )

    dependencies = read_or_report(
        "swapper dependencies", vault.get_dependency_balance_graph(SWAPPER_MARKET)
    )
    if dependencies is not None and list(dependencies) != list(SWAPPER_DEPENDENCIES):
        problems.append(
            f"swapper market depends on {dependencies},"
            f" expected {list(SWAPPER_DEPENDENCIES)}"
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

    return problems
