"""Shared constants for the test sandbox."""

from web3 import Web3

# anvil's well-known dev account #0 — the one canonical throwaway key for
# every sandbox path (tests now, compose entrypoint later); pre-funded with
# gas token by anvil on forks.
TEST_PRIVATE_KEY = "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"
TEST_WALLET = Web3.to_checksum_address("0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266")

HYPEREVM_CHAIN_ID = 999
