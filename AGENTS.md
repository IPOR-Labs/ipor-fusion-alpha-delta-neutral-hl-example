# AGENTS.md

Rules for anyone changing this repo, human or AI agent.

The repo holds the alpha bot for a **delta-neutral BTC basis strategy**: a
USDC-denominated IPOR Fusion Plasma Vault on HyperEVM, long spot wrapped BTC
hedged 1:1 by a short BTC perp on Hyper Core.

## Commands

```bash
uv sync
uv run pytest
uv run ruff format ./ ; uv run ruff check ./
```

- The fork suite (`-m fork`) takes about half a minute, less with
  `FORK_CACHE_DIR` set (`docs/DEVELOPMENT.md`, "Running the tests"); run
  it in the background if your tooling allows. The offline tests
  (`-m 'not fork'`) take seconds.
- Give pytest `< /dev/null`, and give `rg` an explicit path: a command that
  reads stdin with none attached waits forever.

## Implementation policy

- **Contract calls and transactions go through the `ipor_fusion` SDK**
  ([IPOR-Labs/ipor-fusion.py](https://github.com/IPOR-Labs/ipor-fusion.py)).
  Plain node reads the SDK does not offer use `ctx.web3`, e.g. native
  balance, gas price, nonce and HyperEVM's `eth_usingBigBlocks`.
  `config.node_identity` builds its own `Web3` for the startup checks,
  before any context exists. A release newer than the one `pyproject.toml`
  pins may cover these reads: check its changelog and prefer it where it
  does. Tests may use web3 directly for anvil cheat codes, funding and
  receipts.
- **Missing SDK surface for contract calls and transactions is added to the
  SDK**, never as one-off code here. One exception: `dex.read_executor`
  reads the swapper fuse's `EXECUTOR()` through a local `ContractWrapper`,
  because the SDK release `pyproject.toml` pins has no getter for it. Once
  a release has one, raise the pin, use the getter and delete the wrapper.
- **Hyper Core is not "on-chain" in that sense.** Core has no contracts.
  The alpha bot reaches it from HyperEVM: reads through precompiles, orders
  queued through CoreWriter by the vault's fuses, both via `ipor_fusion`.
  Everything else goes through the **official `hyperliquid-python-sdk`**
  (imported as `hyperliquid`), never hand-rolled: the info API's reads, and
  `vault-admin`'s big-block toggle (a JSON action, signed and POSTed to the
  exchange API). Signing any Core API action, that one or one added later,
  has several places to get subtly wrong – the msgpack action hash, the
  phantom-agent EIP-712 envelope (domain `Exchange`, chainId 1337) for
  trading actions vs real typed data (domain `HyperliquidSignTransaction`,
  chainId 42161) for `usdSend`/`spotSend`, and the mainnet/testnet `source`
  flag. Each mistake yields a *structurally valid* signature that recovers
  to the wrong address, and the exchange reports "account does not exist",
  never "bad domain".

  So: EVM contracts and transactions, and Core from EVM → `ipor_fusion`;
  Core's own API → `hyperliquid-python-sdk`. Two SDKs, neither
  reimplemented.

## Terminology

Once several of our own positions can share one exchange position, "the
position" is ambiguous and every function signature becomes a guess.

| Term | Means | Lives |
|---|---|---|
| **venue** | the external system of record for a leg (Hyperliquid, the DEX). | – |
| **venue position** | what the exchange actually holds. Exactly **one per (account, coin)**. Owns the liquidation price. | Hyperliquid |
| **slice** | one entry in *our* bookkeeping, representing part of a venue position. Has attributed funding; has no liquidation price of its own. | our store |

A venue position backed by a single slice is that slice. This is the case
today: one vault, one Core account, one hedge per coin, so the code keeps no
slice store and reads the venue position directly. The distinction matters
once several slices share one venue position.

Rules that follow:

- **The venue is always right.** Our records are a cache that can be stale
  or wrong; reconciliation corrects *us*, never the venue.
- Prefer `reconcile(slices, venue_position)` over anything using "position"
  twice.
- Do not write "position" unqualified in code or comments touching both.

## Test conventions

**Where the fork is more permissive than mainnet, assert the mainnet
constraint explicitly. Prefer assertions that fail loudly over ones that
merely pass.**

The anvil fork of HyperEVM is lenient in ways that hide real bugs, and the
dangerous cases share a shape: **the fork returns a plausible value instead
of an error.** An error would be a signal; a plausible-but-wrong value sends
you debugging in the wrong direction, or goes unnoticed entirely.

| Fork is lenient about            | Mainnet reality        | Compensating assertion                                                                                                 |
|----------------------------------|------------------------|------------------------------------------------------------------------------------------------------------------------|
| gas limit (30M)                  | 3M small blocks        | `assert_fits_small_block(gas_used)` on every batch (< 1.875M: 3M / 1.6, for gas padding and refunds)                   |
| Core precompiles (empty ≠ error) | real data              | `anvil_setCode` stub; assert the decoded value equals what the stub returned – never accept 0                          |
| price feeds frozen at fork block | feeds update           | assert against *our* controlled feed, not a fork-frozen real one                                                       |
| no big-blocks concept            | per-sender flag exists | deployment-time check, not a unit test                                                                                 |
| no mempool / no adversaries      | front-running exists   | not testable; handled by price bounds + slippage-drift monitoring                                                      |

A gas assertion is trivially cheap; the bug it catches costs a failed
rebalance in production. Add one wherever a batch is asserted about at all.

What assertions cannot cover: interaction *timing* under stress (a Core fill
landing while an EVM tx is pending, a bridge taking 60s instead of 10, an RPC
timing out mid-batch). That is the standing argument for convergent
controllers – every tick re-reads the world and steps toward the target, so
a missed, stale or duplicated action is corrected on the next pass rather
than needing a test that cannot be written.

## Client guides (`docs/`)

Guides for clients who write or run their own delta-neutral alpha bot:

- `docs/SETUP.md`: set up and run it;
- `docs/DEVELOPMENT.md`: change it;
- `docs/HYPERCORE.md`: measured facts about Hyper Core that the code
  relies on or an extension needs;
- `docs/EXTENDING.md`: designs for what the code leaves out, towards
  production.

The README links all of them; each links the others its readers need. Any
change to the code they describe updates them in the same commit.

### Audience

- A Python developer who knows DeFi well and the Fusion SDK fairly well,
  and is **not necessarily a native English speaker**.
- **AI agents, equally important.** Err on the side of completeness: an
  agent reading the guides should not need Hyperliquid's, HyperEVM's or other
  outside docs to act. Explain such facts where they matter (small vs big
  blocks, Spot vs Perps balances on Core, CoreWriter actions landing a
  block later, ...).
- Both must be able to **skip what they don't need**. The table of contents
  alone must tell which sections are relevant: headings name their content
  plainly, and each `##` section opens with 1-2 sentences saying what it
  contains and who needs it.
- Each guide starts with an explicit "Contents" section (one entry per `##`
  section, with a short description): GitHub's outline is part of its
  viewer, not of the file, so an agent reading the raw Markdown never sees
  it. Keep it in sync with the headings.
- One topic per guide. Agents read a whole file, so a part with its own
  audience or topic gets its own guide; past ~1500 lines, a guide is
  split anyway.

### Style

- Complete in content, terse in wording: bullet lists, short sentences,
  plain vocabulary. No fluff.
- Name constants and variables instead of bare numbers, with the value
  beside them: `PERP_MIN_TRADE_USD` ($10).
- No values that change on their own (HYPE amounts, gas prices, balances):
  give the formula and the log field or command that shows the current
  value.
- No deployment (containers, hosts, secret stores, restarts): the client's
  choice.
- SDK version: "up to date; the minimum is in `pyproject.toml`", never a
  number.
- Terms: the process is the **alpha bot**; the address of `PRIVATE_KEY` is
  the **alpha bot signer**.

### Content rules

- Risks are split: those inherent to the strategy (better code does not
  remove them) vs limits of the current code.
- The README's "Status and known limits" lists both kinds, one entry per
  limit or risk, with a link to the guide section that has the details
  where one exists.
  Readers decide from it whether the code is fit for their money, so a
  change that adds, removes or changes a limit updates the list in the
  same commit. Entries describe the code's behavior only.
- A future feature gets a `**Planned:**` note only when a plan exists
  (stated in the code or the README, or confirmed by the maintainers).
- Extension points are prose plus pointers (`file`, `Class.method`), not
  code.
- The maintainers' own vault appears only as a read-only example.

## Public repo

Treat everything here as public: code, docs, commit messages, PR texts and
review threads. Nothing internal to the maintainers' organization goes into
any of them – ticket numbers, internal hostnames and infrastructure, internal
docs.

## Conventions

- Conventional Commits, terse messages.
- No AI-agent attribution in commit messages or PR texts
  (`Co-Authored-By` trailers, "Generated with ..." lines).
