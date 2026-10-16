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
provisioned completely.
"""

from __future__ import annotations

from dataclasses import dataclass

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


@dataclass(frozen=True, slots=True)
class PriceSources:
    """Chainlink-style feeds the vault's own price manager reads."""

    usdc: ChecksumAddress
    ubtc: ChecksumAddress


@dataclass(frozen=True, slots=True)
class Provisioned:
    """The vault stack created, and the gas of every transaction sent, by
    label, in sending order."""

    instance: FusionInstance
    gas_used: dict[str, int]


def plain_substrate(address: str) -> bytes:
    """Untyped substrate format: the address left-padded to bytes32."""
    return b"\x00" * 12 + bytes.fromhex(address.removeprefix("0x"))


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
        vault.grant_market_substrates(
            SWAPPER_MARKET,
            [
                UniversalTokenSwapperSubstrates.token(hyperevm.USDC),
                UniversalTokenSwapperSubstrates.token(hyperevm.UBTC),
                UniversalTokenSwapperSubstrates.target(hyperevm.USDC),
                # UBTC as a target too: the fuse validates every *targets[i]*
                # entry against Target substrates specifically (not Token), and
                # a decrease (UBTC -> USDC) batch's first call is
                # UBTC.approve(router, amount) -- so UBTC must be granted here,
                # not just as a swap Token.
                UniversalTokenSwapperSubstrates.target(hyperevm.UBTC),
                UniversalTokenSwapperSubstrates.target(hyperevm.PROJECTX_ROUTER),
                UniversalTokenSwapperSubstrates.slippage(hyperevm.SLIPPAGE_WAD),
            ],
        ),
    )
    send(
        "grant ERC20 substrates",
        vault.grant_market_substrates(
            ERC20_MARKET,
            [plain_substrate(hyperevm.USDC), plain_substrate(hyperevm.UBTC)],
        ),
    )
    send(
        "wire dependency graph",
        vault.update_dependency_balance_graphs([SWAPPER_MARKET], [[ERC20_MARKET]]),
    )

    # Last, so that a priced UBTC means every step above landed.
    price_manager = PriceOracleMiddlewareManager(ctx, instance.price_manager)
    send(
        "register price sources",
        price_manager.set_assets_price_sources(
            [hyperevm.USDC, hyperevm.UBTC],
            [price_sources.usdc, price_sources.ubtc],
        ),
    )

    return Provisioned(instance=instance, gas_used=gas_used)
