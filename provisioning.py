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
vault stack (~9M gas) and HyperEVM's small blocks cap near 2M. Everything after
it fits a small block, and the flag should be off again before the bot runs,
since it routes every transaction from that key into the ~1/min big blocks.

Not resumable. A vault can be neither deleted nor renamed, so a run that fails
part-way leaves a half-provisioned one behind, and rerunning clones a fresh
vault. Price sources are registered last: a vault that prices UBTC was
provisioned completely. `verify` reads a vault back and reports what differs.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import TypeVar

from eth_typing import ChecksumAddress
from ipor_fusion import (
    AccessManager,
    Call,
    IporFusionMarkets,
    PlasmaVault,
    PriceOracleMiddlewareManager,
    Roles,
    UniversalTokenSwapperSubstrates,
    Web3Context,
)
from ipor_fusion.core.fusion_factory import FusionFactory, FusionInstance
from ipor_fusion.readers.oracle_mapping import OracleMappingReader
from ipor_fusion.types import MarketId, Period
from web3.types import TxReceipt

import hyperevm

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
class Provisioned:
    """The vault stack created, and the gas of every transaction sent, by
    label, in sending order."""

    instance: FusionInstance
    gas_used: dict[str, int]


def provision(
    ctx: Web3Context, *, name: str, symbol: str, price_sources: PriceSources
) -> Provisioned:
    owner = ctx.signer
    if owner is None:
        raise ValueError("provisioning sends transactions; ctx needs a signer")
    gas_used: dict[str, int] = {}

    def send(label: str, call: Call) -> TxReceipt:
        receipt = call.send()
        gas_used[label] = receipt["gasUsed"]
        return receipt

    factory = FusionFactory(ctx, hyperevm.FUSION_FACTORY)
    # From the receipt rather than a `.call()` preview: a clone by anyone else
    # landing in between would shift the previewed CREATE addresses.
    instance = factory.decode_clone_receipt(
        send(
            "clone",
            factory.clone(
                asset_name=name,
                asset_symbol=symbol,
                underlying_token=hyperevm.USDC,
                redemption_delay_seconds=NO_DELAY,
                owner=owner,
            ),
        )
    )

    access_manager = AccessManager(ctx, instance.access_manager)
    for role in GRANTED_ROLES:
        send(f"grant {role.name}", access_manager.grant_role(role, owner, NO_DELAY))

    vault = PlasmaVault(ctx, instance.plasma_vault)
    send("add swapper fuse", vault.add_fuses([hyperevm.SWAPPER_FUSE]))
    send(
        "add swapper balance fuse",
        vault.add_balance_fuse(SWAPPER_MARKET, hyperevm.SWAPPER_BALANCE_FUSE),
    )
    send(
        "add ERC20 balance fuse",
        vault.add_balance_fuse(ERC20_MARKET, hyperevm.ERC20_BALANCE_FUSE),
    )
    send(
        "grant swapper substrates",
        vault.grant_market_substrates(SWAPPER_MARKET, list(SWAPPER_SUBSTRATES)),
    )
    send(
        "grant ERC20 substrates",
        vault.grant_market_substrates(ERC20_MARKET, list(ERC20_SUBSTRATES)),
    )
    send(
        "wire dependency graph",
        vault.update_dependency_balance_graphs(
            [SWAPPER_MARKET], [list(SWAPPER_DEPENDENCIES)]
        ),
    )

    # Last, so that a priced UBTC means every step above landed.
    price_manager = PriceOracleMiddlewareManager(ctx, instance.price_manager)
    pairs = price_sources.by_symbol().values()
    send(
        "register price sources",
        price_manager.set_assets_price_sources(
            [asset for asset, _ in pairs], [source for _, source in pairs]
        ),
    )

    return Provisioned(instance=instance, gas_used=gas_used)


def scrub_urls(text: str) -> str:
    """`text` with every http(s) URL masked: an RPC URL may carry an API key."""
    return re.sub(r"https?://\S+", "<url>", text)


T = TypeVar("T")


def verify(
    ctx: Web3Context, instance: FusionInstance, price_sources: PriceSources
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
            return call.call()
        except Exception as exc:
            message = scrub_urls(str(exc))
            problems.append(f"{label}: read failed: {type(exc).__name__}: {message}")
            return None

    access_manager = AccessManager(ctx, instance.access_manager)
    for role in GRANTED_ROLES:
        status = read_or_report(role.name, access_manager.has_role(role, owner))
        if status is not None and not status.is_member:
            problems.append(f"{owner} lacks {role.name}")

    vault = PlasmaVault(ctx, instance.plasma_vault)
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
    if middleware is not None and middleware != instance.price_manager:
        problems.append(
            f"vault prices through {middleware},"
            f" not its own price manager {instance.price_manager}"
        )

    price_manager = PriceOracleMiddlewareManager(ctx, instance.price_manager)
    # Revert-safe feed probes that return None and drop the cause: the SDK
    # exposes no public AggregatorV3 wrapper to put through `read`.
    feeds = OracleMappingReader(ctx, instance.price_manager)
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
