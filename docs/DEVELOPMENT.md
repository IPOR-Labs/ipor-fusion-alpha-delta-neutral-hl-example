# Delta-neutral alpha bot: development

How to change the alpha bot. To set it up and run it, read
[SETUP.md](SETUP.md) first. Measured facts about Hyper Core are in
[HYPERCORE.md](HYPERCORE.md); designs for what the code leaves out,
towards production, are in [EXTENDING.md](EXTENDING.md).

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
- [Logging](#logging) – `logging_config.py`: structured events, the
  redaction, how to log a new field. When adding a log event or a secret.

## Checks

Formatter, linter, type checker. Before every commit.

- `uv run ruff format ./ ; uv run ruff check ./`
- `uv run pyright`
- GitHub Actions runs these and the offline tests (`pytest -m 'not fork'`,
  see "Running the tests") on every pull request and every push to
  `main`: `.github/workflows/checks.yml`. The fork suite runs only
  locally, as it needs Docker and an RPC endpoint.

## Running the tests

The HyperEVM fork, Docker, `FORK_PROVIDER_URL`. Before every commit.

- The tests run against a fork of HyperEVM: anvil in a Docker container
  (`ANVIL_IMAGE` in `tests/anvil.py`). Needs Docker.
- `FORK_PROVIDER_URL`: the HyperEVM RPC endpoint to fork. Required; without
  it the tests fail.

  ```bash
  FORK_PROVIDER_URL=https://rpc.hyperliquid.xyz/evm uv run pytest
  ```

  That public endpoint is rate-limited, and a run with a cold fork cache
  can fail with `-32005: rate limited`. Rerun with `FORK_CACHE_DIR` set
  (below): anvil keeps what it already fetched, so each rerun fetches
  less. Or fork a private endpoint.
- Without Docker or `FORK_PROVIDER_URL`: `uv run pytest -m 'not fork'` runs
  only the tests that need no fork. `tests/conftest.py` marks every test that
  uses the fork (fixture `anvil`) as `fork`.

- Each test session deploys its own sandbox vault on the fork, funded from
  a large holder by impersonation. No mainnet funds or keys involved.
- The suites are the only rehearsal on a fork. `alpha-bot` and
  `vault-admin` refuse a fork at startup (a fork has no Hyper Core), so
  nothing runs the binaries before mainnet.
- The sandbox vault is set up by `provisioning.provision` (`clone_vault`,
  then `configure_vault`: roles, fuses, substrates, dependency graph,
  Hyper Core pre-hooks, price sources), the same code `vault-admin
  provision` runs on mainnet. Its Hyper Core guards are `SANDBOX_GUARDS`
  (`tests/conftest.py`). `V` is `SANDBOX_EXPECTED_TVL_USD6` ($100,000),
  above the deposit, `DEPOSIT_USDC` ($20,000), so that the stubbed Core
  positions fit under the perp position cap. The order cap is sized for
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
  ($5), `PERP_MIN_TRADE_USD` ($10). The margin moves use the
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
changing the strategy. What a tick does, stage by stage, is in
[SETUP.md](SETUP.md#running).

- `main.py` builds everything: the configuration, both signers, the Hyper
  Core venue (`core_venue_from_config`, once), the legs, `AlphaBot`. Then
  `AlphaBot.start` (once) and the scheduler, which calls
  `AlphaBot.do_fusion` every tick.
- `AlphaBot.from_config` hands the one venue to the perp leg and to the
  bot itself, as its `CoreAccountProtocol`: the vault-wide state no leg
  owns. It extends `CoreAccountReads`, the first two reads below, with
  the refresh and the two transfers. Five methods:
  - `pending_state()`, the tick's first stage: while the vault has a Core
    action pending, its `execute` reverts for every caller, spot swaps
    included, so the tick stops there;
  - `core_usdc()`, read in stage 2: the vault's USDC on Core spot, deposited
    but not yet perp margin, logged as `core_usdc` (the total, which the
    NAV counts) and `core_usdc_free` (what a move to perp can take, and
    what `D` counts). A failed read raises, like every Core read before
    the legs: nothing has been sent yet;
  - `refresh_core_market()`, the tick's last stage, sent only when the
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
    moves, EVM USDC to Core spot and Core spot to perp margin
    (`CoreVenueVault` below), called by the tick's stage 6 through
    `AlphaBot._move_margin`.
- `AlphaBot.tick` returns a `FullTick`, a `MarginMoveTick` when its
  margin stage sent a move or cannot tell whether it did, or a
  `SkippedTick` when it stopped at a pending action. A `FullTick` holds
  what stages 2-5 read and computed in `FullTick.reads` (a `TickReads`),
  the margin stage's outcome (`margin`, a `MarginStepReport`: no move, or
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
  fund (stage 6): it shows them.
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
- Margin stage: `margin_step`, a pure function returning one `MarginStep`
  towards `M`: `to_core` (vault USDC to Core spot), `to_perp` (Core spot
  to the perp margin) or `none`. With `margin_shortfall = M - margin`, it
  refills Core spot first (`min(margin_shortfall - core_free, idle)`),
  then moves it to perp (`min(core_free, margin_shortfall)`), where
  `core_free` is `CoreSpotUsdc.free`: held USDC cannot reach perp.
  Refilling first takes one move fewer when Core spot holds part of the
  shortfall. A move under the floor (`min_trade_usd`, as
  for the legs) is never sent. Excess margin (a negative shortfall) moves
  nothing: `margin_step` never moves USDC back. Each move is checked against
  the floor alone, so a shortfall whose refill and move are each under the
  floor stays: up to two floors, whatever idle holds; up to two floors plus
  the spot leg's floor when idle is short too. It clears on a deposit or a
  price move. Amounts are floored to 6 decimals, the resolution of both
  transfers. The tick runs it as stage 6, before the spot leg, with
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
  Stage 7 of the tick asks it before holding the spot leg back.
- Position: the short held on the hedge account (`PerpLeg.read_short_btc`,
  a positive size, 0 when flat). A long position raises: this leg only ever
  holds a short. So does one on isolated margin (`VenuePerpPosition.is_cross`
  false): nothing tops it up, so a rally could liquidate it while the
  account holds free margin. `read_short_btc(cross_required=False)` skips
  that check, for reads that send nothing (`vault_admin.read_status`).
  Core reports the margin mode while flat too, but `venue_position`
  returns `None` then, so the check sees it only on an open position
  ([Leverage and margin mode](HYPERCORE.md#leverage-and-margin-mode)):
  on a flat account set to isolated, the first order opens an isolated
  short, and the check stops the next tick.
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
  after its margin stage, it raises `CoreVenueError` on an unfunded account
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
      precompiles](HYPERCORE.md#the-liquidation-price-from-precompiles)).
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
- Why Core state comes from the precompiles: the info API could serve
  `account_value`, `core_usdc`, `venue_position` and `mark_px` as well,
  but every read that feeds a write uses the precompiles.
  - Correctness: precompile values match Core's state at the time the EVM
    block is built (Hyperliquid's guarantee). The vault's contracts decide
    on that view: `HyperCoreMarginFuse` caps a move to perp at the free
    spot USDC the precompile reports, and the market-55 balance fuse
    values the NAV from precompiles. The info API serves Core's latest
    state, which can be ahead of that view or behind it. A credit the API
    already shows and the precompile does not yet makes
    `transfer_to_perp` revert: the bot acts on a plausible but wrong
    value, and the revert is the first error it sees.
  - One snapshot: `venue_position` reads size, margin and mark in one
    `aggregate3` call. The info API needs two requests for them
    (`clearinghouseState` and `metaAndAssetCtxs`), and neither is pinned
    to an EVM block.
  - No gain in speed or cost: an `eth_call` costs no gas, and a precompile
    read and an info request take one round trip each. Only the four
    reads above are Core state: the pending state, the vault's USDC and
    UBTC balances, the oracle prices and the DEX stay on the RPC either
    way.
  - Rate limits leave headroom either way
    ([Rate limits and user limits](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits)).
    The public HyperEVM RPC allows 100 requests per minute per IP; a tick
    sends a few dozen at most, transactions included, every
    `DEFAULT_TICK_SECONDS` (60 s). The info API allows a request weight
    of 1200 per minute per IP: `clearinghouseState` weighs 2,
    `userFunding` 20 plus more per 20 entries returned.
  - The info API keeps what the precompiles do not carry: the coin's
    asset index at construction and the funding ledger.
  - To cut read time, batch the tick's reads
    ([EXTENDING, One batch for the tick's reads](EXTENDING.md#one-batch-for-the-ticks-reads))
    or use a closer RPC.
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
  first stage use it.
- Hyperliquid's docs:
  - [HyperEVM](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm)
    and
    [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore):
    the read precompiles and CoreWriter's actions;
  - [HyperCore and HyperEVM transfers](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/hypercore-less-than-greater-than-hyperevm-transfers):
    moving tokens between the two;
  - [Tick and lot size](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/tick-and-lot-size):
    the order grid;
  - [Rate limits and user limits](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/rate-limits-and-user-limits):
    the info API's request weights and the public HyperEVM RPC's limit;
  - [Funding](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/funding),
    and the `userFunding` request in
    [Info endpoint: perpetuals](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals);
  - [Signing](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/signing):
    the exchange API's signatures, as `vault-admin`'s big-block toggle
    uses them.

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
