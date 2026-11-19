# Delta-neutral alpha bot: development

How to change and extend the alpha bot. To set it up and run it, read
[SETUP.md](SETUP.md) first.

The code is the package `delta_neutral_alpha`, in
`src/delta_neutral_alpha/`; the file names below are relative to it. The
tests (`tests/`) import the installed package (`uv sync` installs it,
editable). The two commands are `[project.scripts]` in `pyproject.toml`:
`alpha-bot` calls `main.main`, `vault-admin` calls `vault_admin.run`.

## Contents

- [Checks](#checks) – formatter, linter, type checker. Before every commit.
- [Running the tests](#running-the-tests) – the HyperEVM fork, Docker,
  `FORK_PROVIDER_URL`. Before every commit.
- [Configuration parsing](#configuration-parsing) – `config.py`: the
  environment to typed settings. When adding or changing a setting.
- [The tick loop](#the-tick-loop) – `alpha_bot.py`, `main.py`: how the two
  legs are driven, tick by tick. When changing the strategy.
- [The spot leg](#the-spot-leg) – `spot_leg.py`, `sent_tx.py`: how the
  vault's UBTC holding moves towards a target. When changing how the bot
  trades spot.
- [The perp leg](#the-perp-leg) – `perp_leg.py`: how the short BTC perp on
  Hyper Core moves towards a target. When changing how the bot hedges.
- [The Hyper Core venue](#the-hyper-core-venue) – `core_venue.py`,
  `core_venue_vault.py`, `hl_info.py`, `hl_precision.py`, `core_scales.py`,
  `validation.py`: how the bot talks to the exchange the hedge lives on,
  from the vault's own Core account. When changing what the perp leg asks
  of it.
- [Hyper Core facts](#hyper-core-facts) – measured on mainnet: leverage,
  margin mode, the liquidation price and its distance, `withdrawable`,
  account modes, moving USDC back from Core, BTC's volatility and funding.
  When changing the perp leg, the margin step or the vault's guards.
- [Logging](#logging) – `logging_config.py`: structured events, the
  redaction, how to log a new field. When adding a log event or a secret.
- [Extending: what the code leaves out](#extending-what-the-code-leaves-out)
  – designs for what README's limits leave out: returning excess margin,
  withdrawals beyond idle USDC, liquidation monitoring, pricing UBTC from
  Hyper Core, refreshing the market value only when the mark moved, and
  smaller extensions. When taking the example towards production.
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
- The sandbox vault is set up by `provisioning.provision` (`clone_vault`,
  then `configure_vault`: roles, fuses, substrates, dependency graph,
  Hyper Core pre-hooks, price sources), the same code `vault-admin
  provision` runs on mainnet. Its Hyper Core guards are `SANDBOX_GUARDS`
  (`tests/conftest.py`): `V` is the deposit, the order cap is sized for
  `DEFAULT_MAX_STEP_USD`. The tests check the gas of each of its
  transactions against mainnet's block limits: only the clone may need a
  big block.
- `tests/test_vault_admin.py`: the mainnet refusals (one of them against
  the fork), the big-block flag handling and the `status` output, over stubs.
- `provisioning.verify` reads a vault back and lists every difference from
  what `provision` sets up (a failed read included); the sandbox tests
  assert it finds none. Not checked: price feed freshness (the USDC feed
  reports `updatedAt` 0).
- Hyper Core guards (`provisioning.HyperCoreGuards`): two numbers, `V`
  and the order cap, determine the whole market-55 substrate set
  (`substrates()`, pinned to literal values in
  `tests/test_provisioning.py`). `verify` takes neither: `read_back`
  decodes them from the granted BTC position and order caps (a
  `ValueError` says why it cannot), then the granted set must equal the one
  rebuilt from them, so a guard that disagrees with the others is
  reported. `verify` returns a `Verification`: the problems and the guards
  read back, which `vault_admin.report` prints. A new guard goes into `substrates()`; if it needs a number
  `V` does not determine, it becomes a field, and `read_back` must recover
  it. The order cap is checked against `MAX_STEP_USD` (`order_cap_usd6`).
- Hyper Core precompiles (`tests/core_precompiles.py`): on the fork they
  are empty accounts, and a market-55 valuation reverts on the empty
  answer. A test that refreshes market 55 installs stubs first (`install_*`;
  each answers every call with one constant) and asserts the value the
  stubs imply, never 0.
- Every deposit and exit runs market 55's capital-flow pre-hook, which
  reads `0x810` (does the vault have a Core account?) first. The `sandbox`
  fixture stubs it as false, the answer mainnet gives a new vault; a test
  that deposits or exits with a Core account stubs the rest
  (`test_a_deposit_refreshes_the_hypercore_market`,
  `test_request_release_and_redeem`).
- Share counts and block time: a vault from `FusionFactory` carries the
  DAO's management fee (`PlasmaVault.get_management_fee_data`), which
  accrues per second. A deposit first mints fee shares for the fee
  accrued since the last deposit or exit, which dilutes its own shares;
  `preview_deposit` ignores the fee. Anvil stamps blocks with the wall
  clock, so that accrual varies from run to run, and a share count
  compared against a preview is off by a share or more whenever a second
  has passed since that deposit or exit. Compare against a deposit made at the same timestamp
  (`AnvilForkContainer.set_next_block_timestamp`, inside a snapshot), as
  `test_a_deposit_refreshes_the_hypercore_market` does.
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
- Hyper Core read precompiles (`0x800`-`0x813`: positions, balances,
  prices, the Core block number) answer only on HyperEVM itself; on the
  fork they are empty accounts, and a read returns no data.
  `tests/core_precompiles.py` installs stubs (`anvil_setCode`) for the
  reads the fuses and the SDK use, listed there; the other addresses in
  the range stay empty. A stub answers every call with one fixed value,
  whatever the input (the user, token or market); a test changes the value
  by installing the stub again. Where a fuse acts on a stubbed value, the
  stub carries mainnet's: `tokenInfo(0).evmContract` is USDC's
  CoreDepositWallet (`USDC_CORE_DEPOSIT_WALLET`, `tests/test_sandbox.py`):
  the deposit fuse deposits through it and checks that its `token()` is the
  USDC ERC-20.
  `tests/test_core_precompiles.py` checks that the SDK's `HyperCoreReader`
  reads back exactly the stubbed values.

## Configuration parsing

`config.py`: the environment to typed settings. When adding or changing a
setting.

- `load_config(env)` parses and checks every variable once, before the first
  tick, into an `AppConfig`. A bad value raises `ConfigError` naming the
  variable. It takes a mapping, not `os.environ`, so tests pass their own.
- An empty variable counts as unset.
- Secrets (`SECRET_VARS`: `PRIVATE_KEY`) are not on `AppConfig`: a frozen
  dataclass prints every field, in any traceback. `read_secret` hands each
  one straight to its consumer.
- Chain facts (tokens, decimals, router, fee tiers) come from `hyperevm.py`,
  never from the environment.
- Fixed in code, not settings: `PERP_COIN` ("BTC"), `SPOT_MIN_TRADE_USD`
  ($5), `PERP_MIN_TRADE_USD` ($10). The margin step's moves use the
  larger of the two floors as well, so a larger floor also leaves a larger
  margin shortfall unmoved: at most 2 x that floor + the spot floor ($25
  with these values; the comment above the floors in `config.py`). It
  also raises the smallest vault the bot can fund
  (`alpha_bot.smallest_fundable_usd`, $66 with these values for a fresh
  account; more once a first move has left USDC on Core spot).
- `PLASMA_VAULT_ADDRESS` is also `PerpLegConfig.address`: the vault is
  its own Hyper Core account.
- Check across settings (`AppConfig.__post_init__`): `MAX_STEP_USD` below
  the larger of the two legs' `min_trade_usd` is refused, since every step
  would clamp to dust.
- `refuse_unless_mainnet(provider_url)`: `ConfigError` unless the node is
  HyperEVM mainnet, by three tells (a local URL, the chain id, the client
  version), or when it does not answer. The alpha bot and `vault-admin`
  both run it before connecting: a fork has no Hyper Core. Its messages
  name the host only, never the URL (it may carry an API key). Tests pass
  their own `identify` instead of reading a node.
- `main.py` calls `load_config` and `refuse_unless_mainnet` once, at
  startup.

## The tick loop

`alpha_bot.py`, `main.py`: how the two legs are driven, tick by tick. When
changing the strategy. What a tick does, step by step, is in
[SETUP.md](SETUP.md#running).

- `main.py` builds everything: the configuration, both signers, the Hyper
  Core venue (`core_venue_from_config`, once), the legs, `AlphaBot`. Then
  `AlphaBot.start` (once) and the scheduler, which calls
  `AlphaBot.do_fusion` every tick.
- `AlphaBot.from_config` hands the one venue to the perp leg and to the
  bot itself, as its `CoreAccountProtocol`: the vault-wide state no leg
  owns. It extends `CoreAccountReads`, the first two reads below, with
  the refresh and the two transfers. Five methods:
  - `pending_state()`, the tick's first step: while the vault has a Core
    action pending, its `execute` reverts for every caller, spot swaps
    included, so the tick stops there;
  - `core_usdc()`, read in step 2: the vault's USDC on Core spot, deposited
    but not yet perp margin, logged as `core_usdc` (the total, which the
    NAV counts) and `core_usdc_free` (what a move to perp can take, and
    what `D` counts). A failed read raises, like every Core read before
    the legs: nothing has been sent yet;
  - `refresh_core_market()`, the tick's last step, sent only when the
    perp leg mined no order (an order's `execute` refreshes market 55
    itself) and none is uncertain: an uncertain order may be unmined,
    and the SDK reads the nonce at `"latest"`, so the refresh would
    reuse it. The tick wraps its outcome in a `RefreshReport`, logged as
    `refresh_tx_hash` and `refresh_gas_used`. A `CoreVenueError` from it
    is reported as `refresh_error` (`refresh_uncertain` for an unknown
    outcome), as the perp leg reports an order's: raising would lose the
    tick's event, and a refresh the NAV-jump breaker refuses would
    refuse again after every restart;
  - `transfer_to_core(usdc)` and `transfer_to_perp(usd)`: the margin
    step's moves, EVM USDC to Core spot and Core spot to perp margin
    (`CoreVenueVault` below), called by the tick's step 6 through
    `AlphaBot._move_margin`.
- `AlphaBot.tick` returns a `FullTick`, a `MarginMoveTick` when its
  margin step sent a move or cannot tell whether it did, or a
  `SkippedTick` when it stopped at a pending action. A `FullTick` holds
  what steps 2-5 read and computed in `FullTick.reads` (a `TickReads`),
  the margin step's outcome (`margin`, a `MarginStepReport`: no move, or
  a refused one), and what each leg did; a `MarginMoveTick` holds the
  reads and the move. The tick event's `spot_ubtc` and `perp_short_btc`
  are `reads.held_ubtc` and `reads.short_btc`, from the top of the tick;
  the legs read again before they step, and the perp leg's target,
  direction and step come from its own read, so on a venue that moved in
  between, `perp_short_btc` and the step do not add up. `do_fusion` logs
  a `FullTick` or a `MarginMoveTick` as one `tick` event, its fields
  from `tick_fields` (the same keys for both: a `MarginMoveTick`'s leg
  and refresh fields are `None`), and a `SkippedTick` as `tick skipped:
  Core action pending`, from `skipped_tick_fields` (pure functions: tests
  check them without a chain).
- `vault-admin status` shares the tick's wiring: `spot_leg_from_config`
  builds the spot leg for both, and `core_venue_from_config` the one venue
  that is both the perp leg's and the Core account. `read_status` makes
  the tick's reads in the tick's order, the pending state first, but
  neither stops at a pending action nor at an unfunded account it cannot
  fund (step 6): it shows them.
  It takes the venue as `CoreAccountReads`, so pyright refuses a send
  through `core` there. Both turn the reads into a `TickReads` through
  `tick_reads` (targets and delta included), and `status --json` takes
  the tick event's read fields from `read_fields`: a field that
  `read_fields` emits reaches both. A new read itself is made in both, and
  the text of `status` (`format_status`) shows it by hand.
- `vault-admin` quotes deposits and exits at the price the capital-flow
  pre-hook's refresh sets (`read_fresh_quote`): `totalAssets` with each
  market of `REFRESHED_MARKETS` (55 and its dependencies) revalued by its
  balance fuse, converted as `updateMarketsBalances` stores it, the
  quote's reads at one block (`VaultQuoteReads`, through `ctx.at_block`).
  `read_withdrawal` records a refused quote rather than raising, so
  `status` and `request-withdraw` go on; `redeem` refuses through
  `WithdrawalStatus.payout_usdc`. The balance fuses come from
  `provisioning.BALANCE_FUSES`, which `configure_vault` adds too: a new
  market goes there once. Fees are not modeled: the sandbox clone's
  performance fee makes a redeem pay less than the quote after a gain.
  `test_the_quote_is_the_total_the_vault_s_refresh_stores` holds the
  quote to the vault's own refresh.
- Targets: `capital_targets` (the margin rule), a pure function returning
  `CapitalTargets`: `D` (idle USDC + the spot's value + Core spot's free
  USDC + the Core account's value), `S = D x L / (L + 1)`, `M = S / L` and
  `S` in UBTC, floored; exact `Fraction`s. `D` is signed (status passes an
  unfunded account's value as it is); `S` and `M` use `max(D, 0)`. A fixed
  point, not a ratchet: a swap or a transfer to Core moves value between
  the terms and leaves the sum alone. `L` is a parameter
  (`MARGIN_LEVERAGE`, 5, at the call site). Core spot's USDC and the
  account's value are added as separate balances, as Core keeps them
  apart in its standard account mode. Only the free part of Core spot's
  USDC counts (`CoreSpotUsdc.free`): USDC held by an open Core spot order
  cannot reach the margin, so `D` moves when such an order opens or
  closes, and differs from the NAV (market 55 counts the total) by the
  hold. The bot places no Core spot orders, so the hold is 0.
  `tick_reads` calls it, for the tick and for `vault-admin status` alike.
- Margin step: `margin_step`, a pure function returning one `MarginStep`
  towards `M`: `to_core` (vault USDC to Core spot), `to_perp` (Core spot
  to the perp margin) or `none`. With `margin_shortfall = M - margin`, it
  refills Core spot first (`min(margin_shortfall - core_free, idle)`),
  then moves it to perp (`min(core_free, margin_shortfall)`), where
  `core_free` is `CoreSpotUsdc.free`: held USDC cannot reach perp.
  Refilling first takes one move fewer when Core spot holds part of the
  shortfall. A move under the floor (`min_trade_usd`, as
  for the legs) is never sent. Excess margin (a negative shortfall) moves
  nothing: the step never moves USDC back. Each move is checked against
  the floor alone, so a shortfall whose refill and move are each under the
  floor stays: up to two floors, whatever idle holds; up to two floors plus
  the spot leg's floor when idle is short too. It clears on a deposit or a
  price move. Amounts are floored to 6 decimals, the resolution of both
  transfers. The tick runs it as step 6, before the spot leg, with
  `AppConfig.min_trade_usd` as the floor, and sends the move through
  `AlphaBot._move_margin`. A sent or uncertain move ends the tick (a
  `MarginMoveTick`): it makes a Core action pending, so the legs would
  only fail. A refused move (`CoreVenueError`) is reported in
  `MarginStepReport.error`, as a failed refresh is, and the tick goes on
  with spot increases held back (below), unless the account is unfunded:
  then the tick raises (`AlphaBot.tick` below). A refused refill blocks
  the move to perp, with no fallback. `margin_step`'s docstring gives the
  reasons.
- The spot leg may not outrun the hedge or the margin: an increase waits
  while the margin move is refused, or while the spot is ahead by a gap
  the perp leg would trade (`PerpLeg.would_trade`: the gap floored to the
  lot grid, at the mark, is at least the perp leg's `min_trade_usd`). A
  gap the perp leg will not trade is the resting state, so waiting for it
  would hold the spot leg back for good. The delta is signed: a hedge
  ahead of the spot never blocks an increase; a decrease is never blocked.
  `FullTick.spot_held_by` names the reason: `hedge_lag` or
  `margin_refused`, the latter when both apply.
- The perp leg aims at the UBTC re-read after the swap, not at the planned
  step: fees and price impact make them differ.
- `SpotLegProtocol`: what the tick needs from the spot leg. Tests stub it
  (`tests/test_tick.py`, offline); the perp leg runs there over a stubbed
  `CoreVenue`, and the bot's Core account is a `StubCoreAccount`
  (`tests/core_stubs.py`).
- Nothing is caught in `do_fusion`: a tick that raises stops the process.
  A failed margin move, the perp leg's order errors and a failed refresh
  do not raise; they appear in the `tick` event (`margin_error`,
  `perp_error`, `refresh_error`).
- `check_signer_gas`: the alpha bot signer's HYPE, once at startup.

## The spot leg

`spot_leg.py`, `sent_tx.py`: how the vault's UBTC holding moves towards a
target. When changing how the bot trades spot.

- `SpotLeg.step_towards(target_ubtc, max_step_usd)`: at most one swap
  towards the target, then a `StepReport`. Call it every tick, without end:
  `direction == "none"` means nothing to do at this target and price, not
  done. Each call re-reads the chain, so a missed or repeated call is
  corrected by the next one.
- `StepReport.tx`: the swap's transaction, a `SentTx` (`sent_tx.py`: hash
  and gas used) when a swap was sent, `None` exactly when `direction` is
  `"none"`; a report built otherwise raises.
- `max_step_usd` takes `Decimal` or `float`, so one cap can serve both
  legs (the perp leg's is `Decimal`).
- Position: the vault's UBTC balance (`SpotLeg.read_position_ubtc`). UBTC is
  held unlent.
- Other reads: `SpotLeg.read_idle_usdc` (the vault's undeployed USDC) and
  `SpotLeg.usdc_per_ubtc` (from the vault's price oracle). Size a target
  with this price, not another feed: the leg trades on it.
- Increase: USDC → UBTC. Decrease: UBTC → USDC. Both through the vault's
  universal swapper fuse, routed via WHYPE (`SpotLegConfig.increase_path`,
  `decrease_path`; built with `dex.encode_path`).
- Limits on one step, reported in `StepReport.clamped_by`:
  - `max_step_usd`: positive and finite, or None for the whole gap;
  - an increase spends at most the USDC the vault holds;
  - no trade below `SpotLegConfig.min_trade_usd` (dust).
- Slippage: a `SlippageGuard` gives the minimum output of each swap; inject
  your own. `OnChainCapOnlyGuard` returns 0, so the vault's on-chain
  slippage cap (a swapper-fuse substrate) is the only floor.
- `AlphaBot.tick` calls it every tick.

## The perp leg

`perp_leg.py`: how the short BTC perp on Hyper Core moves towards a target.
When changing how the bot hedges.

- `PerpLeg.step_towards(target_btc, max_step_usd)`: at most one order
  towards the target short, then a `PerpStepReport`. Same contract as the
  spot leg: call it every tick; each call re-reads the venue.
- `PerpLeg.would_trade(gap_btc)`: whether an uncapped `step_towards`
  would send an order for a gap of either sign: the gap floored to the lot
  grid, valued at the mark, is at least `min_trade_usd`. It reads the mark
  and `sz_decimals`, and raises `CoreVenueError` on a non-positive mark.
  Step 7 of the tick asks it before holding the spot leg back.
- Position: the short held on the hedge account (`PerpLeg.read_short_btc`,
  a positive size, 0 when flat). A long position raises: this leg only ever
  holds a short. So does one on isolated margin (`VenuePerpPosition.is_cross`
  false): nothing tops it up, so a rally could liquidate it while the
  account holds free margin. `read_short_btc(cross_required=False)` skips
  that check, for reads that send nothing (`vault_admin.read_status`).
  Core reports the margin mode while flat too, but `venue_position`
  returns `None` then, so the check sees it only on an open position
  ([Leverage and margin mode](#leverage-and-margin-mode)): on a flat account set
  to isolated, the first order opens an isolated short, and the check
  stops the next tick.
- Orders: immediate-or-cancel, limit price = mark price shifted by
  `PerpLegConfig.perp_slippage_bps` (sell below the mark to grow the short,
  buy above it to shrink it; buys are `reduce_only`). Price and size are
  rounded onto the exchange grid.
- Each order carries a client order id (cloid): nanoseconds since the
  epoch, from the clock `PerpLeg` takes (`clock_ns`, default
  `time.time_ns`; a test passes its own). A clock that stands still or
  steps back gets one past the previous cloid, so cloids are unique within
  one run. Across a restart they rely on a clock that moves forward, and on
  one alpha bot for each Hyper Core account.
  `PerpStepReport.cloid` holds it for every order attempted, a failed one
  too.
- `CoreVenue.order` returns a `SentOrder` (the cloid, and the transaction as
  a `SentTx` from `sent_tx.py`: hash and gas used; the spot leg's
  `StepReport.tx` is one too), reported as `PerpStepReport.sent`. It
  says nothing about the fill: the order executes after the send. The next
  tick's read of the venue position is the only outcome check.
- The mark price is Hyper Core's own price for the perp, derived from its
  oracle price and the order books. It is what Core values a position, its
  margin and its liquidation at. It is not the order-book mid and can sit
  off it; `perp_slippage_bps` has to cover that distance plus half the
  spread, or the IOC crosses nothing.
- Limits on one step, reported in `PerpStepReport.clamped_by`:
  - `max_step_usd`: positive and finite, or None for the whole gap;
  - no order below `PerpLegConfig.min_trade_usd` (dust). Hyper Core
    rejects orders under about $10 notional anyway.
- Order errors are reported, not raised: `PerpStepReport.error`, with
  `uncertain` true when the outcome is unknown. The caller must log them.
- `PerpLeg.read_leverage`: the leverage the venue holds the position at
  (`VenuePerpPosition.leverage`), None when flat. The bot never sets it, so
  it behaves the same on a vault's Core account, where CoreWriter has no
  action for it.
- `PerpLeg.account_value`: the account's USD value, signed; 0 or below
  when it is not funded (`core_venue.is_funded`).
- `PerpLegConfig.address` must be the account the venue writes on (for
  the alpha bot, the vault); the constructor checks it.
- `PerpLeg.funding_received(since_ms)`: the funding payments on the leg's
  coin and account since `since_ms` (epoch milliseconds, inclusive), as
  `FundingEntry` values. The tick does not read it.
- `AlphaBot.tick` calls `account_value` and `read_short_btc` every tick;
  after its margin step, it raises `CoreVenueError` on an unfunded account
  when no move is under way (`unfunded_message`): an order there fails on
  Core a block later, unseen from HyperEVM. It logs `tick stopped:
  unfunded Core account` first, with the `tick` event's keys
  (`margin_step_fields`), since `do_fusion` never logs a raising tick.
  The error and `vault-admin status`'s warning end with the same hint
  (`unfunded_hint`), but for a refused move and for UBTC held with no
  USDC to move, which get advice of their own. The check runs every tick,
  so it also catches an account drained mid-run. `AlphaBot.start` calls
  both once and logs `read_leverage` and the account value, 0 or below
  while unfunded: the ticks fund it.
- Hyperliquid's docs:
  [Robust price indices](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/robust-price-indices)
  (the mark price).

## The Hyper Core venue

`core_venue.py`, `core_venue_vault.py`, `hl_info.py`, `hl_precision.py`,
`core_scales.py`, `validation.py` (argument checks with no project imports,
also used by `sent_tx.py`): how the bot talks to the exchange the hedge lives
on, from the vault's own Core account. When changing what the perp leg asks
of it.

- Hyper Core is Hyperliquid's exchange layer; the BTC perp lives there, not
  on HyperEVM. It has no contracts. Two ways reach it: from HyperEVM, reads
  through precompiles and writes queued through CoreWriter by a vault's
  fuses (`CoreVenueVault`); or Hyperliquid's own API, through the official
  `hyperliquid-python-sdk`: the unkeyed info reads (`hl_info`) and
  `vault-admin`'s big-block toggle, a signed JSON action. That signing is
  tested only against a fake `Exchange`; the first real `provision` is its
  check, and a wrong signature fails loudly ("account does not exist").
- Callers use only the `CoreVenue` protocol: reads (`account_value`,
  `venue_position`, `mark_px`, `sz_decimals`, `funding_since`) and writes
  (`order`). A test stub (`tests/core_stubs.py`) or the real exchange can
  stand behind it.
- Money is `Decimal` at this boundary, never `float`.
- One venue position per (account, coin): `venue_position` returns it as a
  `VenuePerpPosition`, or `None` when flat. "Venue position" vs "slice":
  see `AGENTS.md`.
- Order grid: the exchange rejects a price or size off its grid, and the SDK
  does not round. `CoreVenue.order` raises `ValueError` on an off-grid value
  before sending, so it never reaches the exchange (`CoreVenueVault` and the
  test stub check with `hl_precision.require_on_grid`). Round with
  `hl_precision.normalize_sz` / `normalize_px` first:
  - size: floored to `sz_decimals` places (per coin, from the exchange);
  - price: at most 5 significant figures and at most
    6 - `sz_decimals` decimals for perps (8 - `sz_decimals` for spot);
    integer prices always pass.
- Integer scales (`core_scales.py`): from HyperEVM, Hyper Core is read
  through precompiles and ordered through the order fuse, both in
  fixed-point integers. The scale constants are the SDK's
  (`ipor_fusion.hypercore`). `order_sz_int` / `order_px_int` convert a grid
  value to the order fuse's `ORDER_DECIMALS` (8) and raise on a value off
  that scale, never round. `perp_px_from_raw` (mark and oracle:
  `perp_px_decimals`, `PERP_MAX_DECIMALS` (6) - `sz_decimals` decimals),
  `szi_from_raw` (`sz_decimals` decimals, negative for a short),
  `usd_from_raw` (`USD6_DECIMALS`, 6) and `spot_from_raw` (the token's
  `weiDecimals` from `tokenInfo`; USDC: 8) convert precompile reads to
  `Decimal`. `usd6_floor` converts a USD amount to move to
  `USD6_DECIMALS` (6), floored, so a move never asks for more than the
  source holds (Core spot USDC has 8 decimals).
- `CoreVenueVault` (`core_venue_vault.py`): a Plasma Vault's own Core
  account, from HyperEVM. The alpha bot and `vault-admin status` build it
  through `alpha_bot.core_venue_from_config`. It implements two
  protocols, with one object because both use the same account, the same
  signer and the same reads: `CoreVenue`, which the perp leg trades
  through, and `alpha_bot.CoreAccountProtocol`, what the tick needs from
  the account beyond the perp leg ([The tick loop](#the-tick-loop)).
  - Build it with `CoreVenueVault.from_vault(ctx, vault, coins)`; HyperEVM
    mainnet only (by chain id, so an anvil fork of it passes).
  - On a fork, orders stay on the fork (no node relays them to Core), and
    the precompiles answer empty unless stubbed, so construction raises
    `CoreVenueError`. The funding ledger is read from the mainnet info API
    even then: the real history of the vault's address.
  - As `CoreVenue`:
    - Core state comes from the read precompiles (the SDK's
      `HyperCoreReader`); the funding ledger from the info API
      (`hl_info.funding_since`).
    - Each coin is resolved at construction: the info API gives its asset
      index, Core's `perpAssetInfo` must name it back the same, or
      construction raises. A coin not given there raises on every read.
    - `venue_position` reads the venue position, the account margin
      summary and the mark in one Multicall3 `aggregate3` call, so all
      three see one Core state. A read missing from that call, or an empty
      answer to the whole call, raises; nothing is re-read alone.
    - Only native perps: a coin on a HIP-3 dex is refused at construction.
    - `margin_used` is the account's, across all its venue positions, also
      for an isolated one. `liquidation_px` is `None`: no precompile
      reports it, and the code does not compute it from the ones that
      give it ([The liquidation price, from
      precompiles](#the-liquidation-price-from-precompiles)).
    - `order` is the vault's `execute` with one `HyperCoreOrderFuse.enter`
      action (IOC), signed by `ctx`'s signer, which needs the vault's alpha
      role. It returns a `SentOrder` whose `SentTx` holds the transaction
      hash and gas, once the transaction is mined. The receipt only means
      CoreWriter queued the order: Core runs it in a later L1 block, and
      only the next read of the venue position shows the fill.
    - A revert is a refusal (`CoreVenueError`): nothing was queued. Most
      come from the gas estimate, so nothing is sent at all. Examples: the
      account not activated on Core, an order over the `PerpMarket`
      per-order cap, a second order in one L1 block. Any other failure
      while sending (no receipt, transport, an unparsable RPC answer)
      raises `CoreVenueUncertainError`. So does a context with a signer
      address but no private key: the send refuses it, but in a way that
      cannot be told apart from failures after the broadcast. Build `ctx`
      with the key.
  - As `alpha_bot.CoreAccountProtocol`:
    - `pending_state()`, the vault's pending-action state
      (`CorePendingState`), read through the vault's `UniversalReader`
      with the SDK's `HyperCorePendingReader`. The alpha bot's tick stops
      while an action is pending.
    - `core_usdc()`, the vault's Core spot USDC (`spotBalance` of token
      0), scaled by `tokenInfo`'s wei decimals; both read on each call, in
      one Multicall3 batch (`_read_batch`, as `venue_position`). Returns a
      `CoreSpotUsdc`: `total` (the vault's capital there, as the NAV
      counts it), `hold` (reserved by Core for open spot orders) and
      `free` (`total - hold`, what `HyperCoreMarginFuse` lets move to
      perp). A `hold` over `total` read from Core raises
      `CoreVenueError`; built directly, `ValueError`. A Core account that
      does not exist yet reads as 0 (probed on mainnet: no revert), so
      `vault-admin status` works before the first deposit.
    - `refresh_core_market()`, the vault's `updateMarketsBalances([55])`
      signed by `ctx`. Its errors split as `order`'s: a revert is
      `CoreVenueError`, an unknown outcome `CoreVenueUncertainError`.
    - `transfer_to_core(usdc)`, up to `usdc` of the vault's USDC (EVM
      units, `USDC_DECIMALS` (6)) to its Core spot balance: `execute`
      with the market-55 deposit fuse (`HyperCoreDepositFuse`), signed by
      `ctx`. The fuse sends the smaller of `usdc` and the vault's USDC
      balance, so the method returns a `SentTransfer` with the amount
      that left the vault, read from the fuse's
      `HyperCoreDepositFuseEnter` event (the SDK's
      `find_hypercore_events`). Errors as `order`'s, plus two after the
      transaction mines: a vault with no USDC sends nothing
      (`CoreVenueError`), and an event that does not decode is
      `CoreVenueUncertainError` (USDC may have left).
    - `transfer_to_perp(usd)`, `usd` (floored to `usd6`) of the vault's
      Core spot USDC to its perp margin: `execute` with the market-55
      margin fuse (`HyperCoreMarginFuse`, CoreWriter's USD class
      transfer), signed by `ctx`. Returns a `SentTx`: the fuse moves
      exactly that amount or reverts (`CoreVenueError`), for example on an
      account Core does not know yet, a move over the market's
      `MaxUsdClassTransferUsd6` cap (provisioning sets it to `V`, the
      expected TVL), or over Core spot's free USDC (`core_usdc().free`).
      The floor only drops Core spot's 7th and 8th decimals. Other errors
      as `order`'s; an amount that floors to 0 raises `ValueError` before
      anything is sent.
    - Core credits a transfer a block or more later. A fresh Core account
      pays a 1 USDC activation fee out of its first transfer (measured on
      mainnet); the fuse's expected credit allows for it. Until the credit
      shows on Core spot, or the transfer times out, the vault's action is
      pending: `execute` and `updateMarketsBalances` revert. A move to
      perp margin has no Core credit to wait for: it stays pending until
      the market's transfer window (`WindowTransferSeconds`, 2 s unless
      configured) has passed and Core's L1 block has advanced.
- Errors: a venue failure raises `CoreVenueError`; a write whose outcome is
  unknown (no receipt, transport) raises its subclass
  `CoreVenueUncertainError`. Caller bugs (non-positive size, off-grid
  price) raise `ValueError` before anything is sent.
- Funding: Hyper Core pays or charges funding on a perp position every
  hour. `funding_since(address, since_ms)` reads the account's payments,
  all coins, from the `userFunding` ledger, as `FundingEntry` values
  (`usdc` signed, positive when received; a short receives funding while
  the rate is positive). Nothing is cached: each call re-reads the ledger.
  - The read is `hl_info.funding_since`, over the SDK's `Info` client
    (no key needed). It uses the info API because Core's precompiles carry
    no history, and lives in `hl_info.py` so the paging rules and their
    tests stand alone.
  - One response carries at most `FUNDING_PAGE_SIZE` (500) entries, so
    `hl_info.funding_since` pages. Each page starts *at* the previous
    page's latest timestamp, not after it: payments on several coins share
    a timestamp, and a page can end inside such a group. The overlap is
    dropped by `(time, coin)`, one payment per coin per funding event.
  - Paging ends at the first page with nothing new, not at a short page: a
    trimmed response would otherwise end it early with a short total and no
    error. That costs one extra request per call.
  - Raised as `CoreVenueError`: a payment from before the requested start,
    a record that is not a funding payment or does not parse (a timestamp
    that is not a plain `int` included), and a full page with nothing new
    (paging could not move past it).
- Orders are immediate-or-cancel only: nothing rests on the book.
- Every `hyperliquid-python-sdk` call (the info API, `vault-admin`'s
  `Exchange`) times out after `hl_info.HTTP_TIMEOUT_S` (10 s).
- `alpha_bot.core_venue_from_config` builds it; the perp leg and the tick's
  first step use it.
- Hyperliquid's docs:
  - [HyperEVM](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm)
    and
    [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore):
    the read precompiles and CoreWriter's actions;
  - [HyperCore and HyperEVM transfers](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/hypercore-less-than-greater-than-hyperevm-transfers):
    moving tokens between the two;
  - [Tick and lot size](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size):
    the order grid;
  - [Funding](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding),
    and the `userFunding` request in
    [Info endpoint: perpetuals](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals);
  - [Signing](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/signing):
    the exchange API's signatures, as `vault-admin`'s big-block toggle
    uses them.

## Hyper Core facts

Facts about Hyper Core that the code relies on or an extension needs,
measured on mainnet. For anyone changing the perp leg, the margin step or
the vault's guards.

- Each fact names the info API request or the precompile that shows it,
  so it can be checked again. Info API requests are POSTed to
  `https://api.hyperliquid.xyz/info` as JSON, e.g.
  `{"type": "meta"}`; the precompiles are read through the SDK's
  `HyperCoreReader`.
- Hyperliquid's parameters can change (`maxLeverage`, the margin tiers):
  they are given as "when measured", next to the request that shows the
  current value.
- Facts SETUP and the sections above already state are linked from here.
- Hyperliquid's docs:
  [Info endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)
  (the requests),
  [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore)
  (the precompiles).

### Leverage and margin mode

- Already covered: the alpha bot never sets the leverage, CoreWriter has
  no action for leverage or margin mode, BTC stays on cross margin, and
  the alpha bot stops on an isolated short
  ([SETUP, Hyper Core: the vault's own account](SETUP.md#hyper-core-the-vaults-own-account)).
- Core's default, for an account that never set one: cross margin at
  `min(20, maxLeverage)`; isolated for an asset marked `onlyIsolated`.
  BTC's `maxLeverage` was 40 when measured, so its default is cross 20x.
  - Shown by `{"type": "activeAssetData", "user": <address>, "coin":
    "BTC"}` (field `leverage`); `maxLeverage` and the margin tables by
    `{"type": "meta"}`, or `maxLeverage` by `HyperCoreReader.perp_asset_info`
    (precompile `0x80A`).
  - Core does not tell a contract from a wallet: a Plasma Vault's account
    gets the same default. A vault's short opened through the order fuse
    runs at cross 20x.
- `0x813` (`HyperCoreReader.position`) reports the leverage and the margin
  mode (`leverage`, `is_isolated`) also while the account is flat on the
  coin, and for an account Core does not know yet (the default then).
  `CoreVenueVault.venue_position` returns `None` when flat, so the code
  reads neither until a position is open
  ([The perp leg](#the-perp-leg)).
- CoreWriter action 9 (add API wallet) could approve a key that signs
  Hyperliquid's `updateLeverage` for the vault's account. That key could
  also trade the account around every guard of the vault's fuses, and no
  market-55 fuse sends the action.
- The leverage setting sets only the initial margin: what Core reserves
  for a cross position is `notional / leverage`. The maintenance margin,
  which decides liquidation, is `notional / (2 x maxLeverage)` whatever
  the setting: for BTC at `maxLeverage` 40, 1/80 (1.25 %) of the
  notional. Checked on cross accounts at 10x, 13x, 29x and 40x. So the
  leverage Core shows (20x) does not measure the vault's risk; the
  margin ratio below does.
- Margin tiers: BTC's table had two when measured, tier 1 up to $150M
  notional (`maxLeverage` 40) and tier 2 above it (`maxLeverage` 20).
  Every formula here is tier 1's; tier 2 is far above any position cap
  `provision` sets.
- Hyperliquid's docs:
  [Margining](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margining),
  [Margin tiers](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/margin-tiers).
  Neither gives the default leverage's value; it is measured.

### The liquidation price, from precompiles

No precompile reports a liquidation price, but the ones
`CoreVenueVault.venue_position` already reads, plus `0x80A`, give it.

- The formula:

  ```
  liq_px = -raw / (szi x (1 - side x mmr))
  mmr    = 1 / (2 x maxLeverage)
  side   = +1 for a long, -1 for a short
  raw    = raw_usd           (0x80F, account_margin_summary), cross
         = isolated_raw_usd  (0x813, position), isolated
  ```

  `szi` is signed (negative for a short); `raw` and `szi` scaled to USD
  and coins first (`usd_from_raw`, `szi_from_raw`). The mark cancels out:
  the formula itself needs no mark price. `liq_px <= 0` means no
  liquidation price (the info API reports `null`); a long backed by more
  than its notional is one case.
- Where it holds:
  - an isolated venue position, always;
  - a cross one only while it is the account's sole venue position
    (`0x80F`'s `ntl_pos` equals `|szi| x mark`);
  - in the standard account mode, which keeps Spot and Perps apart
    ([Account modes](#account-modes));
  - in tier 1 of the margin table.

  In a mode where Core spot USDC also backs the perps, the perp account
  value is not the whole collateral, and the formula is wrong.
- Checked against the info API's `liquidationPx` (`{"type":
  "clearinghouseState", "user": <address>}`) to about 1e-15 relative: on
  14 accounts from the precompiles alone, and on 23 from the info API's
  own inputs.
- The identities behind it (USD, after scaling):
  - `account_value = raw_usd + sum(szi x mark)` over the account's venue
    positions (`0x80F`);
  - an isolated venue position's margin, unrealized PnL included:
    `isolated_raw_usd + szi x mark`;
  - a cross venue position's own margin: `|szi| x mark / leverage`;
  - `0x80F`'s `margin_used` is the sum of those over the account, which
    is why `VenuePerpPosition.margin_used` is account-wide
    ([The Hyper Core venue](#the-hyper-core-venue)).
- Distance to liquidation, for one cross short: with `m` = account value
  / notional (the margin ratio), BTC must rise by
  `d = (m - mmr) / (1 + mmr)` from the mark. For BTC (`mmr` 1/80):

  | `m`                           | Effective leverage | `d`    |
  |-------------------------------|--------------------|--------|
  | 1/5 (`MARGIN_LEVERAGE`, 5)    | 5x                 | 18.5 % |
  | 1/8                           | 8x                 | 11.1 % |
  | 1/10                          | 10x                | 8.6 %  |
  | 1/20 (Core's initial margin)  | 20x                | 3.7 %  |
  | 1/40                          | 40x                | 1.2 %  |

  The tick's margin target is the first row. The margin ratio falls below
  it as BTC rises, until the tick moves more margin.
- Core values the margin and liquidates at the mark price
  ([The perp leg](#the-perp-leg)).
- Hyperliquid's docs:
  [Liquidations](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations)
  (the formula above is its formula, with the mark substituted away),
  [Info endpoint: perpetuals](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals)
  (`clearinghouseState`, `activeAssetData`, `meta`).

### `withdrawable`

- The perp margin Core lets the account move out: precompile `0x803`
  (`HyperCoreReader.withdrawable`), USD with 6 decimals. `0x803` and the
  info API's `withdrawable` (`clearinghouseState`) agree to the
  micro-dollar.
- `withdrawable = account value - max(margin used, 10 % x notional)`,
  measured on two accounts with open positions: the account value minus
  `withdrawable` was 10.0 % of the notional to the cent, with the margin
  used at 5 %.
- At Core's default 20x, the margin used is 5 % of the notional, so the
  10 % term binds. The vault's margin target is 1/`MARGIN_LEVERAGE` (5) =
  20 % of the notional, so `withdrawable` never limits a return of margin
  above the target. It would with `MARGIN_LEVERAGE` above 10.
- With no venue position, `withdrawable` equals the account value
  ([SETUP, Winding down: step 2](SETUP.md#2-perp-margin-to-core-spot)).
- `HyperCoreMarginFuse` moving margin from perp to Core spot reverts on
  an amount above `withdrawable`.

### Account modes

Hyper Core accounts run in one of several modes, which decide whether
Spot and Perps balances are kept apart. The vault's fuses and this code
assume the mode that keeps them apart.

- Read by the info API: `{"type": "userAbstraction", "user": <address>}`
  (the `hyperliquid` SDK's `Info.query_user_abstraction_state`). No
  precompile reports it.
- The values and the names Hyperliquid's app gives them:

  | API value         | App name           | Spot and Perps            |
  |-------------------|--------------------|---------------------------|
  | `default`         | (never set)        | apart                     |
  | `disabled`        | Manual / Standard  | apart                     |
  | `unifiedAccount`  | Unified account    | one balance per asset     |
  | `portfolioMargin` | Portfolio margin   | one portfolio, eligible   |
  |                   |                    | assets back the perps     |

  A never-used address and a Plasma Vault both read `default` when
  measured; the vault's Spot USDC did not count as margin, and the
  liquidation formula held. The guides call `default` and `disabled`
  together the standard mode.
- In `unifiedAccount` and `portfolioMargin`, Spot USDC backs the perps:
  - the perp account value is not the whole collateral, so the
    liquidation formula above is wrong. When measured, it failed on a
    `unifiedAccount` account with Spot USDC beyond its perp account value
    (the info API reported no liquidation price), and held on two whose
    Spot USDC equalled it;
  - Core spot's `hold` also counts the USDC backing the perps (measured:
    on one such account it was the whole Spot USDC). The tick's free
    Core spot USDC (`CoreSpotUsdc.free`, [The tick loop](#the-tick-loop))
    is wrong too.
- Setting the mode: the exchange API's `userSetAbstraction` action (the
  SDK's `Exchange.user_set_abstraction`), or CoreWriter action 16. No
  market-55 fuse sends action 16, and a contract cannot sign the API
  action, so a vault stays in the mode it has.
- The code does not read the mode
  ([README, known limits](../README.md#limits-of-the-current-code)).
- Hyperliquid's docs:
  [Account abstraction modes](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes).

### Moving USDC back from Core

- The route: `HyperCoreSendFuse` sends Core spot USDC to the USDC system
  address (CoreWriter action 13, `sendAsset`), which credits the vault's
  USDC on HyperEVM. `provision` does not install it.
- While the send is pending, the vault stores market 55 as its live value
  minus the amount sent. The send settles when the USDC lands on HyperEVM
  or at `TransferTimeoutSeconds`.
- Core charges a fee on top of the amount and silently drops a send of
  the whole balance.
- Adding the route, the amount, the fee and the reserve:
  [SETUP, Winding down a vault by hand](SETUP.md#winding-down-a-vault-by-hand),
  steps 3 and 4.

### BTC on Hyperliquid: volatility and funding

How far BTC moves on Hyperliquid's BTC perp and what the short earns,
over windows ending 2026-11-05. For sizing the margin and the guards, and
for the expected yield.

- The requests, to redo any number for another window:
  - `{"type": "candleSnapshot", "req": {"coin": "BTC", "interval": "1h",
    "startTime": <ms>, "endTime": <ms>}}`, intervals `1m`, `15m`, `1h`,
    `1d`;
  - `{"type": "fundingHistory", "coin": "BTC", "startTime": <ms>,
    "endTime": <ms>}`, one page per request: continue after the last
    record's `time`.
- `candleSnapshot` keeps only the last 5000 candles per interval. The
  1-minute data covers 3.5 days and misses every past crash.
- The daily candles start in 2020, but carry no trades (`n` 0) before
  2023-02-26. The daily figures below start there: 1349 days.

Price moves, between closes:

| Closes             | sd per day | Move over 1 h, p50 / p90 / p99 | Move over 1 day, p50 / p90 / p99 |
|--------------------|------------|--------------------------------|----------------------------------|
| 1 min, 3.5 days    | 2.1 %      | 0.20 / 0.56 / 1.45 %           | –                                |
| 1 h, 208 days      | 2.0 %      | 0.17 / 0.58 / 1.53 %           | 0.99 / 2.98 / 6.55 %             |

The largest move over one day in the 208 days: 11.7 %.

The range within one candle, `(high - low) / open`:

| Candle | Data       | p99.9  | Max    |
|--------|------------|--------|--------|
| 1 min  | 3.5 days   | 0.41 % | 0.80 % |
| 15 min | 52 days    | 1.95 % | 2.60 % |
| 1 h    | 208 days   | 3.83 % | 6.64 % |
| 1 day  | 1349 days  | 17.8 % | 22.0 % |

- A short loses on a rise. The rise within a day, from the day's open to
  its high, over the 1349 days: p99 9.3 %; above 8.6 % on 17 days, above
  11.1 % on 7, above 18.5 % on 1 (2023-10-23: 21.7 %). A rise from a low
  later in the day counts only from the open, so rises can be larger than
  these.
- 8.6 %, 11.1 % and 18.5 % are the liquidation distances at margin ratios
  1/10, 1/8 and 1/5
  ([The liquidation price, from precompiles](#the-liquidation-price-from-precompiles)).
  A rise that large liquidates the short only if the margin is not topped
  up during it. The tick tops it up towards its target
  ([The tick loop](#the-tick-loop)).
- The hourly funding premium (below) also shows how far the perp's
  trading prices stray from the oracle: p99 0.11 %, max 0.32 %, above
  0.25 % in 2 of 17 520 hours. Hourly averages understate instant gaps.
- How often bands around the margin target would fire on these moves:
  [Returning excess margin](#returning-excess-margin).

Funding is the strategy's yield: a positive rate makes longs pay shorts,
on the venue position's notional, every hour.

- Hyperliquid's rule, which matched every hourly record exactly:
  hourly rate = (`premium` + clamp(0.01 % - `premium`, -0.05 %, +0.05 %))
  / 8. While the premium sits inside the clamp, the rate is the interest
  baseline: 0.00125 % an hour, 10.95 % a year.
- Measured over 2 years, 17 520 hourly records from 2024-11-05 to
  2026-11-04 UTC, no gaps:
  - mean 0.00115 % an hour, 10.1 % a year; median the baseline, which
    55 % of hours hit exactly;
  - p1 / p5 / p95 / p99: -0.0021 / -0.0009 / 0.0037 / 0.0076 % an hour;
    min -0.0091 %, max 0.0339 %;
  - negative in 13.1 % of hours; the longest negative run 45 hours;
  - the worst sums: -0.076 % over 1 day, -0.13 % over 7 days, -0.085 %
    over 30 days;
  - negative sums in 10.5 % of 1-day windows, 6.8 % of 7-day ones and
    3.0 % of 30-day ones.
- By half-year, annualized (share of negative hours):

  | Half-year         | Annualized | Negative hours |
  |-------------------|------------|----------------|
  | 2024 H2, from Nov | 31.4 %     | 0.4 %          |
  | 2025 H1           | 10.1 %     | 11.8 %         |
  | 2025 H2           | 11.1 %     | 6.2 %          |
  | 2026 H1           | 3.1 %      | 30.1 %         |
  | 2026 H2, to Nov   | 8.9 %      | 6.8 %          |

- What the vault earns: the rate on the short's notional, `S`. `S` is
  5/6 of the vault's capital `D` at `MARGIN_LEVERAGE` (5); both come from
  `capital_targets` ([The tick loop](#the-tick-loop)). At the mean, the
  vault earns about 8.4 % of `D` a year, before costs.
- Costs, per amount moved into or out of the legs:
  - the swap, about 0.3-0.4 %
    ([SETUP, Winding down: step 1](SETUP.md#1-unwind-both-legs-in-rounds));
  - the perp order's fee on its notional: 0.045 % taker, 0.015 % maker at
    the base tier when measured. The account's own rates:
    `{"type": "userFees", "user": <address>}`.

  Together about 0.4 %: about two weeks of baseline funding on the same
  amount.
- What it implies: the yield is mostly the baseline, and losses from
  negative funding have been small and short next to the trading costs.
  Regimes differ a lot (2026 H1).
- Hyperliquid's docs:
  [Funding](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding),
  [Fees](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/fees),
  [Info endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)
  (`candleSnapshot`),
  [Info endpoint: perpetuals](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals)
  (`fundingHistory`).

## Logging

`logging_config.py`: structured events, the redaction, how to log a new
field. When adding a log event or a secret. The format as an operator sees
it is in [SETUP.md](SETUP.md#logs).

- Built on `structlog` (a dependency). `configure()` once per entry point
  (`main.py`, through `config.apply_log_settings`); `get_logger(name)`
  everywhere else. The stdlib's loggers (web3, urllib3, schedule) and
  uncaught exceptions go through the same chain.
- An event is a constant `msg` plus flat keyword fields:
  `logger.info("tick", **tick_fields(...))`. Keep the message constant and
  put what varies in fields, so a log store can filter on it.
- Fields are flat values (`str`, `int`, `bool` or `None`): a log store
  flattens nesting into `a_b_c`, and a value the JSON renderer cannot
  serialize comes out as its repr. `tests/test_tick.py` checks this for the
  tick event.
- Amounts are decimal strings, the unit in the key, sign kept:
  `units_to_str(raw, decimals)` for token units at the token's full
  precision (`idle_usdc`, `balance_hype`), `decimal_to_str` for a
  `Decimal` amount at the precision it carries (`core_usdc`,
  `funding_usdc`), `usd_to_str` for USD values to the cent (`margin_usd`).
- `config.py` parses the settings (`load_log_settings`: `LOG_FORMAT` and
  `LOG_LEVEL` are validated, an unknown value refused) and passes
  `logging_config.configure` the secrets to mask (`SECRET_VARS`) and the
  loggers to keep at `WARNING` (`LOG_QUIET_LOGGERS`). `logging_config.py`
  itself holds nothing specific to this bot.
- Redaction (`redact`, `redact_value`) runs last on every field, and once
  more on the rendered line. It never raises; text it cannot parse is
  masked whole. Two layers:
  - by value: the values of the variables in `secret_names` and of every
    variable whose name matches `_SENSITIVE_NAME`, read from the
    environment at the first log line (hence `load_dotenv` before any
    logging in `main.py`); hex values in any case, with or without `0x`,
    and as `bytes` (`_bytes_needles`);
  - by form: prefixed token shapes, long opaque URL path or query
    segments, urllib3's path-only URL (`URLLIB3_URL_PATH`, shared with
    `provisioning.scrub_urls`).
  - A new secret variable: add it to `config.SECRET_VARS` unless its name
    already matches `_SENSITIVE_NAME`. `tests/test_logging_config.py`
    checks every name in `SECRET_VARS` is masked.
- `tests/test_logging_config.py`: the pipeline end to end (what reaches
  stderr, JSON and console), the redaction layers, idempotence, and that
  redaction never raises.

## Extending: what the code leaves out

Designs for extending the code past the limits README lists: what each
extension needs, and where it goes in the code. For anyone taking the
example towards production.

- Each extension says how important it is, on one scale:
  - required before production with outside depositors' money;
  - should be done;
  - nice to have.
- Sizes are rough: lines changed, tests included.
- Names an extension introduces (constants, directions) are suggestions;
  the code has none of them.

### Returning excess margin

The margin step moves USDC one way only: HyperEVM to Core spot to perp
([README: Margin only goes up](../README.md#limits-of-the-current-code)).
Required before production: withdrawals beyond idle USDC need it. Rough
size: 550-850 lines.

- What excess margin costs:
  - it earns nothing;
  - the spot leg cannot reach it. The spot leg aims at `S = D - M`, so an
    excess `e` on perp leaves the spot leg `e` under `S` once idle USDC
    is spent. The strategy shrinks after every BTC fall;
  - USDC left on Core spot stays there too.
- Why a mirror of the top-up does not work: the margin moves `L` times
  the BTC move (`L` = `MARGIN_LEVERAGE`, 5). A BTC move `r` changes the
  perp account value by `-r x S` = `-r x L x M`. A return whenever the
  excess passes the floor would move USDC back and forth: at `M` = $1000,
  a $10 floor is crossed by a 0.2 % BTC move, several times an hour.
- Four directions, with Core spot as the hub:

  | Direction   | From -> to            | Fuse                    | Pending until                      |
  |-------------|-----------------------|-------------------------|------------------------------------|
  | `to_core`   | HyperEVM -> Core spot | deposit                 | Core spot credited, or timeout     |
  | `to_perp`   | Core spot -> perp     | margin, `to_perp=True`  | transfer window, then a Core block |
  | `from_perp` | perp -> Core spot     | margin, `to_perp=False` | transfer window, then a Core block |
  | `from_core` | Core spot -> HyperEVM | send, `send_asset`      | HyperEVM USDC credited, or timeout |

  The fuses: `HyperCoreDepositFuse`, `HyperCoreMarginFuse`,
  `HyperCoreSendFuse`; the timeout is `TransferTimeoutSeconds`.

  `MarginDirection` has the first two, `to_core` and `to_perp`. The
  fourth is the route
  of [Moving USDC back from Core](#moving-usdc-back-from-core).
- Two bands around `M`, each at least the floor (`min_trade_usd`):
  - top up when the margin falls below `M - U`, with
    `U = max(floor, tau x M)`;
  - return when it rises above `M + R`, with `R = max(floor, rho x M)`;
  - a crossing moves the margin back to `M`, not to the band's edge.
- Starting values: `tau` 1/10, `rho` 1/5. In BTC terms:
  - after a top-up, a return needs BTC down by `rho / L` = 4 %;
  - after a return, a top-up needs BTC up by `tau / L` = 2 %;
  - inside the bands, the effective leverage stays between 4.17x and
    5.56x.
- How often bands fire, simulated on BTC closes: each close moves the
  margin ratio (margin / `M`) by `-L` times BTC's change, and a crossing
  resets it to 1. No floor (a large vault, the worst case), no tick
  latency. Events per day, top-ups / returns:

  | `tau` / `rho` | 1 min closes, 3.5 days | 1 h closes, 208 days |
  |---------------|------------------------|----------------------|
  | 0 / 0         | 695 / 709              | 12.0 / 11.9          |
  | 2 % / 2 %     | 10.7 / 10.1            | 2.85 / 2.92          |
  | 5 % / 5 %     | 2.02 / 1.44            | 0.87 / 0.86          |
  | 10 % / 10 %   | 0.58 / 0.29            | 0.33 / 0.32          |
  | 10 % / 20 %   | 0.29 / 0               | 0.21 / 0.10          |
  | 20 % / 50 %   | 0 / 0                  | 0.06 / 0.02          |

  Hourly closes miss crossings within the hour; the 3.5 days are too
  short for the wide bands. The data is
  [BTC on Hyperliquid](#btc-on-hyperliquid-volatility-and-funding)'s.
- Why the bands differ:
  - the lower band costs safety, so it stays narrow. At `M - U` the
    margin is 18 % of the notional, and liquidation is a further 16.5 %
    BTC rise away
    ([The liquidation price, from precompiles](#the-liquidation-price-from-precompiles));
  - the upper band costs only yield: the excess is at most `rho x M` =
    `D` / 30, 3.3 % of `D`, which the spot leg cannot use.
- On a small vault the floor decides: at `D` = $90 (`M` = $15),
  `U` = `R` = $10, so BTC must move about 13 % either way before a move.
- Core spot is transit: its target is 0. Each tick with nothing more
  urgent drains its free USDC, to perp while perp is short of `M`, to
  HyperEVM otherwise.
- `from_core` leaves a fee reserve on Core spot ($1 is about 200 times the
  largest fee measured). Core charges its fee on top of the amount, and
  drops a send of the whole balance without a trace. A dropped send blocks
  the vault until `TransferTimeoutSeconds`.
- The step makes one move per tick, in this order:
  1. the top-up, below the band: `margin_step` as it is;
  2. the return, above the band: `from_perp`, at most `withdrawable`
     ([`withdrawable`](#withdrawable): it never binds at `L` 5, but the
     fuse reverts above it);
  3. the drain: what perp lacks from Core spot (`to_perp`), then the rest
     less the reserve (`from_core`).
- Each amount is floored to 6 decimals, and a move under the floor is
  never sent, as in `margin_step`.
- What the order guarantees, each a test to write:
  - no cycle without a price move: `to_core` happens only below the band,
    `from_perp` only above it, and the drain only empties Core spot;
  - a return takes two moves: `from_perp`, then one `from_core` of all
    Core spot holds;
  - with `tau x M` at most the floor and Core spot empty, the step reduces
    to `margin_step` as it is.
- In the tick:
  - read `withdrawable` (`HyperCoreReader.withdrawable`, precompile
    `0x803`) through `tick_reads`, so `vault-admin status` reads it too;
  - a sent or uncertain return move ends the tick, as a top-up does
    (`MarginMoveTick`);
  - a refused return holds no spot back: the margin is still above `M`,
    so spot increases are safe. The tick's `margin_refused` hold stays
    for refused top-ups (`to_core`, `to_perp`).
- Costs per move:
  - gas: about 400-510k (`margin_gas_used` in the tick event); a crossing
    is two moves;
  - Core's fee on `from_core`
    ([SETUP, Winding down: step 4](SETUP.md#4-core-spot-to-hyperevm));
  - a tick that trades neither leg: a move ends the tick;
  - the vault blocked while the move is pending: deposits and redeems
    revert for a few seconds, until the timeout if Core drops a send.
- Provisioning: the send route.
  - `provisioning.HYPERCORE_FUSES` gains `HyperCoreSendFuse`;
  - `HyperCoreGuards.substrates` gains the destination
    `USDC_SYSTEM_ADDRESS` and a send cap on USDC of `V` in Core's 8
    decimals; `verify` checks both;
  - a vault provisioned without the route needs the fuse added and
    market 55 granted again
    ([SETUP, Winding down: step 3](SETUP.md#3-add-the-route-from-core-back-to-hyperevm)).
- Pointers:
  - the rule: `alpha_bot.margin_step`, `MarginStep`, `MarginDirection`;
    the bands as an argument, as `capital_targets` takes the leverage;
  - the moves: `AlphaBot._move_margin`, `CoreAccountProtocol`, and
    `CoreVenueVault.transfer_to_perp` as the pattern;
  - the SDK: `HyperCoreMarginFuse.enter`, `HyperCoreSendFuse.send_asset`;
  - the tests: the `0x803` stub, `install_withdrawable` in
    `tests/core_precompiles.py`.

### Withdrawals beyond idle USDC

Nothing unwinds the legs to pay a withdrawal
([README: Withdrawals are paid from idle USDC only](../README.md#limits-of-the-current-code)).
Required before production. Needs
[Returning excess margin](#returning-excess-margin) first. Rough size:
150-300 lines, depending on the open points below.

- The rule: value the requested withdrawals `W` out of `D`, so
  `capital_targets` works on `D - W`.
  - `S` and `M` drop, the spot leg sells, and the perp leg follows.
  - The margin is then in excess and returns; Core spot drains to
    HyperEVM.
  - The return band would leave up to `rho x M` on perp. While idle USDC
    is short of `W`, pass a return band of 0 (the floor alone).
- Open points:
  - what `W` is: the withdraw manager's pending requests
    (`WithdrawManager.read_pending_requests_info` in the SDK sums their
    shares), valued at the share price;
  - who releases the requests, the alpha bot or `vault-admin`, and when;
  - latency: an unwind takes about 3 ticks (the legs, `from_perp`,
    `from_core`) plus the HyperEVM credit, against the withdraw window;
  - redeems revert while a Core move is pending;
  - a full exit: closing the short, the last `withdrawable`, and sending
    the last reserve from Core spot once (the amount less the fee).
- Several depositors: `releaseFunds` sets the released shares rather than
  adding to them. `vault-admin release` releases the signer's own request
  and refuses to replace another request's released shares, but cannot
  tell them from its own when they are the same size
  ([README: One depositor at a time](../README.md#limits-of-the-current-code)).
  For several depositors, release the sum of the pending requests
  (`read_pending_requests_info`).
- The manual version of the same unwind:
  [SETUP, Winding down a vault by hand](SETUP.md#winding-down-a-vault-by-hand).
- Pointers: `alpha_bot.capital_targets`, `tick_reads`;
  `vault_admin.cmd_release`, `releases_other_shares`.

### Liquidation monitoring

The alpha bot neither reads the short's liquidation price nor warns near
it, and it does not check the Core account's mode
([README: No liquidation monitoring](../README.md#limits-of-the-current-code)).
Required before production: a liquidation closes the hedge and can leave
the vault stuck until a manual deposit. Rough size: 390-640 lines.

- The read, in `CoreVenueVault.venue_position`, from the batch it already
  makes:
  - keep `max_leverage`. `_resolve` reads it from `0x80A` at
    construction, and `_Market` gains the field;
  - compute `liquidation_px` by the formula of
    [The liquidation price, from precompiles](#the-liquidation-price-from-precompiles),
    for an isolated venue position or a cross one the account holds
    alone. Otherwise, or at `liq_px <= 0`, it stays None, which
    `VenuePerpPosition.liquidation_px` already allows;
  - make `margin_used` the venue position's own margin, by the same
    section's identities. It is account-wide in the code, and no consumer
    outside the venue reads it.
- The rule, pure and tested offline: the maintenance margin rate from
  `max_leverage`, the liquidation price, and the distance to it
  (`liq_px / mark - 1`, positive for a short).
- The tick: read the venue position through the perp leg, so the tick
  still makes one `venue_position` call, and `read_short_btc` derives from
  it. The tick event gains three fields, null while flat:
  - the liquidation price;
  - the distance to it, in percent;
  - the margin ratio, account value / notional, in percent.
- A warning: a separate event on every tick while the distance is below a
  threshold. 10 % is a starting point. For BTC at `maxLeverage` 40, the
  margin ratio there is about 1/8.8: the margin has lost about 40 % of
  its target, and the top-ups are not keeping up. `check_signer_gas` is the pattern.
- The warning changes nothing the tick does. A rule that holds spot
  increases back near liquidation, as `spot_held_by` does for a refused
  margin move, is a possible next step.
- `vault-admin status` shows the same three values. `read_status` reads
  the short through `read_short_btc` (isolated allowed), so it gets them
  from the same perp-leg read.
- Startup: refuse a Core account whose mode pools Spot and Perps
  ([Account modes](#account-modes)). In those modes `D`, the margin step's
  free Core spot USDC and the liquidation price are all wrong.
  - The read: the info API's `userAbstraction`, through the `hyperliquid`
    SDK's `Info.query_user_abstraction_state`. It goes into `hl_info.py`.
  - No market-55 fuse sends action 16, so a vault keeps its mode. The
    refusal guards against a change by another route, such as
    Hyperliquid's.
- Pointers:
  - the read: `core_venue_vault.py` (`_Market`, `_resolve`,
    `venue_position`), `core_venue.VenuePerpPosition`;
  - the tick: `perp_leg.PerpLeg.read_short_btc`, `alpha_bot.tick_fields`,
    `check_signer_gas`;
  - startup: `AlphaBot.start`, `hl_info.py`;
  - `vault-admin`: `vault_admin.read_status`.

### Pricing UBTC from Hyper Core

The vault values its UBTC by a RedStone push feed (0.5 % deviation, 6 h
heartbeat), and the short at Hyper Core's live mark
([README: UBTC is priced by a push oracle](../README.md#limits-of-the-current-code)).
Required before production with outside depositors' money. Rough size: a
contract of 50-80 lines, its tests 120-250, deployment and docs 40-80.

- What the gap costs:
  - the NAV can be off by up to 0.5 % of the spot leg: about 0.42 % of
    the NAV at `MARGIN_LEVERAGE` (5), where the spot leg is 5/6 of it;
  - a depositor can trade against it: deposit while the feed is low,
    redeem while it is high. A withdrawal delay only partly helps;
  - the swapper fuse's USD slippage check values both sides at the feed.
    With the feed high, sells look lossy and can revert, and buys pass
    too easily; the other way round when it is low;
  - if the feed stops pushing, the vault runs on its last price without
    any error.
- The fix: a contract price feed (`IPriceFeed`) for UBTC that reads Hyper
  Core's spot price, precompile `0x808` (UBTC/USDC, spot index 142).
  - `hyper-evm-lib`'s `PrecompileLib.normalizedSpotPx` is a building
    block.
  - It reads Core's state at each read, with no feed's push lag. It
    prices the spot leg on the short's venue, and reverts when the
    precompile fails.
  - Not yet checked: what exactly `0x808` returns (the last trade, a mid,
    or a spot mark).
- Manipulation: one order book is easier to push than RedStone's median.
  The feed reverts when its price leaves a band around the BTC perp
  oracle (`0x807`, a validators' median), 1-2 % for example, well above
  the usual UBTC/BTC basis (about 0.1 %). In a depeg beyond the band the
  vault stops, which suits a vault hedged in BTC.
- Why UBTC's own price and not BTC's: UBTC's price is what the vault can
  sell for. The hedge is in BTC, so the UBTC/BTC basis is the unhedged
  part, and an honest NAV shows it. A BTC price would overstate the NAV
  in a depeg and reward redeeming first.
- Where it goes: a contract, outside this repository, set as UBTC's price
  source on the vault's price oracle. The alpha bot cannot fix the
  pricing, since the vault prices on-chain. It can only measure the gap.
- With the feed in place, `vault-admin`'s price-age warning
  (`vault_admin.read_ubtc_price_age`, `confirm_with_price_age`) can go.
  If it becomes a refusal instead, it also needs the node's own lag: the
  age comes from the block's timestamp, so a node hours behind reads an
  old price as fresh.

### Refreshing the market value only when the mark moved

Every tick that sends no perp order refreshes market 55, a steady gas
cost ([README: Every tick refreshes the market value](../README.md#limits-of-the-current-code)).
Importance: should be done. Rough size: 80-150 lines.

- The gas a day, at most: `refresh_gas_used` (the tick event) x ticks a
  day x the gas price, with ticks a day = 86 400 /
  `SCHEDULE_INTERVAL_SECONDS`.
- The rule: refresh when the mark has moved by more than a threshold
  since the last refresh, or when the last refresh is older than a
  maximum age. A restart counts as stale.
- The threshold stays well below the NAV-jump breaker
  ([SETUP, The Hyper Core market](SETUP.md#the-hyper-core-market)).
  The breaker compares the live value of market 55 with the stored one.
  At the margin target it trips at a BTC move of about `MaxNavJumpBps`
  (50 %) / `MARGIN_LEVERAGE` (5) = 10 % between refreshes.
- Refreshes a day by threshold, counted on BTC closes (the data of
  [BTC on Hyperliquid](#btc-on-hyperliquid-volatility-and-funding)):

  | Threshold | 1 min closes, 3.5 days | 15 min closes, 52 days | 1 h closes, 208 days |
  |-----------|------------------------|------------------------|----------------------|
  | 0.5 %     | 13.0                   | 6.5                    | 4.4                  |
  | 1 %       | 3.6                    | 2.3                    | 1.7                  |
  | 2 %       | 1.1                    | 0.6                    | 0.7                  |

  At the default `SCHEDULE_INTERVAL_SECONDS` (60), the code refreshes up
  to 1440 times a day.
- What the stored value misses between refreshes: the PnL of a BTC move
  under the threshold, about `MARGIN_LEVERAGE` times the move as a share
  of market 55, and the funding since the last refresh.
- A tick that sends a perp order needs no refresh: the order's `execute`
  refreshes the market.
- Pointers: `AlphaBot.tick`'s step 10 (the refresh),
  `CoreVenueVault.refresh_core_market`; the mark comes from the perp
  leg's reads.

### Smaller extensions

One entry per smaller limit: what it needs, why, where in the code, how
important (the scale above) and a rough size. Most have an entry in
[README's limits](../README.md#limits-of-the-current-code).

#### Checking order outcomes

- What: after a perp order, tell a fill from a partial fill and a
  dropped order. Warn after N ticks in a row that sent an order and found
  the short unchanged (`perp_short_btc` in the tick event). A tick that a
  margin move ended sends no order, so it does not break the streak.
- Why: an IOC limit priced off the mark crosses nothing while the book
  sits further off, and the hedge then stalls without a sign.
- Where: an order-outcome reader belongs in the SDK, which has one for
  transfers only; the streak goes into `AlphaBot` and `tick_fields`.
- Importance: should be done. Rough size: 80-150 lines, plus the SDK's part.

#### A Core transfer that settles without its credit

- What: tell a transfer that settled at `TransferTimeoutSeconds` without
  its effect from one that landed, and raise an error on it: the USDC is
  unaccounted for.
- Where: `CoreVenueVault.transfer_to_core` returns what left the vault
  (`SentTransfer.usdc`), the amount to reconcile the credit against. The
  SDK's `ipor_fusion.readers.hypercore_outcome` (`HyperCoreTransferStatus`)
  classifies outcomes; check its statuses against settlements observed
  on Core before relying on them.
- Importance: required before production. Rough size: 60-120 lines.

#### Recovering a liquidated vault

- What: while the Core account is unfunded, let the spot leg sell, and
  skip the perp leg and the refresh, so the sale funds the margin.
- Why: a liquidation can leave the account at 0 or below with the
  vault's capital in UBTC. `AlphaBot.tick` then raises at its funded
  check, every tick, before the spot leg can sell.
- Also: the advice in `unfunded_message` and
  `vault_admin.unfunded_warning` falls short with negative equity. Advise
  the deficit plus one move, and at least what `smallest_fundable_usd`
  needs.
- Importance: should be done. Rough size: 80-150 lines.

#### A real minimum output on swaps

- What: a swap guard with a real floor, from the oracle price less a
  tolerance. `OnChainCapOnlyGuard.min_out` returns 0, so only the
  swapper's cap (`SLIPPAGE_WAD`, 1 %) bounds a swap.
- Tests: the floor reaches the batch (`min_amount_out` in the spot leg's
  report), and an unreachable floor reverts the batch.
- Where: `spot_leg.py`, next to `OnChainCapOnlyGuard`.
- Importance: required before production. Rough size: 60-120 lines.

#### Watching the signer's gas

- What, two parts:
  - re-check the alpha bot signer's HYPE every N ticks (`check_signer_gas`
    runs at startup only). Log an error below about a day of runway:
    the HYPE balance / (`refresh_gas_used` x ticks a day x the gas price),
    plus the trades' batches;
  - cap the gas price (a setting with a default). Above the cap, the tick
    reads and logs but sends nothing, and the next tick retries. Check
    first how the SDK prices a send.
- Why: the refresh drains HYPE steadily, and a short spike in the
  small-block gas price makes a tick's batches cost many times the usual.
  Big blocks are no way out: every send there waits for one.
- Importance: should be done. Rough size: 60-120 lines.

#### Surviving RPC errors and failed steps

- In the SDK: make `Web3Context.send` retry an RPC error raised while it
  builds the transaction (the nonce, the base fee, the gas estimate).
  Nothing is signed yet, so a retry is safe. A revert from the gas
  estimate is not to be retried. The public HyperEVM RPC's "invalid block
  height" is one such error.
- In the alpha bot: decide what a tick does when a read or a swap
  raises. The Hyper Core writes (the order, the margin move, the refresh)
  catch `CoreVenueError` and report it. Anything else escapes
  `schedule.run_pending` (`scheduler.py`) and ends the process.
  The choice: crash and rely on a restart, or catch, log and wait for the
  next tick.
- Either way, log what was sent before the raise: the `tick` event is
  logged only when a tick completes, so a crash after a swap hides it.
- Importance: should be done. Rough size: 30-60 lines in the SDK, 60-120 here.

#### Resizing the guards

- What: `vault-admin resize-guards --expected-tvl-usd`. It prompts, sends
  one `grantMarketSubstrates` with `HyperCoreGuards.substrates()` for the
  new `V`, then runs `verify`.
- Why: the guards are sized once, from `V` and `MAX_STEP_USD`
  ([SETUP, The Hyper Core market](SETUP.md#the-hyper-core-market)). A
  vault that outgrows `V` has its hedge orders refused at the position
  cap.
- Adding the send route ([Returning excess margin](#returning-excess-margin))
  needs the same re-grant.
- Importance: should be done. Rough size: 60-100 lines.

#### Refreshing market 55 from `vault-admin`

- What: `vault-admin refresh`, which calls `updateMarketsBalances([55])`
  as `CoreVenueVault.refresh_core_market` does, and refuses while a Core
  action is pending. Anyone else who calls `updateMarketsBalances` does
  the same.
- Why: while the alpha bot is stopped, the stored value of market 55
  ages. After a BTC move of about 10 %, the NAV-jump breaker makes
  deposits and redeems revert until something refreshes it.
- Importance: should be done. Rough size: 40-80 lines.

#### Refusing `vault-admin` sends into a pending vault

- What: `vault-admin deposit` and `redeem` read the pending state first,
  and refuse while a Core action is pending. The message names the
  action, `pending_until` and `timeout_at`.
- Why: the vault reverts deposits and redeems while a transfer is
  pending, and the commands send, revert and spend the gas.
- Where: `vault_admin.cmd_deposit`, `cmd_redeem`;
  `CoreVenueVault.pending_state`.
- Importance: should be done. Rough size: 20-40 lines.

#### Guard values for a production vault

- What: choose each Hyper Core market guard for the vault's size and
  risk, with the reason. The current values and what each stops:
  [SETUP, The Hyper Core market](SETUP.md#the-hyper-core-market).
- What each trades off:
  - the per-order cap: too tight, and a full step reverts; too loose,
    and one bad order goes through up to the cap;
  - the position cap: the real bound on a runaway short. Too tight, and
    the hedge stops growing while the alpha bot resends a refused order
    every tick;
  - the margin transfer cap: it protects little, as `withdrawable` bounds
    moves out of perp. Too tight, and a margin move is refused every
    tick;
  - the NAV-jump threshold and floor: too tight, and the vault freezes in
    a fast market, when the margin most needs a top-up; too loose, and a
    gross valuation error reaches the share price;
  - the mark-to-oracle deviation and `TransferTimeoutSeconds`.
- Also decide: whether the alpha bot clamps an order to the position cap,
  and a margin move to the transfer cap, instead of sending what the
  guard refuses.
- Importance: required before production. Rough size: the choice, then 20-60
  lines in `provisioning.py`.

#### Resuming provisioning

- What: a `provision` mode that takes the clone's addresses, runs
  `configure_vault` again, then `verify`.
- Repeated grants are no-ops (simulated on mainnet). Check whether
  adding fuses, balance fuses, substrates and pre-hooks a second time
  reverts; if a step does, skip the steps `verify` finds done.
- Importance: nice to have. Rough size: 60-120 lines.

#### One batch for the tick's reads

- What: fold the tick's reads (steps 1-4: about 8 round trips) into one
  Multicall3 `aggregate3` call, as `CoreVenueVault._read_batch` does per
  method. One round trip, and one block for all reads, so no fill or
  transfer lands between them.
- Keep `_decoded`'s rule: a failed sub-call raises, and is never re-read
  alone. Check that the pending-state read works as a sub-call.
- Importance: nice to have. Rough size: 80-150 lines.

## Working against an unreleased SDK

A local [ipor-fusion.py](https://github.com/IPOR-Labs/ipor-fusion.py)
checkout. When the bot needs SDK features not on PyPI yet.

- Missing SDK features go into the SDK, never into this repo.
- Code that needs them pins the SDK in `pyproject.toml`, then `uv lock`:
  - merged to the SDK's `main`: the dev build of that commit, pinned
    exactly (`ipor-fusion==<next>.devN`). A push to `main` with a `fix`,
    `feat` or breaking commit since the last tag publishes one to PyPI, N
    being the commits since that tag (`git rev-list --count <tag>..<commit>`
    in the SDK). uv skips a pre-release unless it is pinned exactly.
  - not merged yet: a pushed commit, through `[tool.uv.sources]`
    (`ipor-fusion = { git = ..., rev = ... }`); a git source cannot be
    installed from PyPI by anyone else, so it never reaches `main` here.

  Back to a plain version requirement once a release carries the commit.
- Install the checkout over the pinned SDK:

  ```bash
  uv sync
  uv pip install --editable ../ipor-fusion.py
  ```

- Every `uv sync` reverts to the pinned SDK, including the one a plain
  `uv run` does. While the checkout is installed, use `uv run --no-sync`, or
  reinstall after each sync.
