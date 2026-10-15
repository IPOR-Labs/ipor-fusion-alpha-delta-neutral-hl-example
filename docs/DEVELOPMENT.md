# Delta-neutral alpha bot: development

How to change and extend the alpha bot. To set it up and run it, read
[SETUP.md](SETUP.md) first.

## Contents

- [Checks](#checks) – formatter, linter, type checker. Before every commit.
- [Working against an unreleased SDK](#working-against-an-unreleased-sdk) –
  a local `ipor-fusion.py` checkout. When the bot needs SDK features not on
  PyPI yet.

## Checks

Formatter, linter, type checker. Before every commit.

- `uv run ruff format ./ ; uv run ruff check ./`
- `uv run pyright`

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
