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

- Each test session deploys its own sandbox vault on the fork, funded from
  a large holder by impersonation. No mainnet funds or keys involved.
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
