# Delta-neutral alpha bot: setup and operation

How to set up and run the alpha bot. To change or extend it, read
[DEVELOPMENT.md](DEVELOPMENT.md) after this guide.

## Contents

- [Install](#install) – software and dependencies. For a new checkout.
- [Configuration](#configuration) – the `.env` file, every variable. Before
  the first run.
- [Running](#running) – start the alpha bot; what a tick does.

## Install

Software and dependencies. For a new checkout.

- Needs [uv](https://docs.astral.sh/uv/). uv fetches the Python pinned in
  `.python-version` if it is not installed; `requires-python` in
  `pyproject.toml` is the oldest version supported.
- `uv sync` installs the dependencies into `.venv/`.
- Optional, with [direnv](https://direnv.net/): `direnv allow` puts
  `.venv/bin` on `PATH` in this directory (`.envrc`), for editors and tools
  that do not go through `uv run`.
- IPOR Fusion SDK (`ipor-fusion`): up to date; the minimum is in
  `pyproject.toml`.

## Configuration

The `.env` file and every variable the alpha bot reads. Before the first run.

- `cp .env.example .env`, then edit `.env`.
- A variable already set in the environment wins over `.env`.
- A required variable missing: the alpha bot logs which ones and exits
  with status 1.

| Variable | Meaning | Required |
|---|---|---|
| `PROVIDER_URL` | HyperEVM RPC endpoint | yes |
| `PRIVATE_KEY` | key of the alpha bot signer | yes |
| `PLASMA_VAULT_ADDRESS` | the Plasma Vault | yes |
| `SCHEDULE_INTERVAL_SECONDS` | seconds between ticks | no (default 60) |

- The `PRIVATE_KEY` in `.env.example` is anvil's well-known test key. Never
  use it on mainnet.

## Running

Start the alpha bot; what a tick does.

- `uv run python main.py`
- One tick at start, then one every `SCHEDULE_INTERVAL_SECONDS`.
- A tick only logs a line: the strategy is not implemented yet.
