"""Shared constants for the test sandbox."""

from web3 import Web3

# anvil's well-known dev account #0 — the one canonical throwaway key for
# every sandbox path (tests now, compose entrypoint later); pre-funded with
# gas token by anvil on forks.
TEST_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_WALLET = Web3.to_checksum_address("0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266")

HYPEREVM_CHAIN_ID = 999

# Morpho Blue core: holds several million USDC + dozens of UBTC across its
# markets — the account the fork fixtures impersonate to fund themselves.
# A sandbox detail rather than a chain fact: only the fixtures name it, and
# impersonation has no meaning off a fork.
WHALE = Web3.to_checksum_address("0x68e37dE8d93d3496ae143F2E900490f6280C57cD")
