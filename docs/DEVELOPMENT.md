# Delta-neutral alpha bot: development

How to change and extend the alpha bot. To set it up and run it, read
[SETUP.md](SETUP.md) first.

## Contents

- [Checks](#checks) – formatter, linter, type checker. Before every commit.
- [Running the tests](#running-the-tests) – the HyperEVM fork, Docker,
  `FORK_PROVIDER_URL`. Before every commit.
- [Working against an unreleased SDK](#working-against-an-unreleased-sdk) –
  a local `ipor-fusion.py` checkout. When the bot needs SDK features not on
  PyPI yet.

## Checks

Formatter, linter, type checker. Before every commit.

- `uv run ruff format ./ ; uv run ruff check ./`
- `uv run pyright`

## Running the tests

The HyperEVM fork, Docker, `FORK_PROVIDER_URL`. Before every commit.

- The tests run against a fork of HyperEVM: anvil in a Docker container
  (`ANVIL_IMAGE` in `tests/anvil.py`). Needs Docker.
- `FORK_PROVIDER_URL`: the HyperEVM RPC endpoint to fork. Required; without
  it the tests fail.

  ```bash
  FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm uv run pytest
  ```

- Without Docker or `FORK_PROVIDER_URL`: `uv run pytest -m 'not fork'` runs
  only the tests that need no fork. `tests/conftest.py` marks every test that
  uses the fork (fixture `anvil`) as `fork`.

- Each test session deploys its own sandbox vault on the fork, funded from
  a large holder by impersonation. No mainnet funds or keys involved.
- `FORK_CACHE_DIR` (optional): makes repeated runs much faster. Unset,
  every run forks the latest block and fetches all the state it reads from
  `FORK_PROVIDER_URL` again. Set, the first run pins the latest block in
  `$FORK_CACHE_DIR/fork-block`, and anvil keeps the state it fetched for
  that block in `$FORK_CACHE_DIR/anvil/`. Later runs fork the same block
  and fetch almost nothing.

  ```bash
  FORK_CACHE_DIR=$XDG_RUNTIME_DIR/fork-cache \
    FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm uv run pytest
  ```

  - Use a private tmpfs directory (such as `$XDG_RUNTIME_DIR`): a reboot
    clears the pin and the cache together. The cache stands in for the RPC,
    so the tests refuse a directory that is not yours, or that others can
    write to or replace (a writable parent directory).
  - A pin older than `FORK_PIN_MAX_AGE_S` (24 h) is replaced, for a machine
    that suspends instead of rebooting. Each new pin adds its block's cache
    next to the old ones, until the next reboot; `du -sh
    $FORK_CACHE_DIR/anvil` shows the total.
  - `FORK_PROVIDER_URL` must serve state as old as the pin: state the cache
    lacks is fetched at the pinned block. A pruning node fails with errors
    such as "missing trie node". The public endpoint above serves it.
  - One test session at a time per directory: two sessions would both
    write the same cache file when their containers stop.
  - The tests read prices from the fork itself (`tests/univ3.py`), so an
    older block does not break them; it only hides what changed on chain
    since the pin.
  - The cache is written when the anvil container stops, as user root:
    under rootless Docker that is you, under rootful Docker the files are
    owned by root.
- Test-only code (impersonation, cheat RPCs) lives in `tests/`. Ruff forbids
  importing it from anywhere else (rule `TID251`).

## Working against an unreleased SDK

A local [ipor-fusion.py](https://github.com/IPOR-Labs/ipor-fusion.py)
checkout. When the bot needs SDK features not on PyPI yet.

- Missing SDK features go into the SDK, never into this repo.
- Install the checkout over the released SDK:

  ```bash
  uv sync
  uv pip install --editable ../ipor-fusion.py
  ```

- Every `uv sync` reverts to the released SDK, including the one a plain
  `uv run` does. While the checkout is installed, use `uv run --no-sync`, or
  reinstall after each sync.
