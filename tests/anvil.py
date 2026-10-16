"""Anvil fork container for integration tests.

Trimmed-down descendant of the SDK's ``AnvilTestContainerStarter``
(removed from ipor-fusion.py in commit 42606b6). Test-only — never
import outside ``tests/``.
"""

from __future__ import annotations

import logging
import time

import requests
from testcontainers.core.container import DockerContainer
from web3 import HTTPProvider, Web3
from web3.types import RPCEndpoint

logger = logging.getLogger(__name__)

# The pinned IPOR foundry image (2024-12) predates anvil's eth_simulateV1
# support (foundry PR #10227), which VaultSimulator needs — use current.
ANVIL_IMAGE = "ghcr.io/foundry-rs/foundry:stable"
ANVIL_HTTP_PORT = 8545


class AnvilForkContainer:
    """Runs anvil in Docker, forking ``fork_url``, with auto-impersonation."""

    def __init__(
        self,
        fork_url: str,
        fork_block_number: int | None = None,
        image: str = ANVIL_IMAGE,
        gas_limit: int = 30_000_000,
    ):
        self._container = DockerContainer(image)
        block_flag = (
            f" --fork-block-number {fork_block_number}" if fork_block_number else ""
        )
        # Generous block gas limit: HyperEVM small blocks allow ~2M gas,
        # too little for e.g. FusionFactory.clone (deploys a vault stack).
        # The foundry image's entrypoint is `sh -c`, hence one quoted string.
        # `exec`: the image's dash would keep anvil a child that never sees
        # `docker stop`'s SIGTERM.
        command = (
            f'"exec anvil --auto-impersonate --host 0.0.0.0'
            f" --gas-limit {gas_limit}"
            f' --fork-url {fork_url}{block_flag}"'
        )
        self._container.with_exposed_ports(ANVIL_HTTP_PORT).with_command(command)

    @property
    def http_url(self) -> str:
        host = self._container.get_container_host_ip()
        port = self._container.get_exposed_port(ANVIL_HTTP_PORT)
        return f"http://{host}:{port}"

    def get_web3(self) -> Web3:
        return Web3(HTTPProvider(self.http_url))

    def set_balance(self, address: str, wei: int) -> None:
        self.get_web3().manager.request_blocking(
            RPCEndpoint("anvil_setBalance"), [address, hex(wei)]
        )

    def set_code(self, address: str, code: bytes) -> None:
        self.get_web3().manager.request_blocking(
            RPCEndpoint("anvil_setCode"), [address, Web3.to_hex(code)]
        )

    def snapshot(self) -> str:
        return self.get_web3().manager.request_blocking(RPCEndpoint("evm_snapshot"), [])

    def revert(self, snapshot_id: str) -> None:
        # evm_revert returns false if the id was already consumed; a silent
        # failure here would leak mutated state into later tests.
        ok = self.get_web3().manager.request_blocking(
            RPCEndpoint("evm_revert"), [snapshot_id]
        )
        if not ok:
            raise RuntimeError(f"evm_revert({snapshot_id}) failed")

    def _wait_ready(self, timeout: int = 60) -> None:
        deadline = time.time() + timeout
        while True:
            try:
                if self.get_web3().eth.block_number > 0:
                    return
            except requests.ConnectionError:
                pass
            if time.time() > deadline:
                raise TimeoutError("anvil endpoint did not become ready in time")
            time.sleep(1)

    def __enter__(self) -> AnvilForkContainer:
        logger.info("starting anvil fork container")
        self._container.start()
        self._wait_ready()
        logger.info("anvil fork ready at %s", self.http_url)
        return self

    def __exit__(self, *_) -> None:  # (exc_type, exc_val, exc_tb) unused
        # testcontainers' stop() is remove(force=True), a SIGKILL; stop
        # gracefully first, so that anvil runs its shutdown (it writes its
        # fork cache only then; 30 s rather than docker's 10, so that a large
        # cache is not cut off mid-write).
        try:
            self._container.get_wrapped_container().stop(timeout=30)
        finally:
            self._container.stop()
