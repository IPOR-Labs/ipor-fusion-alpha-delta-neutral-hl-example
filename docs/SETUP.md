# Delta-neutral alpha bot: setup and operation

How to set up and run the alpha bot. To change or extend it, read
[DEVELOPMENT.md](DEVELOPMENT.md) after this guide.

## Contents

- [Install](#install) – software and dependencies. For a new checkout.
- [Configuration](#configuration) – the `.env` file, every variable, where
  the signer's key belongs. Before the first run.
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
- A required variable not set at all: the alpha bot logs which ones and
  exits with status 1. Set but empty (as in a fresh copy of
  `.env.example`): it stops with an `AssertionError` instead.

| Variable | Meaning | Required |
|---|---|---|
| `PROVIDER_URL` | HyperEVM RPC endpoint (fork or mainnet: see `.env.example`) | yes |
| `PRIVATE_KEY` | key of the alpha bot signer | yes |
| `PLASMA_VAULT_ADDRESS` | the Plasma Vault | yes |
| `SCHEDULE_INTERVAL_SECONDS` | seconds between ticks | no (default 60) |

### The alpha bot signer's key

- The alpha bot reads `PRIVATE_KEY` from the environment; `.env` supplies
  it. So a key in `.env` sits in a file inside the repository directory.
- `.gitignore` stops only `git add`. It does not stop `git add -f`,
  `git stash`, a tarball or `scp -r` of the directory, an editor backup, a
  Docker `COPY . .`, or a bind-mounted directory.
- So `.env` holds a burner key only. A key that controls real value goes
  into the environment for the run (exported, or injected by your secret
  store), never into the directory.
- `.env.example` ships anvil's account #0: a public key, for a local fork
  only. Never fund it. Its `PROVIDER_URL` is empty on purpose: a mainnet
  endpoint next to this key would sign mainnet transactions with a key
  everybody has.

## Running

Start the alpha bot; what a tick does.

- `uv run python main.py`
- One tick at start, then one every `SCHEDULE_INTERVAL_SECONDS`.
- A tick only logs a line: the strategy is not implemented yet.
