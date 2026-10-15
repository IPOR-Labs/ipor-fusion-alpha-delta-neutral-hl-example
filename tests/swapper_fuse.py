"""Reads for `UniversalTokenSwapperFuse` that the SDK's `Fuse` wrapper doesn't
expose — `Fuse` is a stateless encoder, not a `ContractWrapper`, so it has no
read surface at all.

Test-only — never import outside ``tests/``.
"""

from __future__ import annotations

from eth_typing import ChecksumAddress
from ipor_fusion.core.context import Web3Context
from ipor_fusion.core.contract import Call, ContractWrapper
from web3 import Web3


class UniversalTokenSwapperFuseView(ContractWrapper):
    def executor(self) -> Call[ChecksumAddress]:
        # public immutable EXECUTOR, set in the fuse's constructor — one per
        # fuse deployment, shared by every vault using it. Nothing to deploy
        # or bootstrap; just read it.
        return self._view(
            "EXECUTOR()", output_types=["address"], decoder=Web3.to_checksum_address
        )


def read_executor(ctx: Web3Context, fuse: ChecksumAddress) -> ChecksumAddress:
    return UniversalTokenSwapperFuseView(ctx, fuse).executor().call()
