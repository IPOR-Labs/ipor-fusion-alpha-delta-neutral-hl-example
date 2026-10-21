"""HyperEVM (chain 999) addresses.

All values verified on-chain (getter probes / bytecode fingerprints /
Morpho API cross-checks); fuse market bindings read via ``MARKET_ID()``.

Chain facts, not configuration: the service reads them from here rather than
from the environment, because an operator retyping a token address into a
`.env` is a way to lose money that no amount of validation catches.
"""

from ipor_fusion import parse_fuse_address
from web3 import Web3

# IPOR Fusion deployment (team registry, verified on-chain)
FUSION_FACTORY = Web3.to_checksum_address("0x6bBc827F34b4e862d15215ABd4AC0E3886181665")
SWAPPER_FUSE = parse_fuse_address("0xf7B343351bDD33E9Ec09f7ad4051887281779c69")
SWAPPER_BALANCE_FUSE = parse_fuse_address("0x139dc435B3023Afb75FB1ffD1064481e68Ccba19")
ERC20_BALANCE_FUSE = parse_fuse_address("0x57d317872297deC31B95d52EB1a889f0Bfe85c2F")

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
