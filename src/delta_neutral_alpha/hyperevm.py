"""HyperEVM (chain 999) addresses.

All values verified on-chain (getter probes / bytecode fingerprints /
Morpho API cross-checks); fuse market bindings read via ``MARKET_ID()``.

Chain facts, not configuration: the service reads them from here rather than
from the environment, because an operator retyping a token address into a
`.env` is a way to lose money that no amount of validation catches.
"""

from ipor_fusion import parse_checksum_address, parse_fuse_address
from ipor_fusion.hypercore import HyperCoreAsset
from web3 import Web3

# IPOR Fusion deployment (team registry, verified on-chain)
FUSION_FACTORY = Web3.to_checksum_address("0x6bBc827F34b4e862d15215ABd4AC0E3886181665")
SWAPPER_FUSE = parse_fuse_address("0xf7B343351bDD33E9Ec09f7ad4051887281779c69")
SWAPPER_BALANCE_FUSE = parse_fuse_address("0x139dc435B3023Afb75FB1ffD1064481e68Ccba19")
ERC20_BALANCE_FUSE = parse_fuse_address("0x57d317872297deC31B95d52EB1a889f0Bfe85c2F")

# Hyper Core market (55): the official deployment in ipor-abi, bytecode checked
# against the contracts' source 2026-10-23. Not the send and builder-fee fuses:
# the strategy neither sends from Core nor pays a builder.
HYPERCORE_BALANCE_FUSE = parse_fuse_address(
    "0xbEd25202529DCD2a05f7D8944B10779b6dbc6Fa6"
)
HYPERCORE_DEPOSIT_FUSE = parse_fuse_address(
    "0x5DBB60251Ff1F4BD57394976F4526987d05d1eB6"
)
HYPERCORE_MARGIN_FUSE = parse_fuse_address("0xE7e8a7D15e4eb558B953d91c602EFfDbE913959e")
HYPERCORE_ORDER_FUSE = parse_fuse_address("0x96f97c088E9610A036a2738B004DF04Ee9Cf17a2")
# Unused by the bot, but the only way to unstick a resting order.
HYPERCORE_CANCEL_FUSE = parse_fuse_address("0xdbf6833211A41B2edD5575e639E2Bb5C6dea6fD8")
# Market 55's pre-hooks, same deployment: capital flow on the share-priced
# deposit and exit selectors, pending action on execute and
# updateMarketsBalances.
HYPERCORE_CAPITAL_FLOW_PRE_HOOK = parse_checksum_address(
    "0xbA999E8b50bDC2672CcE13A1F896aaD7Dc5BE547"
)
HYPERCORE_PENDING_ACTION_PRE_HOOK = parse_checksum_address(
    "0xd240690cf7C41dDD75863c4b4a9358ea62B20c85"
)

# BTC's asset id on Core's native perp dex, in orders and in substrates alike.
BTC_PERP_ASSET = HyperCoreAsset(0)

# Tokens
USDC = Web3.to_checksum_address("0xb88339CB7199b77E23DB6E890353E22632Ba630f")
UBTC = Web3.to_checksum_address("0x9FDBdA0A5e284c32744D2f17Ee5c74B284993463")
WHYPE = Web3.to_checksum_address("0x5555555555555555555555555555555555555555")

USDC_DECIMALS = 6
UBTC_DECIMALS = 8
WHYPE_DECIMALS = 18

# Project X (Uniswap V3 fork) — deepest UBTC liquidity on HyperEVM;
# route USDC -0.05%-> WHYPE -0.3%-> UBTC
PROJECTX_ROUTER = Web3.to_checksum_address("0x1ebdfc75fFE3bA3De61e7138A3e8706aC841Af9b")
PROJECTX_FACTORY = Web3.to_checksum_address(
    "0xFf7B3e8c00e57ea31477c32A5B52a58Eea47b072"
)

# Which fee tier holds the liquidity is empirical, not derivable: a V3 pool is
# one per (tokenA, tokenB, fee), and the same pair at another tier can be dust.
# Read on-chain 2026-07-14, re-checked 2026-08-18. Re-verify before raising
# trade size — liquidity migrates between tiers.
FEE_USDC_WHYPE = 500  # 0.05%
FEE_WHYPE_UBTC = 3000  # 0.30%

# Vault-side slippage cap for the swapper market (WAD, 1e16 = 1%)
SLIPPAGE_WAD = 10**16

# Chain id of HyperEVM mainnet; our anvil fork keeps it too.
CHAIN_ID = 999

# Mainnet price feeds, AggregatorV3-shaped, read by a vault's own price
# manager. USDC: a fixed $1, the source two production Fusion vaults use.
# UBTC: RedStone's push feed, the base feed of Morpho's UBTC/USDT0 market
# (8 decimals). Read on-chain 2026-09-28. The fork tests stub their own.
USDC_PRICE_FEED = Web3.to_checksum_address("0x2bB010b50dC49173a55EB75DC0B1de21e668C1f9")
UBTC_PRICE_FEED = Web3.to_checksum_address("0x7d05cd5159f38694a7d4dbf58957146a63c8ad5a")
