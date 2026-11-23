"""Anvil fork container for integration tests.

Trimmed-down descendant of the SDK's ``AnvilTestContainerStarter``
(removed from ipor-fusion.py in commit 42606b6). Test-only — never
import outside ``tests/``.
"""

from __future__ import annotations

import logging
import os
import stat
import time
from collections.abc import Callable
from pathlib import Path

import requests
from testcontainers.core.container import DockerContainer
from web3 import HTTPProvider, Web3
from web3.types import RPCEndpoint

logger = logging.getLogger(__name__)

# Foundry 1.5.1, the `stable` tag as of 2025-12-22, pinned by digest so the
# suite runs against the same anvil until someone moves the pin. VaultSimulator
# needs eth_simulateV1, which anvil supports since foundry PR #10227.
ANVIL_IMAGE = (
    "ghcr.io/foundry-rs/foundry"
    "@sha256:043752653d5be351c71709091b3db97c4421c907eb40ea294195e7f532aadf46"
)
ANVIL_HTTP_PORT = 8545
# Where anvil keeps its fork cache when run as root in the foundry image.
ANVIL_CACHE_MOUNT = "/root/.foundry/cache"
# A pin older than this is replaced, so that a machine which suspends instead
# of rebooting still moves the fork forward.
FORK_PIN_MAX_AGE_S = 24 * 3600
FORK_PIN_FILE = "fork-block"


class AnvilForkContainer:
    """Runs anvil in Docker, forking ``fork_url``, with auto-impersonation."""

    def __init__(
        self,
        fork_url: str,
        fork_block_number: int | None = None,
        image: str = ANVIL_IMAGE,
        gas_limit: int = 30_000_000,
        cache_dir: Path | None = None,
    ):
        if cache_dir is not None and not fork_block_number:
            raise ValueError("anvil caches fork state only for a pinned block")
        self._container = DockerContainer(image)
        if cache_dir is not None:
            cache_dir = ensure_private_dir(cache_dir)
            # The image runs anvil as `foundry`, which rootless Docker maps to
            # a sub-uid that cannot write to the mount; container root is the
            # invoking user. with_kwargs replaces all earlier kwargs, so this
            # must stay the container's only call to it.
            self._container.with_volume_mapping(
                str(cache_dir), ANVIL_CACHE_MOUNT, "rw"
            ).with_kwargs(user="0")
        block_flag = (
            f" --fork-block-number {fork_block_number}" if fork_block_number else ""
        )
        # Generous block gas limit: HyperEVM small blocks allow 3M gas,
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

    def set_next_block_timestamp(self, timestamp: int) -> None:
        self.get_web3().manager.request_blocking(
            RPCEndpoint("evm_setNextBlockTimestamp"), [timestamp]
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


def pinned_fork_block(pin_dir: Path, latest_block: Callable[[], int]) -> int:
    """The fork block pinned by the first run that found no fresh pin in
    ``pin_dir``; every later run forks the same block.

    Meant for a tmpfs directory, which a reboot clears together with anvil's
    cache for the pinned block. Two runs that find no usable pin at the same
    moment may each pin and fork different blocks; each stays consistent,
    one just starts with a cold cache."""
    pin_dir = ensure_private_dir(pin_dir)
    pin = pin_dir / FORK_PIN_FILE
    block = _read_fresh_pin(pin)
    if block is not None:
        return block
    pin.unlink(missing_ok=True)
    block = latest_block()
    # Written aside, then linked into place: the link is atomic and fails if
    # a concurrent run pinned first, so no run ever reads a partial pin.
    scratch = pin_dir / f"{FORK_PIN_FILE}.{os.getpid()}"
    scratch.write_text(str(block))
    try:
        os.link(scratch, pin)
    except FileExistsError:
        return _read_fresh_pin(pin) or block
    finally:
        scratch.unlink()
    return block


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` private, or check that an existing one is, and return
    it resolved: anvil serves what it finds there in place of the forked RPC,
    so a directory others can write to lets them plant chain state.

    Its parents are checked too, since whoever can write to one can swap
    ``path`` for a directory of their own. Symlinks are followed first, so
    callers use the returned path, the one that was checked."""
    missing = []
    ancestor = path
    while not ancestor.exists():
        missing.append(ancestor)
        ancestor = ancestor.parent
    # One by one: mkdir(parents=True) would give the parents the umask's mode.
    for directory in reversed(missing):
        directory.mkdir(mode=0o700, exist_ok=True)
    real = path.resolve()
    st = real.stat()
    if st.st_uid != os.getuid() or st.st_mode & 0o022:
        raise ValueError(f"{real} must be yours and writable by no one else")
    for parent in real.parents:
        st = parent.stat()
        # A root-owned sticky directory (/tmp) lets no one else rename
        # entries in it.
        root_sticky = st.st_uid == 0 and st.st_mode & stat.S_ISVTX
        if st.st_uid not in (0, os.getuid()) or (
            st.st_mode & 0o022 and not root_sticky
        ):
            raise ValueError(f"{parent} lets others replace {real}")
    return real


def _read_fresh_pin(pin: Path) -> int | None:
    """The pinned block, or None when there is no pin, it is stale or dated
    in the future, or it does not parse as a block number."""
    try:
        age = time.time() - pin.stat().st_mtime
        if not 0 <= age < FORK_PIN_MAX_AGE_S:
            return None
        block = int(pin.read_text())
    except (FileNotFoundError, ValueError):
        return None
    return block if block > 0 else None
