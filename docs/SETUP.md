# Delta-neutral alpha bot: setup and operation

How to set up and run the alpha bot. To change it, read
[DEVELOPMENT.md](DEVELOPMENT.md) after this guide; for designs that take
it towards production, [EXTENDING.md](EXTENDING.md). Measured facts about
Hyper Core, the venue the hedge lives on, are in
[HYPERCORE.md](HYPERCORE.md).

## Contents

- [Install](#install) – software and dependencies. For a new checkout.
- [Configuration](#configuration) – the `.env` file, every variable, the
  vault's Hyper Core account, where the key belongs. Before the first run.
- [Creating and funding the vault](#creating-and-funding-the-vault) –
  `vault-admin`: create the Plasma Vault on HyperEVM mainnet, check it,
  deposit, withdraw, show both legs; the Hyper Core market and its guards;
  small vs big blocks; the gas each action uses. Once per vault, before
  the first run; `verify`, `status` and the rest at any time.
- [Running](#running) – start the alpha bot; what startup checks; what a
  tick does and logs; how to stop it and what stays open; the log format
  and what is masked in it.
- [A first run, tick by tick](#a-first-run-tick-by-tick) – a real run on
  mainnet, from an $85 deposit to a hedge in five ticks, then two steady
  ones, each with its reason; then an order in doubt, corrected by the next tick. Before or
  while watching your own first run.
- [Winding down a vault by hand](#winding-down-a-vault-by-hand) – unwind
  both legs, bring the USDC back from Hyper Core and redeem, step by step,
  with the pitfalls met on mainnet. To end a run, or to pay out more than
  the idle USDC.

## Install

Software and dependencies. For a new checkout.

- Needs [uv](https://docs.astral.sh/uv/), up to date; the minimum is
  `required-version` in `pyproject.toml`, and an older uv refuses to run
  (upgrade with `uv self update`, or through whatever installed it).
  uv fetches the Python pinned in
  `.python-version` if it is not installed; `requires-python` in
  `pyproject.toml` is the oldest version supported.
- `uv sync` installs the dependencies into `.venv/`, and the alpha bot
  itself as the package `delta_neutral_alpha` (editable: changes under
  `src/` apply without reinstalling), with two commands:
  - `alpha-bot`: the alpha bot (see [Running](#running));
  - `vault-admin`: the vault operations (see
    [Creating and funding the vault](#creating-and-funding-the-vault)).
- `uv run <command>` runs either from the checkout; from another
  directory, `uv run --project <checkout> <command>`.
  `uv run python3 -m delta_neutral_alpha.main` and
  `uv run python3 -m delta_neutral_alpha.vault_admin` work too.
- Optional, with [direnv](https://direnv.net/): `direnv allow` puts
  `.venv/bin` on `PATH` in this directory (`.envrc`), for editors and tools
  that do not go through `uv run`.
- IPOR Fusion SDK (`ipor-fusion`): up to date; the minimum is in
  `pyproject.toml`. While the alpha bot needs SDK changes that no release
  carries yet, it pins an exact dev build there instead (a pre-release on
  PyPI, `<version>.devN`), and `uv sync` installs that build.

## Configuration

The `.env` file and every variable the alpha bot reads. Before the first run.

- `cp .env.example .env`, then edit `.env`.
- `.env` is found from the package's directory upwards, not from the
  current directory: both commands read the checkout's `.env`, wherever
  they are started. With no `.env` in the checkout, the search goes on
  into the directories above it.
- A variable already set in the environment wins over `.env`.
- An empty variable counts as unset.
- Every variable is checked at startup, before anything is signed. A
  missing or malformed one: the alpha bot logs a `configuration error`
  event naming it (field `error`) and exits with status 1. A bad
  `LOG_FORMAT` or `LOG_LEVEL` is found before logging is set up, so it is
  printed to stderr as plain text instead.

| Variable | Meaning | Required |
|---|---|---|
| `PROVIDER_URL` | HyperEVM mainnet RPC endpoint; a local fork has no Hyper Core, so startup stops there. Use `https://rpc.hyperliquid.xyz/evm`: a node whose client version does not start with "hyperliquid evm" (reth-based provider nodes included) is refused as a fork. This endpoint is rate-limited: a read that gets HTTP 429 raises and stops the process ([Running](#running)); restart it, and keep `SCHEDULE_INTERVAL_SECONDS` at its default or above | yes |
| `PRIVATE_KEY` | key of the alpha bot signer: pays gas in HYPE, holds the vault's ALPHA role | yes |
| `PLASMA_VAULT_ADDRESS` | the Plasma Vault; also its own Hyper Core account, which holds the margin and the short | yes |
| `SCHEDULE_INTERVAL_SECONDS` | seconds between ticks, at least `MIN_TICK_SECONDS` (30): Core runs a perp order a few seconds after the tick sends it, and a sooner tick would order the same step again | no (default 60) |
| `MAX_STEP_USD` | largest USD notional either leg moves in one tick; also sizes the vault's per-order cap (see [The Hyper Core market](#the-hyper-core-market)) | no (default 25) |
| `PERP_SLIPPAGE_BPS` | limit price distance from the mark price of the perp's orders, 1-9999 bps | no (default 50) |
| `LOG_FORMAT` | `json` (one object per line) or `console` (for a person) | no (default: `console` when stderr is a terminal, else `json`) |
| `LOG_LEVEL` | `debug`, `info`, `warning`, `error` or `critical` | no (default `info`) |
| `SERVICE_NAME` | tag on every log line | no (default `ipor-fusion-alpha-delta-neutral`) |
| `DEPLOY_ENV` | tag on every log line, e.g. the environment the bot runs in | no (default `dev`) |
| `GIT_SHA` | tag on every log line, e.g. the commit being run | no (left out when unset) |

Refused at startup:

- `MAX_STEP_USD` below `PERP_MIN_TRADE_USD` ($10), the larger of the two
  legs' minimum trades (spot: `SPOT_MIN_TRADE_USD`, $5): every step would
  be too small to send, and nothing would ever trade.

### Hyper Core: the vault's own account

- Hyper Core is Hyperliquid's exchange; the short lives there, on the
  vault's own Core account: its address is `PLASMA_VAULT_ADDRESS` (Fusion
  market 55, see [The Hyper Core market](#the-hyper-core-market)). No
  other account and no other key: an order is the vault's `execute`,
  signed by the alpha bot signer, so both legs go through `PROVIDER_URL`.
- The margin is the vault account's Perps balance. Hyper Core keeps Spot
  and Perps balances apart in the standard account mode, which a vault's
  account is in; USDC in Spot does not count
  ([Account modes](HYPERCORE.md#account-modes)).
- The alpha bot moves the margin from the vault's USDC (tick stage 6,
  [Running](#running)), a fresh vault's first margin included: deposit
  USDC to the vault and start the bot. The short's notional follows the
  vault's spot position (see [Running](#running)); it needs at least
  notional / leverage of margin, plus room for BTC to rise.
- The smallest vault the alpha bot can fund: deployable capital `D` of
  (`MARGIN_LEVERAGE` + 1) x (`PERP_MIN_TRADE_USD` +
  `CORE_ACTIVATION_FEE_USD`), with `MARGIN_LEVERAGE` (5),
  `PERP_MIN_TRADE_USD` ($10) and `CORE_ACTIVATION_FEE_USD` ($1): $66.
  The first move takes `M` = `D` / (`MARGIN_LEVERAGE` + 1) to Core spot,
  Core keeps the fee, and the rest must reach `PERP_MIN_TRADE_USD` to
  move to perp.
- Below that, from (`MARGIN_LEVERAGE` + 1) x `PERP_MIN_TRADE_USD` ($60),
  the first move goes and the second does not. The USDC stays on Core
  spot (the bot never moves USDC back from Core), and every tick stops at
  the unfunded account. The vault then needs (`MARGIN_LEVERAGE` + 1) x
  (`PERP_MIN_TRADE_USD` + that USDC) of capital, about $119 for a $9.83
  remainder: the next refill is `M` less that USDC, and must itself reach
  the floor. The error and `vault-admin status` name the figure.
- The alpha bot does not set the leverage: it is whatever the vault's
  account holds for BTC on Hyper Core, Core's default, since CoreWriter has
  no action to change it. `bot started` logs it as `leverage` (null while
  the short is flat).
- CoreWriter has no margin-mode action either, so BTC stays on cross
  margin (Core's default). An isolated short is backed by its own margin
  only, which the alpha bot does not top up: startup and every tick stop
  with an error on one.
- Hyperliquid's docs:
  [Margining](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining)
  (cross and isolated margin, leverage),
  [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore)
  (the read precompiles and CoreWriter's actions).

### The keys

- The alpha bot reads one key from the environment: `PRIVATE_KEY` (the
  alpha bot signer). It runs on mainnet only and holds the vault's roles,
  so it always controls real value.
- So it goes into the environment for the run (exported, or injected by
  your secret store), never into `.env`: `.env` sits inside the repository
  directory, and `.gitignore` stops only `git add`. It does not stop
  `git add -f`, `git stash`, a tarball or `scp -r` of the directory, an
  editor backup, a Docker `COPY . .`, or a bind-mounted directory.
- The key is not stored in the parsed configuration (`config.AppConfig`),
  which a traceback could print: it goes straight to the object that signs
  with it. That is not containment: that object (`Web3Context`) holds the
  key while the process runs.
- `.env.example` ships no key: `PRIVATE_KEY` is empty, and startup refuses
  it unset.

## Creating and funding the vault

`vault-admin`: create the Plasma Vault on HyperEVM mainnet, check it,
deposit into it, withdraw from it, show both legs; the Hyper Core market
and its guards. Once per vault, before the first run; `verify`, `status`
and the rest at any time.

- `uv run vault-admin <command>`:
  - `provision --expected-tvl-usd V [--name NAME] [--symbol SYMBOL]`:
    clone a vault from the Fusion factory and set it up for the alpha bot
    (roles, swapper and Hyper Core fuses, balance fuses, market substrates,
    dependency graph, Hyper Core pre-hooks, price sources), then `verify`
    it. `V` is the TVL, in USD, the Hyper Core guards are sized for (see
    [The Hyper Core market](#the-hyper-core-market)); the prompt shows the
    guards. Prints the new addresses first: keep them (`plasma_vault` goes
    into `PLASMA_VAULT_ADDRESS`). Defaults: `DEFAULT_NAME` ("Delta-Neutral
    BTC Demo"), `DEFAULT_SYMBOL` ("dnBTCd").
  - `verify --vault ADDRESS --price-manager ADDRESS`: read the vault back;
    prints each difference from what `provision` sets up, then `FAIL`, or
    `PASS`. It reads `V` back from the vault and checks the Hyper Core
    guards against it and against `MAX_STEP_USD`. A `V` the guards agree on
    passes, whatever it is, so it prints the guards it read first: check
    them yourself. Every command that runs `verify` prints them.
  - `deposit --vault ADDRESS --price-manager ADDRESS --usdc AMOUNT`:
    `verify`, then deposit the alpha bot signer's USDC. Refuses a vault that
    fails `verify`. The deposit runs the capital-flow pre-hook, which
    refreshes the Hyper Core market and the spot market first (see [The
    Hyper Core market](#the-hyper-core-market)), so the shares are priced
    at their value now, not at the cached total assets. The prompt shows:
    - the shares the deposit mints and one share's value, both at that
      refreshed price (`vault_admin.read_fresh_quote`), fees not counted;
      beside it, one share's value at the cached total assets (`status`'s
      `share price`);
    - the UBTC price's age: the time since the UBTC price source the price
      manager names last updated, against the latest block. The source is
      a push feed, which publishes a new price only when the price moves
      far enough or a heartbeat passes, so an age of hours is normal; the
      refresh values UBTC at that price, however old. The age never
      refuses; a UBTC price source that cannot be read does.

    `deposit` refuses an amount that buys no share unit. After the prompt,
    the shares are quoted again; `deposit` refuses when they moved by more
    than `QUOTE_TOLERANCE_BPS` (10 bps, 0.1 %) meanwhile. The quote reads
    everything at one block, and refuses where it would not be the vault's
    price: a dependency graph reaching other markets from market 55 than
    the spot market (7), a refreshed market whose balance fuse is not the
    one `provision` adds (`provisioning.BALANCE_FUSES`), a USDC price of 0,
    or total assets at or below 0 while shares exist.
  - `request-withdraw --vault ADDRESS --price-manager ADDRESS --shares N`:
    request `N` of the alpha bot signer's shares for withdrawal
    ([Withdrawing](#withdrawing)).
  - `release --vault ADDRESS --price-manager ADDRESS [--drop-released]`:
    release the signer's request for redemption, as ALPHA.
  - `redeem --vault ADDRESS --price-manager ADDRESS`: redeem the released
    request, paid to the signer in USDC.
  - `big-blocks-off`: clear the alpha bot signer's big-block flag (below).
  - `status [--since DATE] [--json | --no-json]`: print both legs of the
    vault the alpha bot trades, read as a tick reads them, one `name: value`
    line per field in four sections: `vault` (the vault's totals and its
    pending Core action, below), `spot` (UBTC held and its USD value, the
    spot target, the BTC feed price), `hedge` (the short in BTC and USD,
    the delta: "spot ahead" = net long, "hedge ahead" = net short; the
    Core margin and its target; the Core spot USDC; the deployable
    capital; the funding), `withdrawal` (below). The targets follow the
    margin rule (tick stage 5, [Running](#running)).
    Every USD value is at the vault's feed price, the price the tick
    measures the delta at. A field with nothing to show reads `none`, so
    the layout stays the same.
    Sends nothing: safe beside a running alpha bot.
    - `margin`: the vault's Core account value; unfunded at `$0.00` or
      below (negative equity, shown as `-$1.00`). The tick funds an
      unfunded account from the vault's USDC, or stops at it (tick stage
      6); `status` shows it, and prints a `WARNING:` on stderr when no
      Core action is pending either (a pending one may be the transfer
      that funds it): the account was never funded, or
      `PLASMA_VAULT_ADDRESS` names another vault.
    - `core spot`: the vault's USDC on Hyper Core's spot side: deposited
      from HyperEVM, not yet moved to the perp margin (Core keeps the two
      balances apart, [Hyper Core: the vault's own
      account](#hyper-core-the-vaults-own-account)).
    - `core spot free`: the part of `core spot` that can move to the perp
      margin, and the part `deployable` counts; Core holds the rest for
      open spot orders (`hold`).
    - `funding`: what the hedge has received on its coin (Hyper Core pays
      or charges it every hour): the signed total to four decimals (an
      hourly payment on a small hedge is a fraction of a cent), the number
      of payments and the local time of the first one; `none` without
      payments.
    - `vault`'s totals: total assets with its parts, the share supply, one
      share's value at them (`convertToAssets`) and the cache drift.
      `totalAssets` sums idle USDC and the market balances as the vault
      last cached them (`spot`: the spot market); `deposit` and `redeem`
      are priced after a refresh instead (`deposit`, above). The parts sum
      to it exactly; a remainder (a read landing mid-trade, a market not
      listed) shows as `other`, signed even below a cent. The cache ages
      while the alpha bot is stopped (each swap refreshes it). The drift is
      the spot market's cached balance minus the spot leg's value now:
      positive when `totalAssets` overstates the spot leg. The reads
      are not pinned to one block, so a tick trading while `status` reads
      can show as drift.
    - `core action`: the vault's Core action the tick is waiting for, as
      the `tick skipped: Core action pending` event shows it
      ([Logs](#logs)): class, nonce, its earliest settling time and its
      timeout in local time, Core's L1 block; `none` when nothing is
      pending. Unlike the tick, `status` goes on reading the legs while an
      action is pending.
    - `withdrawal`: the alpha bot signer's withdrawal request at the vault's
      WithdrawManager and the shares released for redemption, which a
      release sets for all requests at once. The request shows its shares
      and what `redeem` would pay for them now (at the refreshed price,
      fees not counted, or why the quote is refused), when its window ends
      in local time, and whether it is redeemable. The
      WithdrawManager is the one the vault names (read from its storage);
      a vault without one shows the single line `not configured`.
    - `--since`: count funding from this date or date-time (ISO format,
      e.g. `2026-09-29` or `2026-09-29T13:00`; local time unless it carries
      an offset). Default: the account's whole ledger.
    - `--json`: one flat JSON object instead of the text, for scripts
      (`status | jq`). Default: JSON when stdout is not a terminal;
      `--no-json` forces the text. Same field names as the `tick` log event
      where the tick has the value ([Logs](#logs)): `core_action_pending`,
      then the skipped tick's `action_class`, `action_nonce`,
      `pending_until`, `timeout_at` and `core_l1_block` (all `null` when
      nothing is pending), then the `tick` event's read fields:
      `idle_usdc`, `margin_usd`, `core_usdc`, `core_usdc_free`,
      `deployable_usd`, `margin_target_usd`, `btc_usd`, `spot_ahead_usd`,
      `spot_ubtc`, `perp_short_btc`; then `spot_usd`, `perp_short_usd`,
      `spot_target_ubtc`, `total_assets_usdc`, `spot_market_usdc` (the spot
      market's cached balance), `cache_drift_usd`, `total_supply_shares`,
      `share_price_usdc`, then `funding_usdc` (the exact signed sum),
      `funding_payments` and `funding_since` (RFC 3339 UTC, `null` without
      payments), then `withdraw_manager_configured`,
      `withdraw_request_shares`, `withdraw_request_usdc` (`null` too when
      the quote is refused),
      `withdraw_quote_refused` (why; `null` otherwise),
      `withdraw_window_ends_at` (RFC 3339 UTC),
      `withdraw_can_redeem` (`null` without a request) and
      `withdraw_shares_to_release` (`null` without a WithdrawManager).
      Every key is always present.
- `provision`, `verify`, `deposit`, the withdrawal commands and
  `big-blocks-off` read `PROVIDER_URL` and `PRIVATE_KEY` only (environment
  or `.env`), plus the optional `MAX_STEP_USD` for all but `big-blocks-off`
  (`verify` runs inside the others).
  `status` reads the alpha bot's whole configuration
  ([Configuration](#configuration)) and the vault's Hyper Core account
  through the read precompiles; it signs nothing.
- The alpha bot signer becomes the vault's owner and holds every role
  `provision` grants: one key creates the vault and runs the alpha bot. The
  vault itself also holds one of them, `UPDATE_MARKETS_BALANCES_ROLE` (see
  [The Hyper Core market](#the-hyper-core-market)).
- The signer needs HYPE for gas (the clone alone uses about 9M gas; see
  [Gas per action](#gas-per-action)) and, for `deposit`, the USDC.
- `provision`, `deposit` and the withdrawal commands ask you to type `yes`
  before sending.
- Addresses (`--vault`, `--price-manager`): with or without `0x`, any case.
  Mixed case claims an EIP-55 checksum, so a mixed-case address whose
  checksum does not match is refused (exit status 2): a mistyped character
  in a pasted mixed-case address. An all-lowercase or all-uppercase address
  carries no checksum, so a typo in one is not caught.
- `provision` cannot resume: a run that fails part-way leaves a partly set
  up vault, and running it again clones a new one. Price sources are set
  last, so a vault that `verify` passes is complete.
- Mainnet only. Refused, before anything is sent: a local `PROVIDER_URL`, a
  chain other than HyperEVM (`hyperevm.CHAIN_ID`, 999), and a node that does
  not identify itself as HyperEVM's own (`web3_clientVersion` starting with
  "hyperliquid evm"). Third-party RPC providers identify differently, so use
  `https://rpc.hyperliquid.xyz/evm` for this tool.
- Exit status: 0 done, 1 failed or declined, 2 refused.

### The Hyper Core market

What `provision` sets up for the hedge: Fusion market 55, where the vault
is its own Hyper Core account. For anyone choosing `V` or changing
`MAX_STEP_USD`.

- Hyper Core (Hyperliquid's exchange) has no contracts. The vault reaches it
  through fuses that queue actions for Core (CoreWriter) and through read
  precompiles: fixed HyperEVM addresses (`0x800` and up) that answer with
  Core state, such as the vault's balances, positions and prices. Core
  executes a queued action in a later block, so a sent transaction proves
  only that the action was queued.
- Fuses (`hyperevm.py`): deposit (EVM USDC to the vault's Core spot
  balance), margin (USDC between Core spot and perp), order, cancel (the
  only way to remove a resting order), and the balance fuse that values the
  Core account: Core spot USDC plus the perp account value (margin and
  unrealized PnL). Market 55 depends on the ERC20 market (7): USDC moved
  to or from Core changes the vault's EVM balance.
- Pre-hooks: contracts the vault calls before some of its own functions.
  `provision` wires two (`provisioning.HYPERCORE_PRE_HOOKS`; addresses in
  `hyperevm.py`), as the alpha bot signer, which holds
  `PRE_HOOKS_MANAGER_ROLE` for it:
  - capital flow (`HYPERCORE_CAPITAL_FLOW_PRE_HOOK`), on the six
    share-priced functions (`deposit`, `depositWithPermit`, `mint`,
    `withdraw`, `redeem`, `redeemFromRequest`). It reverts while a Core
    transfer is pending, while an order sent in the current Core block is
    unprocessed, and while a perp market with an open position has its
    mark price more than `MaxMarkOracleDeviationBps` (5 %, default) off
    Core's oracle price. Then it refreshes market 55 and, through the
    dependency graph, the spot market (7), so shares are priced at the
    Core account's and the spot leg's value now, not at the last refresh.
    The refresh also takes the performance fee, if one is set, on any
    gain it finds.
  - pending action (`HYPERCORE_PENDING_ACTION_PRE_HOOK`), on `execute` and
    `updateMarketsBalances`: both revert, for every caller, while a Core
    transfer is pending.
  - The refresh is the vault calling its own `updateMarketsBalances`, so
    the vault holds `UPDATE_MARKETS_BALANCES_ROLE` itself, with no
    execution delay. Without it, every deposit and exit reverts.
  - Without the capital-flow hook on all six functions, the deposit and
    order fuses refuse to open Core exposure (`HyperCorePreHooksNotWired`).
    A vault cloned by FusionFactory version 11 or later also refuses
    `setPreHookImplementations` that would put another hook, or none, on
    any of the six, with the same error. An older vault accepts it.
  - `verify` checks the hook on each of the eight functions, and the
    vault's role and its delay.
- IPOR's Fuse Whitelist: the on-chain registry of the fuses IPOR has
  reviewed, each with its state (active, deprecated or removed;
  [Fuse Versioning](https://ipor.io/docs/build-on-fusion/developer-guide/fuse-versioning)).
  The IPOR app reads it.
  - On HyperEVM: `0x2b7514E5Da526FF8CA9bC5A612D38c3250aAD147`
    (`IporFusionFuseWhitelistProxy` in IPOR's `ipor-abi` repository).
  - To read the market-55 fuses and their states with the SDK:
    `ipor_fusion.fuse_whitelist_for_chain` for the contract, then
    `ipor_fusion.read_market_fuses` with market 55.
- Substrates: Core USDC (token 0, priced as `hyperevm.USDC`), the BTC perp
  (`hyperevm.BTC_PERP_ASSET`, 0), and the guards below, sized from `V` and
  `MAX_STEP_USD`. Those marked "(default)" are not granted and keep their
  contract defaults, as does every other setting of the market.

| Guard | Value | What it stops |
|---|---|---|
| BTC per-order cap | `ORDER_CAP_STEPS` (2) × `MAX_STEP_USD` | an order larger than a step plus price drift |
| BTC position cap | `V` | a short that keeps growing past the vault's size |
| margin transfer cap (`MaxUsdClassTransferUsd6`) | `V` | one oversized move between Core spot and perp; required by the margin fuse |
| NAV-jump floor (`NavJumpFloorUsd6`) | `V` / `NAV_JUMP_FLOOR_DIVISOR` (100) | see below |
| NAV-jump threshold (`MaxNavJumpBps`) | 50 % (default) | see below |
| mark-to-oracle deviation (`MaxMarkOracleDeviationBps`) | 5 % (default) | deposits and exits priced at a mark far off Core's oracle (the capital-flow hook, above) |
| transfer timeout (`TransferTimeoutSeconds`) | 600 s (default) | a lost Core transfer blocking the vault for good: past the timeout, the transfer stops counting as pending |

- The NAV-jump breaker: every valuation of market 55 compares the live
  Core value with the value stored at the last refresh, and reverts when
  the difference exceeds both the threshold (a share of the stored
  value) and the floor. Without a floor, a small vault trips it on a few
  dollars of noise; the contracts' guidance is 0.5-1 % of the expected TVL.
  A tripped breaker reverts every market-55 action (orders, margin moves,
  refreshes) and every deposit and exit. To recover, FUSE_MANAGER
  re-grants a higher threshold, so that a refresh passes and stores the
  live value, and then grants the old threshold back.
- Why each value. The letters are the margin rule's (tick stage 5,
  [Running](#running)): `D` the deployable capital, `S` the spot target
  and the short's size, `M` the margin target, `L` = `MARGIN_LEVERAGE`
  (5). The market data is in [HYPERCORE, BTC on Hyperliquid: volatility and
  funding](HYPERCORE.md#btc-on-hyperliquid-volatility-and-funding).
  - Per-order cap: one step, plus the mark's drift between sizing an
    order and the fuse admitting it. A reducing buy is admitted at its
    limit price, the mark × (1 + `PERP_SLIPPAGE_BPS`). BTC's largest
    1-minute range in 3.5 days of data was 0.80 %: a small part of the
    second step.
  - Position cap: the short is `S` = 5/6 of `D`, so a cap of `V` binds at
    `D` = 1.2 `V`, 20 % above the size the vault is provisioned for. It
    never blocks a reducing order.
  - Margin transfer cap: one margin move is at most the shortfall, at
    most `M` = `D` / 6, so `V` covers every move up to `D` = 6 `V`. A move
    out of perp is bounded by `withdrawable` anyway.
  - NAV-jump threshold: market 55 holds about `M` and moves by `S` × `r`
    for a BTC move `r`, so the breaker trips at `r` = 50 % / `L` = 10 %
    between two refreshes. Each tick refreshes market 55
    (`SCHEDULE_INTERVAL_SECONDS`, 60 s by default). BTC's largest 1-hour
    range in 208 days was 6.64 %.
  - NAV-jump floor, and a small vault: the margin stage leaves up to two
    `PERP_MIN_TRADE_USD` ($10) of the margin unfilled (`margin_step`), so
    the stored value can sit $20 under `M`. The trip move is then
    `max(V / 100, 50 % × (M - $20)) / S`: 2.5 % for `V` = `D` = $160,
    8.8 % at $1 000, 9.9 % at $10 000. A $160 vault trips on BTC's largest
    15-minute range (2.60 %) if no refresh lands meanwhile, e.g. while
    the alpha bot is down. A larger `V` raises the floor, and loosens the
    caps with it.
  - Mark-to-oracle deviation: the hourly funding premium, a proxy for
    the gap between the mark and Core's oracle, peaked at 0.32 % in two
    years, so 5 % does not refuse deposits or exits. The cost: a user
    flow can be priced up to `S` × 5 % off, about 4.2 % of the vault's
    value.
  - Transfer timeout: Core transfers settled within about 3 s on
    mainnet, so 600 s leaves a wide margin. During a freeze that long the
    margin cannot be topped up, but at `M` = `S` / 5 the short is
    liquidated only by a rise of about 18.5 %
    ([HYPERCORE](HYPERCORE.md#the-liquidation-price-from-precompiles)),
    far beyond BTC's largest 15-minute range.
- What each guard trades off, and how to choose them for a production
  vault: [EXTENDING, Guard values for a production
  vault](EXTENDING.md#guard-values-for-a-production-vault).
- Choose `V` as the TVL you expect; `provision` refuses less than $1, or
  less than the per-order cap (one order may not exceed the position). A
  vault that grows well past `V` hits the position cap first: re-grant
  the market's substrates with a larger `V` before it does.
- A re-grant replaces the market's whole substrate set, and `verify`
  rebuilds that set from the position cap it reads back. So grant all of
  it, as `provision` builds it (`HyperCoreGuards.substrates()` in
  `provisioning.py`, for the new `V`), in one `grantMarketSubstrates` call
  (FUSE_MANAGER): a position cap raised alone leaves the margin
  transfer cap and the NAV-jump floor at the old `V`, and `verify` fails.
- Raising `MAX_STEP_USD` above half the per-order cap makes `verify`
  fail: full steps would be refused by the order fuse. `deposit`,
  `request-withdraw`, `release` and `redeem` run `verify` first, so they
  refuse too, until the substrates are re-granted or `MAX_STEP_USD` is
  lowered again. `vault-admin` refuses a `MAX_STEP_USD` below the dust
  floor (`PERP_MIN_TRADE_USD`, $10), as the alpha bot does.
- The alpha bot hedges through this market (see [Hyper Core: the vault's
  own account](#hyper-core-the-vaults-own-account)).

### Withdrawing

Three commands, in this order, all for the alpha bot signer's own shares,
against the WithdrawManager the vault names. Each runs `verify` first, as
`deposit` does.

- `request-withdraw` asks for `--shares` (at the vault's share decimals),
  replacing any earlier request of the signer and opening its window
  (`getWithdrawWindow` on the WithdrawManager; `status` shows when it
  ends). A request does not lock the shares. Refused while the earlier
  request is released and redeemable: redeem it first.
- `release` marks the request redeemable (`releaseFunds`, an ALPHA call;
  the signer holds ALPHA). It names the latest block's timestamp minus 1 s,
  the latest time `releaseFunds` takes. Refused, rather than sending a
  transaction that would revert or achieve nothing:
  - no request, or its window ended;
  - under `REDEEM_MARGIN_S` (60 s) of the window left, too little for the
    redeem after it;
  - the request under 2 s old (it must predate the release time), or made
    before a change of the withdraw window;
  - a later release already made;
  - another request's shares released: a release replaces them.
    `--drop-released` releases anyway, for a release whose redeem never
    came;
  - idle USDC short of the payout.
- `redeem` pays the whole released request out of idle USDC, to the
  signer. Like `deposit`, it is priced after the refresh, so its prompt
  shows the payout at the refreshed price, fees not counted (they only
  lower it: the performance fee on a gain the refresh finds), and the UBTC
  price's age. Refused unless the request is redeemable, the signer still
  holds its shares and idle USDC pays that payout, and where the quote is
  refused (`deposit`, above). `release` checks idle USDC against the same
  payout.
- `release` and `redeem` read everything again after their prompt and
  refuse when it changed; `redeem` also refuses when the payout moved by
  more than `QUOTE_TOLERANCE_BPS` (10 bps, 0.1 %) meanwhile.
- Run `redeem` right after `release`: nothing reserves the released USDC,
  and the alpha bot may deploy it in the meantime. While one of the alpha
  bot's margin moves is pending (tick stage 6), `redeem` reverts (the
  capital-flow pre-hook), usually for seconds; run it again.
- Limit of the current code: a withdrawal is paid from idle USDC only,
  and no code in this repository unwinds the legs. The margin rule (tick
  stage 5) deploys idle USDC down to about zero, so once the legs have
  converged, a withdrawal can pay out only after the legs are unwound by
  hand ([Winding down a vault by hand](#winding-down-a-vault-by-hand)).

### Small and big blocks

- HyperEVM makes two kinds of blocks: small ones (3M gas, about one per
  second) and big ones (30M gas, about one per minute). An address's
  transactions all go into one kind, set by a per-address flag on Hyper
  Core. The key itself signs the change.
- The clone (about 9M gas) fits only a big block. `provision` turns the
  signer's flag on, clones, and turns it off again, whatever happens.
  Everything else fits small blocks.
- Left on, the flag makes every transaction from the key, the alpha bot's
  included, wait for a big block.
- One exception: when waiting for the clone's receipt times out, the clone
  is still in flight and fits only a big block. `provision` then waits up
  to `LANDING_TIMEOUT_S` (10 minutes) for it to land; if it does not, it
  leaves the flag on and prints a warning. Run `big-blocks-off` once the
  clone has landed, before starting the alpha bot.
- Hyperliquid's docs:
  [Dual-block architecture](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/dual-block-architecture).

### Gas per action

The gas each transaction used on mainnet, and the HYPE the signer needs
for it. For anyone funding the alpha bot signer.

- Measured on one mainnet vault; a range spans every transaction of that
  kind sent there. Every transaction but the clone fits a small block
  ([Small and big blocks](#small-and-big-blocks)).

  | Action                                   | Gas used                                   | Block |
  |------------------------------------------|--------------------------------------------|-------|
  | `provision`: the clone                   | 9,182,983                                  | big   |
  | `provision`: the wiring, 18 transactions | about 2.69M in all; the largest tx 506,513 | small |
  | margin move (`to_core`, `to_perp`)       | 460,335-610,664                            | small |
  | swap (spot leg)                          | 480,918-529,670                            | small |
  | perp order                               | 420,885-451,200                            | small |
  | market-55 refresh                        | 279,142-304,025                            | small |

- `provision` prints the gas of each wiring transaction (`gas <step>:`)
  once the wiring is done; the clone's gas is on the explorer.
- HYPE for `provision`: the clone's gas x the big-block gas price
  (`eth_bigBlockGasPrice`) + the wiring's gas x the gas price
  (`eth_gasPrice`). Both prices come from RPC methods of HyperEVM nodes.
  Big and small blocks have separate gas prices, which can differ
  several-fold.
- HYPE for running: the formula is in [Running](#running), startup step
  3; the alpha bot's own logs give each transaction's gas. The steady part
  is a refresh on each tick that sends no perp order; [Refreshing the
  market value only when the mark
  moved](EXTENDING.md#refreshing-the-market-value-only-when-the-mark-moved)
  is the extension that cuts it.

## Running

Start the alpha bot; what startup checks; what a tick does and logs; how
to stop it.

- `uv run alpha-bot`
- Startup, in order:
  1. parse the configuration (see [Configuration](#configuration)), and
     refuse a `PROVIDER_URL` that is not HyperEVM mainnet, as `vault-admin`
     does: a local URL, a chain id other than 999, a node whose client
     version is not HyperEVM's (anvil reports itself as anvil), or one that
     does not answer. A bad configuration and a refused node both log
     `configuration error` and exit with status 1;
  2. resolve BTC on the vault's Hyper Core account: the info API's asset
     index must be the one Core's precompile names BTC. When Core cannot be
     read (info API down, BTC not resolved) it logs `venue error` (field
     `error`) and exits with status 1;
  3. check the alpha bot signer's HYPE: a warning below
     `MIN_BATCHES_OF_GAS` (20) batches, where batches = balance /
     (`GAS_PER_BATCH` (1.6M) x gas price, at least `MIN_GAS_PRICE_WEI`,
     0.1 gwei). `GAS_PER_BATCH` is a high budget per transaction: the
     alpha bot's transactions use 0.3-0.6M gas on mainnet, so the warning
     comes early. It logs `signer gas`, or `signer gas low, top it up` below
     the threshold, with `balance_hype` and `batches_left`. Checked at
     startup only, while the HYPE drains every tick: each tick without an
     order sends a market-55 refresh (tick stage 10 below). HYPE per day
     is about `refresh_gas_used` x gas price x ticks per day (86400 /
     `SCHEDULE_INTERVAL_SECONDS`), plus each trade's `spot_gas_used` and
     `perp_gas_used` and each margin move's `margin_gas_used`; watch
     `balance_hype` across restarts, or the signer's balance directly;
  4. check that the BTC position is a short on cross margin, or flat; log
     `bot started`, with the short (`short_btc`), the leverage it is held
     at (`leverage`, null while flat) and the Core account's value
     (`margin_usd`; 0 or below while unfunded, which the ticks fund).
- One tick at start, then each next one `SCHEDULE_INTERVAL_SECONDS` after
  the previous one ends (plus up to a second: the scheduler polls once a
  second).
- A tick (`AlphaBot.tick`, in `src/delta_neutral_alpha/alpha_bot.py`) runs
  in ten stages:
  1. if the vault has a Core action pending, stop here and log `tick
     skipped: Core action pending` (fields below): until it settles, the
     vault's `execute` reverts for every caller (the pending-action
     pre-hook, [The Hyper Core market](#the-hyper-core-market));
  2. read the Core account's value (the margin) and the vault's USDC on
     Core spot;
  3. read the short;
  4. read the vault: idle USDC, UBTC held, the BTC price from the vault's
     own price oracle;
  5. targets, by the margin rule. Deployable capital `D` = idle USDC +
     the UBTC's value + the free Core spot USDC (`core_usdc_free`) + the
     Core account's value (signed: below zero when the account is; `S`
     and `M` are then 0). Spot target `S = D x L / (L + 1)`, margin
     target `M = S / L`, with `L` = `MARGIN_LEVERAGE` (5): the short, as
     large as the spot, is backed by margin as if at 5x, whatever leverage
     Core holds it at (5/6 spot, 1/6 margin). A swap or a transfer to
     Core leaves `D` alone; a deposit, a price move, the hedge's PnL and
     funding move it, and so does a change in the hold of a Core spot
     order (none with this bot). Also the unhedged delta: the UBTC's value
     minus the short's (`spot_ahead_usd`);
  6. margin stage: at most one move of USDC towards `M`, along
     HyperEVM -> Core spot -> perp margin. It runs before the spot leg,
     because an order that grows the short needs the margin first.
     - With a shortfall (`M` minus `margin_usd`), it first refills Core
       spot from idle USDC, as far as idle goes (`to_core`, the deposit
       fuse). On a later tick it moves Core spot's free USDC to perp
       (`to_perp`, the margin fuse).
     - A move is sent only from `min_trade_usd`, the larger of
       `SPOT_MIN_TRADE_USD` ($5) and `PERP_MIN_TRADE_USD` ($10). A
       shortfall under 2 floors can therefore stay. With idle USDC short
       too, up to 2 floors + the spot floor can stay: the spot leg then
       sells towards `S`, and later ticks move the proceeds.
     - Excess margin moves nothing.
     - A sent move ends the tick, and so does one whose outcome is unknown
       (`margin_uncertain`). The move makes a Core action pending, and the
       next ticks skip at stage 1 until it settles. A move to Core settles
       when Core shows the credit (usually seconds, at most
       `TransferTimeoutSeconds`). A move to perp settles one Core L1 block
       after its `pending_until` (the skipped tick's fields below).
     - That pending time delays the legs, a lagging hedge included. A
       deposit takes two moves and their pending time before the legs
       trade.
     - A refused move shows as `margin_error`, and the tick goes on to the
       legs. Spot increases wait meanwhile (stage 7).
     - While a move is pending, users' deposits and redeems revert too
       (the capital-flow pre-hook,
       [The Hyper Core market](#the-hyper-core-market)).
     - With no move under way and the Core account still unfunded (its
       value 0 or below), the tick stops with an error before the legs:
       an order on an unfunded account fails on Core a block later, where
       nothing on HyperEVM reports it. This is a vault below the smallest
       one the bot can fund (prerequisites), a refused move, or an account
       drained mid-run. It logs `tick stopped: unfunded Core account`
       first: the `tick` event's read fields and its `margin_*` fields
       (a refused move in `margin_error`).
     - A liquidated short can leave the account at 0 or below with the
       vault's capital in UBTC and no USDC to move. The tick stops before
       the spot leg could sell that UBTC, every tick. Deposit at least one
       move's worth of USDC (`PERP_MIN_TRADE_USD` +
       `CORE_ACTIVATION_FEE_USD`, $11; the error names it): the bot moves
       it to the margin, and the legs rebalance from there;
  7. the spot leg may not grow this tick (it may shrink) if stage 6's move
     was refused, or if the spot leg is ahead of the short by more than
     `PERP_MIN_TRADE_USD` ($10);
  8. spot leg: at most one swap towards the target, at most
     `MAX_STEP_USD`;
  9. re-read the UBTC held; perp leg: at most one order towards a short of
     the same BTC size, at most `MAX_STEP_USD`;
  10. if stage 9 mined no order and none is in doubt (`perp_uncertain`):
      refresh market 55 (the vault's
      `updateMarketsBalances([55])`, sent by the alpha bot signer, which
      holds `UPDATE_MARKETS_BALANCES_ROLE`). The vault stores market 55's
      value at each refresh; the NAV-jump breaker
      ([The Hyper Core market](#the-hyper-core-market)) compares the live
      value with it, and the Core account's value moves with the short's
      unrealized PnL, so a stale stored value can trip the breaker on the
      next deposit or exit. An order's `execute` refreshes market 55
      itself; a swap does not. An order in doubt may still be waiting to
      be mined, and the refresh would take its nonce (replacing it, or
      being rejected), so that tick sends none; the next one does. A
      failed refresh does not stop the tick: it shows as `refresh_error`
      in the `tick` event, and the next tick retries.
- Nothing is remembered between ticks: every tick re-reads both venues, so
  a missed or failed step is corrected by a later one.
- A deposit into the vault raises the target; the next ticks deploy it.
- Each tick logs one `tick` event, or one `tick skipped: Core action
  pending` (fields below).
- A tick that raises stops the process (exit with a traceback); restarting
  it is up to you.
- The alpha bot assumes it is the only account acting on the vault's Hyper
  Core account: a Core action another account sends between a tick's stage
  1 and its swap makes the swap revert, which stops the process.

### Stopping the alpha bot

How to stop the process, and what it leaves open.

- Stop it with Ctrl-C (SIGINT) between ticks: after a `tick` event, while
  the scheduler waits. A tick that skips logs `tick skipped: Core action
  pending` in its place. There is no shutdown handler. Python prints the
  `KeyboardInterrupt` traceback and the process exits.
- Ctrl-C during a tick interrupts it where it is. A transaction already
  sent still lands. The next start re-reads both venues: it hedges a swap
  that landed without its order, and skips while a margin move is pending.
- Stopping closes nothing. The short, its margin on Hyper Core and the UBTC
  stay open, with no tick to rebalance them or top the margin up.
- While it is stopped, watch:
  - the margin against the short and BTC's price: the `margin`, `short`
    and `BTC` lines of `vault-admin status` (`margin_usd`,
    `perp_short_usd` and `btc_usd` in its `--json` output and in the
    `tick` event). The command shows no liquidation price
    ([The liquidation price, from precompiles](HYPERCORE.md#the-liquidation-price-from-precompiles));
  - BTC's move since the last tick: only a tick refreshes market 55, and a
    large enough move trips the NAV-jump breaker
    ([The Hyper Core market](#the-hyper-core-market)).
- To end the strategy, close both legs:
  [Winding down a vault by hand](#winding-down-a-vault-by-hand).

### Logs

- Logs go to stderr. `LOG_FORMAT=json`: one JSON object per line, for a log
  store; `console`: the same events, rendered for a person. Unset, the
  format depends on stderr: under `2>&1 | tee` it is JSON on screen too.
- Every line has `ts` (RFC 3339, UTC), `level`, `logger`, `msg` (a constant
  event name), the tags (`service`, `env`, `git_sha`) and the event's own
  fields, all flat (no nesting). A traceback goes into `exception`.
- Amounts are decimal strings, the unit in the key: `idle_usdc`,
  `margin_usd`, `spot_ubtc`, `perp_short_btc`.
- Library loggers (web3, urllib3, schedule) go through the same pipeline;
  they never log below `warning`, whatever `LOG_LEVEL` says: at `debug`,
  web3 would log every request's URL, API key included.
- Masked in every field and in the rendered line (`[redacted:<NAME>]` or a
  shortened form):
  - the value of `PRIVATE_KEY`, and of every
    environment variable whose name looks secret (`TOKEN`, `SECRET`,
    `PASSWORD`, `PRIVATE_KEY`, `API_KEY`, `PROVIDER_URL`, ...); a hex key
    in any spelling (with or without `0x`, any case, or as raw `bytes`);
  - by form, even when the bot does not hold them: URLs with a long opaque
    path or query segment, such as an API key (scheme and host stay),
    prefixed token shapes, and urllib3's path-only `url: /...`, quoted or
    not.
- Kept: transaction hashes and addresses. A bare `0x` + 64 hex digits is a
  private key's form and a transaction hash's too, so it is masked only as
  the value of a variable above: a key held in any other variable reaches
  the logs.

`tick` fields to watch:

| Field | Meaning; watch for |
|---|---|
| `spot_ahead_usd` | the unhedged delta at the top of the tick. Positive: spot ahead (net long); negative: hedge ahead (net short). Should stay within about `PERP_MIN_TRADE_USD` ($10). |
| `spot_held_by` | why stage 7 held a spot increase back, or `null`. `hedge_lag`: the spot leg is ahead of the short; once is normal, tick after tick the perp is not filling. `margin_refused`: the margin move was refused (see `margin_error`). |
| `spot_direction`, `perp_direction` | what each leg did; `none`: no trade. |
| `spot_clamped_by`, `perp_clamped_by` | why a step was smaller or skipped: `max_step`, `dust`, or (spot only) `usdc_available`; `null` with no trade: at target. |
| `perp_error` | set: the exchange refused the order; the tick goes on. Repeated: a real problem. |
| `perp_uncertain` | `true`: the outcome of the failed order is unknown; it may have applied. The next tick re-reads the venue. |
| `perp_short_btc` | the short held at the top of the tick. The fill of an order is not known when the tick logs, so this is where it shows, one tick later. Unchanged tick after tick while `perp_direction` is not `none`: the order's limit does not cross the spread, so nothing trades. |
| `perp_cloid` | the order's client order id: `0x` and 32 hex digits, as Hyper Core shows it. Set on every order the bot attempts, a failed one too: with `perp_uncertain` `true`, it finds the order on Hyper Core. |
| `perp_tx_hash` | the transaction that sent the order (the vault's `execute`), `0x`-prefixed; `null` with no order, or when sending it raised (see `perp_error`). |
| `perp_gas_used` | gas used by that transaction; `null` with no transaction. A batch must fit a small block ([Small and big blocks](#small-and-big-blocks)). |
| `refresh_error` | set: the market-55 refresh of stage 10 failed; the next tick retries. Repeated: a real problem, such as the alpha bot signer lacking `UPDATE_MARKETS_BALANCES_ROLE` or the NAV-jump breaker tripping (then deposits and exits revert too). |
| `refresh_uncertain` | `true`: the outcome of the failed refresh is unknown; it may have applied. `null` without `refresh_error`. |
| `refresh_tx_hash` | the transaction that sent the market-55 refresh of stage 10, `0x`-prefixed; `null` when the tick sent none (the order's transaction refreshed it, or the order is in doubt), or when the refresh failed. |
| `refresh_gas_used` | gas used by that transaction; `null` with no refresh. Must fit a small block ([Small and big blocks](#small-and-big-blocks)). |
| `margin_usd` | the Hyper Core account's value. Falling: losses, or margin running low. |
| `core_usdc` | the vault's USDC on Core spot, exact to Core's wei decimals for USDC (`weiDecimals`, 8): deposited, not yet margin. |
| `core_usdc_free` | the part of `core_usdc` a move to perp margin can take, exact as `core_usdc`: Core holds the rest (`hold`) for open spot orders. Below `core_usdc` only while the vault has such orders. |
| `deployable_usd` | `D` of stage 5: the capital the targets split. Jumps: a deposit or a withdrawal, or a change in the hold of a Core spot order (none with this bot); drifts: the BTC price, the hedge's PnL and funding. Negative only with the Core account below zero, which the tick funds or stops at (stage 6). |
| `margin_target_usd` | `M` of stage 5. `margin_usd` stays below it by less than 2 floors of `min_trade_usd` (2 floors plus `SPOT_MIN_TRADE_USD` when idle USDC is short too; stage 6). Further below, tick after tick: the margin stage is not moving (see `margin_error`). |
| `spot_tx_hash` | the swap's transaction, `0x`-prefixed. |
| `spot_gas_used` | gas used by that transaction; `null` with no swap. Must fit a small block ([Small and big blocks](#small-and-big-blocks)). |
| `margin_direction` | the margin move (stage 6): `to_core`, `to_perp`, or `none` (no move needed, or each part under the floor). |
| `margin_step_usd` | the move, exact to 6 decimals; `null` for `none`. |
| `margin_sent_usd` | what left the source, exact; `null` when nothing was sent. Below `margin_step_usd`: a `to_core` that found less USDC in the vault than the tick read (a redeem in between). |
| `margin_error` | set: the move failed; the legs ran with spot increases held back (`spot_held_by`), and the next tick tries again. Repeated: a real problem. A `to_core` refused every tick also keeps Core spot USDC off the margin: the margin stage tries the refill first and moves nothing to perp meanwhile; check the deposit path to Core. A `to_perp` above the market's margin transfer cap (`MaxUsdClassTransferUsd6`, `V`) is refused every tick, and spot increases stay held back meanwhile: the margin stage does not split a move, and it needs one above `V` only when `D` exceeds 6 x `V`. |
| `margin_uncertain` | `true`: the outcome of the failed move is unknown; it may have applied, so the tick stopped. `null` without `margin_error`. |
| `margin_tx_hash` | the move's transaction (the vault's `execute`), `0x`-prefixed; `null` with no move, or when sending it raised. A move that mined but sent nothing shows its hash only in `margin_error`. |
| `margin_gas_used` | gas used by that transaction; `null` with none. Must fit a small block ([Small and big blocks](#small-and-big-blocks)). |

A tick ended by its margin stage (a sent or uncertain move) logs the
same `tick` event: the read fields and the `margin_*` fields are set,
every leg and refresh field (`spot_*` but `spot_ubtc`, `perp_*` but
`perp_short_btc`, `refresh_*`, `spot_held_by`) is `null`. The next ticks log
`tick skipped: Core action pending` until the move settles. Why a
`margin_direction` of `none` with a shortfall: the shortfall is
`margin_target_usd` - `margin_usd`; a refill is that minus
`core_usdc_free`, as far as `idle_usdc` goes; each is under the floor.

`tick skipped: Core action pending` fields: the vault's last Core action,
which is still pending, so the tick did nothing.

| Field | Meaning; watch for |
|---|---|
| `action_class` | `transfer` (deposit to Core, margin between Core spot and perp): the only class that can be pending, as orders leave no pending record. |
| `action_nonce` | the vault's count of Core actions; the same nonce tick after tick is one action still waiting. |
| `pending_until` | the earliest the action can settle (RFC 3339, UTC); `null` when unused. |
| `timeout_at` | a transfer settles by then at the latest, whether Core shows its effect or not (`TransferTimeoutSeconds`); `null` for an action that waits for no effect. |
| `core_l1_block` | Core's L1 block at the read. |

## A first run, tick by tick

A real first run on HyperEVM mainnet, from an $85 deposit to a hedge in
five ticks, then two steady ones, each with the reason for what it did. For anyone
about to watch their own first run, or reading a `tick` event for the
first time. The rules are in [Running](#running) and the fields in
[Logs](#logs); this section only applies them.

### The run

- When: 2026-11-10, 06:48-06:56 UTC, HyperEVM blocks 50870445-50870867.
- The vault: `0x96e9eb78762719b517bcA95361320fe67C707316`, freshly
  created with `vault-admin`, its Hyper Core account never funded. The
  vault has been wound down since
  ([Winding down a vault by hand](#winding-down-a-vault-by-hand)), so its
  live state no longer shows this run; the transactions below do.
- Deposit: $85 USDC, all of it idle at the start.
- Configuration: `SCHEDULE_INTERVAL_SECONDS` 60, `MAX_STEP_USD` $25, the
  rest at the defaults: `MARGIN_LEVERAGE` (5), `PERP_MIN_TRADE_USD` ($10),
  `SPOT_MIN_TRADE_USD` ($5).
- The vault's oracle priced BTC at $74,536.25 (`btc_usd`) at every tick.
- Every transaction succeeded; no tick logged an error.

### The rule, in short

The tick ([Running](#running)) in numbers for this run:

- `D` (`deployable_usd`): everything the vault holds on both venues;
- spot target `S = D x 5/6`; the short follows the UBTC actually held;
- margin target `M = S / 5 = D / 6` (`margin_target_usd`);
- no move or trade under its floor, and no step above `MAX_STEP_USD`
  ($25). The floors: `SPOT_MIN_TRADE_USD` ($5) for a swap,
  `PERP_MIN_TRADE_USD` ($10) for an order, and `min_trade_usd`, the
  larger of the two ($10), for a margin move;
- inside a tick: the margin first (at most one move; a sent one ends the
  tick), then the spot leg, then the perp leg, then a market-55 refresh if no order
  went out.

### The run at a glance

| Time | Tick does | `D` | Margin / `M` | UBTC / short (BTC) | Transactions |
|---|---|---|---|---|---|
| 06:48 | startup | – | $0 / – | 0 / 0 | – |
| 06:49 | margin: vault -> Core spot | $85.00 | $0 / $14.17 | 0 / 0 | [move][t1] |
| 06:50 | margin: Core spot -> perp | $84.00 | $0 / $14.00 | 0 / 0 | [move][t2] |
| 06:51 | buy $25, short 0.00033 | $84.00 | $13.17 / $14.00 | 0 / 0 | [swap][t3s], [order][t3o] |
| 06:52 | buy $25, short 0.00033 | $83.88 | $13.16 / $13.98 | 0.00033392 / 0.00033 | [swap][t4s], [order][t4o] |
| 06:53 | buy $20.03, short 0.00027 | $83.77 | $13.16 / $13.96 | 0.00066784 / 0.00066 | [swap][t5s], [order][t5o] |
| 06:54 | dust on both legs: refresh | $83.70 | $13.18 / $13.95 | 0.00093541 / 0.00093 | [refresh][t6] |
| 06:56 | the same | $83.72 | $13.19 / $13.95 | 0.00093541 / 0.00093 | [refresh][t7] |

Every amount is the tick's read, before the tick's own actions (as in
the log).

### Startup (06:48:58)

- Log: `signer gas` (0.1548 HYPE, `batches_left` 967 at 0.1 gwei), then
  `bot started` with `short_btc` 0, `margin_usd` 0 and no `leverage`.
- Why: the vault's Core account does not exist yet, so there is no
  leverage to read. An unfunded account is logged, not refused: the ticks
  fund it. $85 is above the smallest vault the bot can fund, $66
  ([Hyper Core: the vault's own account](#hyper-core-the-vaults-own-account)).

### Tick 1 (06:49:04): the first margin move

- Start: idle USDC $85.00, Core spot $0, margin $0; UBTC 0, short 0
  (`idle_usdc`, `core_usdc`, `margin_usd`, `spot_ubtc`,
  `perp_short_btc`: the tick's reads, before it acts). Dollar values in
  parentheses are at the run's BTC price, $74,536.25.
- Log: `margin_direction` `to_core`, `margin_step_usd` 14.166666,
  `margin_gas_used` 610,664; every leg field `null`.
- Why: all $85 is idle, so `M` = 85 / 6 = $14.17 and all of it is
  missing. The margin moves first, one hop per tick: HyperEVM -> Core
  spot here. A move leaves a Core action pending, so the tick ends; the
  legs wait for the margin.

### Tick 2 (06:50:11): Core spot to perp, minus the activation fee

- Start: idle USDC $70.83, Core spot $13.17, margin $0; UBTC 0, short 0.
- Log: `core_usdc` 13.166666, `deployable_usd` 84.00, `margin_target_usd`
  14.00, `margin_direction` `to_perp`, `margin_step_usd` 13.166666,
  `margin_gas_used` 460,335.
- Why: $14.17 left the vault, but Core spot shows $13.17. Core takes a
  one-time fee of `CORE_ACTIVATION_FEE_USD` ($1) from an account's first
  credit (the Core ledger names it `accountActivationGas`). `D` drops to
  $84, so `M` = $14.00. The move is the smaller of the free Core spot USDC
  and the shortfall: $13.17.
- No `tick skipped: Core action pending` between ticks 1 and 2: the move
  had settled within the 60-second interval.

### Tick 3 (06:51:21): the first pair

- Start: idle USDC $70.83, Core spot $0, margin $13.17; UBTC 0, short 0.
- Log: `margin_direction` `none`; `spot_target_ubtc` 0.00093914,
  `spot_step_usd` 25.00 (`spot_clamped_by` `max_step`); `perp_target_btc`
  0.00033392, `perp_step_btc` 0.00033.
- Why, margin: `margin_usd` $13.17 is $0.83 short of `M`, under the $10
  floor, so nothing moves. The remainder stays until a deposit or a price
  move grows it.
- Why, spot: `S` = 84 x 5/6 = $70, or 0.00093914 UBTC at $74,536.25.
  The step is clamped to `MAX_STEP_USD`. The swap returned 0.00033392
  UBTC, 0.44 % under the planned 0.00033540 (the pool's fee and price).
- Why, perp: the tick re-reads the UBTC held and sizes the short to it,
  not to the plan. Core takes BTC orders in lots of 0.00001 BTC, so the
  order rounds down to 0.00033. It goes out as an IOC order through the
  vault's CoreWriter fuse and fills within Core's block.

### Tick 4 (06:52:32): the second pair

- Start: idle USDC $45.83, Core spot $0, margin $13.16; UBTC 0.00033392
  ($24.89), short 0.00033 BTC ($24.60).
- Log: `spot_ahead_usd` 0.29; `spot_step_usd` 25.00 (`max_step`);
  `perp_target_btc` 0.00066784, `perp_step_btc` 0.00033
  (`perp_clamped_by` `max_step`).
- Why: the short is $0.29 behind the spot, the rounding of tick 3. Spot
  is still $45 under target, so another clamped $25. The perp gap is now
  0.00033784 BTC ($25.18), over `MAX_STEP_USD`, so the order is clamped
  too and rounds down to 0.00033.
- `D` fell by $0.12 since tick 3, mostly the swap's cost: $25 bought
  UBTC worth $24.89.

### Tick 5 (06:53:44): the last pair

- Start: idle USDC $20.83, Core spot $0, margin $13.16; UBTC 0.00066784
  ($49.78), short 0.00066 BTC ($49.19).
- Log: `spot_step_usd` 20.03 (`spot_clamped_by` `null`);
  `perp_target_btc` 0.00093541, `perp_step_btc` 0.00027.
- Why: what is left to the spot target is under the $25 step, so the
  swap buys exactly that. The short follows the UBTC now held, 0.00093541,
  rounded down to 0.00093.

### Tick 6 (06:54:52): dust on both legs, a refresh

- Start: idle USDC $0.80, Core spot $0, margin $13.18; UBTC 0.00093541
  ($69.72), short 0.00093 BTC ($69.32).
- Log: `spot_direction` and `perp_direction` `none`, both
  `*_clamped_by` `dust`; `refresh_gas_used` 301,225.
- Why: the spot gap is $0.03, under the $5 floor. The perp gap is
  0.00000541 BTC ($0.40): under the $10 floor, and below one lot anyway.
- With no order this tick, the bot refreshes market 55: the vault stores
  its Core account's value on chain, so its NAV, deposits and withdrawals
  price the hedge at Core's current value (the tick's last item in
  [Running](#running)).

### Tick 7 (06:56:00): the steady state

- Start: as tick 6, the margin at $13.19 (`margin_target_usd` 13.95).
- Log: the same as tick 6.
- Why: nothing moved, so the tick repeats the last one. The bot was
  stopped after this tick.

### After the run

Read after the bot stopped, with `vault-admin status` and the info API;
the margin had moved by a cent since tick 7's read.

- Net delta (`spot_ahead_usd`): +$0.40, UBTC worth $69.72 against a
  short of $69.32. The hedge is within one lot.
- Vault value: $83.72, $1.28 (1.5 %) under the $85 deposit. The $1
  activation fee, plus about $0.30 of swap cost ($70.03 paid for UBTC
  worth $69.72).
- Leftovers under the floors: $0.80 of idle USDC, and the margin $0.75
  short of `M`. Both stay until a deposit or a price move makes a step
  worth sending.
- Margin: $13.20, held cross at Core's default 20x. The info API's
  `liquidationPx` read $87,714, about 17.5 % above the mark of $74,637
  ([The liquidation price, from precompiles](HYPERCORE.md#the-liquidation-price-from-precompiles)
  has the formula and the distance table).
- Largest transaction: the first margin move, 610,664 gas. Every
  transaction fit a small block
  ([Small and big blocks](#small-and-big-blocks)).

### Later the same day: an order in doubt

The bot was started again at 09:10 on the same vault. A $75 deposit
during that run shows a failed order corrected by the next tick.

- 09:14 and 09:15: `D` jumped from $83.74 to $158.71, so `M` became
  $26.45. Two margin moves took the $12.97 shortfall to perp
  ([to Core][s1], [to perp][s2]). No activation fee this time: the
  account already existed.
- 09:16 ([swap][s3]): a clamped $25 swap went through. Sending the order
  raised an RPC error, `invalid block height`. Expect errors like it now
  and then: the likely cause is a load-balanced RPC endpoint answering
  from a node that has not seen the latest block yet. The order's
  outcome was unknown, so the tick logged `perp_error` ("outcome
  unknown") with `perp_uncertain` `true`. It sent no refresh: an order
  in doubt may still be waiting to be mined, and the refresh would take
  its nonce.
- 09:17 ([order][s4]): the re-read short was still 0.00093 BTC, so the
  order had not applied. `spot_ahead_usd` was $25.23, over
  `PERP_MIN_TRADE_USD` ($10): the spot leg held back (`spot_held_by`
  `hedge_lag`), and the perp leg sent the order again.
- 09:18-09:19: two more pairs, `spot_ahead_usd` back under $1.10.
- 09:21 ([refresh][s5]): dust on both legs again, at 0.00177547 UBTC
  against a short of 0.00177 BTC.

Nothing in the bot remembered the failed order: the tick that followed
saw the gap in its own reads and closed it. This is the design, and it
is what makes the bot robust against such errors:

- the bot keeps no state between ticks; every tick re-reads both venues
  and works towards the same targets (a convergent controller);
- a failed, lost or duplicated action therefore costs one tick, not a
  stuck bot: each leg trades towards its target from either side, so an
  order applied twice is undone on the next tick, at the cost of its
  fees. Here the RPC error cost a minute of $25 unhedged UBTC, and no
  one had to step in;
- the same holds for an RPC timeout, a dropped transaction or a
  restart: the next tick starts from what the venues hold.

[t1]: https://hyperevmscan.io/tx/0x9896ecd14c272580b0fe315c0d52d6019987ca76a116b06998d3406106eb2070
[t2]: https://hyperevmscan.io/tx/0xe49e566ffdecf233dd10934345a27b1566fa3088ebb476349dfd55c441787a82
[t3s]: https://hyperevmscan.io/tx/0x3b8aadb7a0adc3375d6603f8eb18a18a8ed65f46baf76ef5de9f38fc60694c23
[t3o]: https://hyperevmscan.io/tx/0x9e20e268d3c2e386a71b17fea098463592b8ec0e69cf1dfb7438f74ff91c0893
[t4s]: https://hyperevmscan.io/tx/0x79973298e64b3d77295a62de7b865b0cf6eb3961adf65ed1c4cbdbe07258b59f
[t4o]: https://hyperevmscan.io/tx/0x3cd8b1396db73b8d0666ef4f8f9752e82a381026710c7262d971f42eb06cd73e
[t5s]: https://hyperevmscan.io/tx/0xe0a793e79053e0db8a5927c7bdfea32f8eae7172cfe8d2562217514145371a2d
[t5o]: https://hyperevmscan.io/tx/0x51e7fffef58b6610e08810f3dbe9910d479e90563e281f6d05d0a17f226f572c
[t6]: https://hyperevmscan.io/tx/0xd6c79f277bf6e177cd35451fb530b0bfc08733696f2fe764a2a2d067ad3f1d2b
[t7]: https://hyperevmscan.io/tx/0x0faa5546b1fd8a52585108c8304584b0efc8ca42b3abdb50dd72ea9a6ddd5ada
[s1]: https://hyperevmscan.io/tx/0x11e3a84c1cfbc2e67e0611ea3e27a1dc8d5d899a663fe6c408da12edda5a3f85
[s2]: https://hyperevmscan.io/tx/0x0f4648350676ed014f6fb0723229901d3894dff392f0592f67251db3b810a9c9
[s3]: https://hyperevmscan.io/tx/0x55a152ad4bf9d4eda03de2bdffa5bb60214aaafe0891dba974a9b5abecd3a337
[s4]: https://hyperevmscan.io/tx/0xdf3c714051866b501b4e6660ebefb0c4fd5de2747e38c374cd6b818ed6675819
[s5]: https://hyperevmscan.io/tx/0x0475ba3bb886ff97dc78642f4924ecc8ec83b20e8d8c9264a66e896c3b535e8a

## Winding down a vault by hand

How to turn a running vault back into USDC and pay it out. For anyone
ending a run, or paying out more than the vault's idle USDC. No code in
this repository unwinds the legs, so each step below is a transaction you
send yourself, through the SDK and this repository's classes. Every step
and pitfall below has been tried on HyperEVM mainnet.

### Before you start

- Stop the alpha bot. A tick would buy the spot back, and margin moves
  would refill the perp account.
- Use the alpha bot's own environment in every terminal: the classes
  below are built from its configuration (`config.load_config`), which
  needs every variable the alpha bot needs, `PLASMA_VAULT_ADDRESS`
  included.
- Use the node the alpha bot runs on. `config.refuse_unless_mainnet`
  checks the node's client version as well as the chain id, and refuses
  a reth-based HyperEVM node, as some RPC providers run, as a fork.
- The public HyperEVM node fails some reads with "invalid block height".
  A failure while a transaction is being built, before it is signed, is
  safe to retry at once. After any other failure, read the state again
  before you send anything.
- One key with ALPHA (the `execute` calls) and FUSE_MANAGER (the
  substrate grants), as the alpha bot signer holds after `provision`.
- Before every `execute`, wait until no Core transfer is pending
  (`CoreVenueVault.pending_state`): while one is, `execute` reverts.
- An `execute` call: build the fuse's action (for example
  `HyperCoreMarginFuse(hyperevm.HYPERCORE_MARGIN_FUSE).enter(...)`) and
  send `PlasmaVault(vault).execute([action]).send(ctx)`, with `ctx` the
  alpha bot's `Web3Context`. The legs' `step_towards` and
  `CoreVenueVault` do this themselves.
- `vault-admin status` shows both legs, Core spot and the pending action
  at any point; run it before you start and after every step.

### 1. Unwind both legs, in rounds

- Each round sells part of the UBTC (`SpotLeg.step_towards` at a target
  of 0, capped in USD), then buys the short back to the UBTC left
  (`PerpLeg.step_towards`, target: the UBTC in BTC, `alpha_bot.ubtc_to_btc`).
  These are the tick's stages 8 and 9 at a target of zero.
- Size a round below the BTC per-order cap (`ORDER_CAP_STEPS` ×
  `MAX_STEP_USD` at `provision`; `vault-admin verify` prints it as "BTC
  order cap"), with room for the order's price offset
  (`PERP_SLIPPAGE_BPS`): the order fuse checks the size at the limit
  price. At the defaults, a $45 round under a $50 cap.
- Split the UBTC into equal rounds: n = ceil(UBTC value / round size),
  each round the UBTC value / n. Let the last round sell all of it (no
  cap): a remainder under `SPOT_MIN_TRADE_USD` ($5) cannot be sold. The
  last buy-back then closes the whole short, which is always on the lot
  grid.
- Keep every buy-back at or above `PERP_MIN_TRADE_USD` ($10): a smaller
  short stays open, and its margin stays on Core.
- Orders leave no pending record: Core runs an order a few seconds after
  the vault queues it. Read the short (`PerpLeg.read_short_btc`) every
  few seconds until it changes, for up to about 30 s, before the next
  round; on mainnet, it usually changes by the first read. A short that
  moved by less than the order was partly filled. If a buy-back did not
  fill, or only partly, buy back to the UBTC again before you sell more
  spot.
- Each buy-back is floored to the lot grid, so after a round the short
  is up to one lot (0.00001 BTC) above the UBTC.
- Costs: a swap pays the two pool fees of its path (0.05 % and 0.30 %)
  plus price impact; on mainnet, about 0.3-0.4 % of the amount. Gas: a
  swap about 480-510k, an order about 410-435k, both under the small-block
  budget.

### 2. Perp margin to Core spot

- `HyperCoreMarginFuse.enter(usd6=..., to_perp=False)` through `execute`.
- The amount: at most `withdrawable` (`HyperCoreReader.withdrawable`),
  which equals the account value once the short is closed, and at most
  the margin transfer cap (`MaxUsdClassTransferUsd6`).
- The vault waits for the market's transfer window, a few seconds.

### 3. Add the route from Core back to HyperEVM

`provision` grants no way back from Core. Add it, in two calls:

- `PlasmaVault.add_fuses` with the `HyperCoreSendFuse`
  `0x0C7b6788716eD1563De79743C2b7690D82f7C999`:
  - It belongs to the same market-55 set as the fuses `provision` adds.
  - [IPOR's Fuse Whitelist](#the-hyper-core-market) lists that set as
    deprecated, and a replacement
    set as active.
  - Do not add the replacement's send fuse. Each set's fuses and
    pre-hooks keep the vault's pending-action state together, so a vault
    uses one set only.
  - A redeployed copy of a send fuse is not whitelisted, and the IPOR
    app shows what it holds as unknown.
- `PlasmaVault.grant_market_substrates` for market 55. The grant replaces
  the whole list, so pass the substrates the market has now
  (`PlasmaVault.get_market_substrates`) plus three:
  - the destination: the USDC system address
    (`HyperCoreSubstrates.destination(USDC_SYSTEM_ADDRESS)`);
  - a send cap for token 0 (`HyperCoreSubstrates.send_cap(0, max_wei)`,
    in Core wei, 8 decimals for USDC), above the amount you will send:
    for example the vault's total assets, rounded up;
  - a loose NAV-jump limit
    (`HyperCoreSubstrates.config(HyperCoreConfigKey.MAX_NAV_JUMP_BPS, 2**64 - 1)`,
    the largest value the contract accepts). The send stores market 55 as
    its value minus the amount sent. If Core drops the send, the full
    value comes back when the transfer times out
    (`TransferTimeoutSeconds`, 600 s by default), the NAV-jump breaker
    trips, and every read of market 55 reverts, a retry of the send
    included. With the loose limit, the next refresh books it.
- Read the list back. A list without the Core USDC or the BTC perp
  substrate breaks the vault's valuation.
- This step moves no money; it can come first, so that a broken grant
  shows before anything is sold.

### 4. Core spot to HyperEVM

- `HyperCoreSendFuse.send_asset` through `execute`: destination
  `USDC_SYSTEM_ADDRESS`, `SPOT_DEX` as both source and destination,
  token 0.
- `amount_wei` is in Core wei, 8 decimals for USDC. It must be a multiple
  of 100, as it must convert to the EVM's 6 decimals and back: any other
  amount reverts (`HyperCoreSendFuseAmountNotRepresentable`).
- Core charges a fee on top of the amount, and drops a send of the whole
  balance. The fee measured 0.00145-0.0045 USDC per send; after a send,
  the fee is Core spot's drop minus the amount sent
  (`vault-admin status` shows Core spot). Leave a reserve of ten times
  the fee or more: amount = free Core spot USDC - reserve, rounded down
  to a multiple of 100 wei. $0.05 is enough on mainnet.
- The vault waits until the USDC lands on HyperEVM; on mainnet, in the
  next block.
- Hyperliquid's docs:
  [HyperCore and HyperEVM transfers](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/hypercore-less-than-greater-than-hyperevm-transfers)
  (system addresses, the route both ways).

### 5. Remove the route again

- Grant market 55 its original list (`grant_market_substrates`, without
  the three substrates of step 3). `vault-admin` runs `verify` before
  `request-withdraw`, `release` and `redeem`, and `verify` refuses those
  substrates as unexpected. The send fuse itself may stay.
- Dropping the loose NAV-jump limit is safe after step 4: what is left
  on Core is far below the NAV-jump floor (`NavJumpFloorUsd6`).

### 6. Redeem

- `request-withdraw`, `release`, `redeem`, as in
  [Withdrawing](#withdrawing).
- Request fewer than all the signer's shares: the reserve on Core counts
  in the share price but is not idle USDC, and `release` refuses a payout
  above the idle USDC. Request at most idle USDC / share price, minus a
  margin: shares worth about twice the Core reserve stay behind.
- `redeem` can pay a little less than `release` quoted, by about the
  Core fee: the refresh before it books the fee, which the send's stored
  value did not subtract.
- Left behind: the reserve on Core, the shares you kept, and the alpha
  bot signer's HYPE. `vault-admin status` shows what is left.
