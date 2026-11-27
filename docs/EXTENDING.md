# Delta-neutral alpha bot: extending

Designs for extending the code past the limits README lists: what each
extension needs, and where it goes in the code. For anyone taking the
example towards production. The designs build on how the code works
([DEVELOPMENT.md](DEVELOPMENT.md)) and on measured facts about Hyper
Core ([HYPERCORE.md](HYPERCORE.md)); to set the alpha bot up and run it,
read [SETUP.md](SETUP.md).

- Each extension says how important it is, on one scale:
  - required before production with outside depositors' money;
  - should be done;
  - nice to have.
- Sizes are rough: lines changed, tests included.
- Names an extension introduces (constants, directions) are suggestions;
  the code has none of them.

## Contents

- [Returning excess margin](#returning-excess-margin) – margin moving
  back from Hyper Core to HyperEVM: bands around the target, Core spot as
  transit, the send route. Required before production.
- [Withdrawals beyond idle USDC](#withdrawals-beyond-idle-usdc) –
  unwinding the legs to pay a withdrawal, several depositors. Required
  before production.
- [Liquidation monitoring](#liquidation-monitoring) – the short's
  liquidation price and distance in each tick, a warning, a startup check
  of the Core account mode. Required before production.
- [Pricing UBTC from Hyper Core](#pricing-ubtc-from-hyper-core) – a price
  feed on Core's spot precompile in place of the push oracle. Required
  before production.
- [Refreshing the market value only when the mark moved](#refreshing-the-market-value-only-when-the-mark-moved)
  – fewer market-55 refreshes, and the gas they cost. Should be done.
- [Smaller extensions](#smaller-extensions) – one entry per smaller
  limit: order outcomes, transfer outcomes, liquidation recovery, swap
  minimums, gas, RPC errors, the guards, `vault-admin`, provisioning,
  batched reads, the replacement market-55 set.
- [Further ideas](#further-ideas) – smaller changes that need a decision
  first: type checks, one alpha bot per vault, stall reports, keys from
  a file, the trade floors, the hedge's residual.
- [Working against an unreleased SDK](#working-against-an-unreleased-sdk)
  – a local `ipor-fusion.py` checkout, for an extension that needs SDK
  features.

## Returning excess margin

The margin stage moves USDC one way only: HyperEVM to Core spot to perp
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
  fourth is the route of
  [Moving USDC back from Core](HYPERCORE.md#moving-usdc-back-from-core).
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
  [BTC on Hyperliquid](HYPERCORE.md#btc-on-hyperliquid-volatility-and-funding)'s.
- Why the bands differ:
  - the lower band costs safety, so it stays narrow. At `M - U` the
    margin is 18 % of the notional, and liquidation is a further 16.5 %
    BTC rise away
    ([The liquidation price, from precompiles](HYPERCORE.md#the-liquidation-price-from-precompiles));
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
- The margin stage makes one move per tick, in this order:
  1. the top-up, below the band: `margin_step` as it is;
  2. the return, above the band: `from_perp`, at most `withdrawable`
     ([`withdrawable`](HYPERCORE.md#withdrawable): it never binds at
     `L` 5, but the fuse reverts above it);
  3. the drain: what perp lacks from Core spot (`to_perp`), then the rest
     less the reserve (`from_core`).
- Each amount is floored to 6 decimals, and a move under the floor is
  never sent, as in `margin_step`.
- What the order guarantees, each a test to write:
  - no cycle without a price move: `to_core` happens only below the band,
    `from_perp` only above it, and the drain only empties Core spot;
  - a return takes two moves: `from_perp`, then one `from_core` of all
    Core spot holds;
  - with `tau x M` at most the floor and Core spot empty, the margin stage
    reduces to `margin_step` as it is.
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

## Withdrawals beyond idle USDC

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

## Liquidation monitoring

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
    [The liquidation price, from precompiles](HYPERCORE.md#the-liquidation-price-from-precompiles),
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
  its target, and the top-ups are not keeping up. `check_signer_gas` is
  the pattern.
- The warning changes nothing the tick does. A rule that holds spot
  increases back near liquidation, as `spot_held_by` does for a refused
  margin move, is a possible next step.
- `vault-admin status` shows the same three values. `read_status` reads
  the short through `read_short_btc` (isolated allowed), so it gets them
  from the same perp-leg read.
- Startup: refuse a Core account whose mode pools Spot and Perps
  ([Account modes](HYPERCORE.md#account-modes)). In those modes `D`,
  the margin stage's free Core spot USDC and the liquidation price are all
  wrong.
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

## Pricing UBTC from Hyper Core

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

## Refreshing the market value only when the mark moved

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
  [BTC on Hyperliquid](HYPERCORE.md#btc-on-hyperliquid-volatility-and-funding)):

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
- Pointers: `AlphaBot.tick`'s stage 10 (the refresh),
  `CoreVenueVault.refresh_core_market`; the mark comes from the perp
  leg's reads.

## Smaller extensions

One entry per smaller limit: what it needs, why, where in the code, how
important (the scale at the top) and a rough size. Most have an entry in
[README's limits](../README.md#limits-of-the-current-code).

### Checking order outcomes

- What: after a perp order, tell a fill from a partial fill and a
  dropped order. Warn after N ticks in a row that sent an order and found
  the short unchanged (`perp_short_btc` in the tick event). A tick that a
  margin move ended sends no order, so it does not break the streak.
- Why: an IOC limit priced off the mark crosses nothing while the book
  sits further off, and the hedge then stalls without a sign.
- Where: an order-outcome reader belongs in the SDK, which has one for
  transfers only; the streak goes into `AlphaBot` and `tick_fields`.
- Importance: should be done. Rough size: 80-150 lines, plus the SDK's
  part.

### A Core transfer that settles without its credit

- What: tell a transfer that settled at `TransferTimeoutSeconds` without
  its effect from one that landed, and raise an error on it: the USDC is
  unaccounted for.
- Where: `CoreVenueVault.transfer_to_core` returns what left the vault
  (`SentTransfer.usdc`), the amount to reconcile the credit against. The
  SDK's `ipor_fusion.readers.hypercore_outcome` (`HyperCoreTransferStatus`)
  classifies outcomes; check its statuses against settlements observed
  on Core before relying on them.
- Importance: required before production. Rough size: 60-120 lines.

### Recovering a liquidated vault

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

### A real minimum output on swaps

- What: a swap guard with a real floor, from the oracle price less a
  tolerance. `OnChainCapOnlyGuard.min_out` returns 0, so only the
  swapper's cap (`SLIPPAGE_WAD`, 1 %) bounds a swap.
- Tests: the floor reaches the batch (`min_amount_out` in the spot leg's
  report), and an unreachable floor reverts the batch.
- Where: `spot_leg.py`, next to `OnChainCapOnlyGuard`.
- Importance: required before production. Rough size: 60-120 lines.

### Watching the signer's gas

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

### Surviving RPC errors and failed steps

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
- Importance: should be done. Rough size: 30-60 lines in the SDK, 60-120
  here.

### Resizing the guards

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

### Refreshing market 55 from `vault-admin`

- What: `vault-admin refresh`, which calls `updateMarketsBalances([55])`
  as `CoreVenueVault.refresh_core_market` does, and refuses while a Core
  action is pending. Anyone else who calls `updateMarketsBalances` does
  the same.
- Why: while the alpha bot is stopped, the stored value of market 55
  ages. A BTC move of a few percent (about 10 % in a large vault) then
  trips the NAV-jump breaker, and a refresh cannot undo a trip
  ([SETUP, The Hyper Core market](SETUP.md#the-hyper-core-market)).
  Refreshing while the alpha bot is stopped keeps the stored value close
  to the live one.
- Importance: should be done. Rough size: 40-80 lines.

### Refusing `vault-admin` sends into a pending vault

- What: `vault-admin deposit` and `redeem` read the pending state first,
  and refuse while a Core action is pending. The message names the
  action, `pending_until` and `timeout_at`.
- Why: the vault reverts deposits and redeems while a transfer is
  pending, and the commands send, revert and spend the gas.
- Where: `vault_admin.cmd_deposit`, `cmd_redeem`;
  `CoreVenueVault.pending_state`.
- Importance: should be done. Rough size: 20-40 lines.

### Guard values for a production vault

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
- Importance: required before production. Rough size: the choice, then
  20-60 lines in `provisioning.py`.

### Resuming provisioning

- What: a `provision` mode that takes the clone's addresses, runs
  `configure_vault` again, then `verify`.
- Repeated grants are no-ops (simulated on mainnet). Check whether
  adding fuses, balance fuses, substrates and pre-hooks a second time
  reverts; if a step does, skip the steps `verify` finds done.
- Importance: nice to have. Rough size: 60-120 lines.

### One batch for the tick's reads

- What: fold the tick's reads (stages 1-4: about 8 round trips) into one
  Multicall3 `aggregate3` call, as `CoreVenueVault._read_batch` does per
  method. One round trip, and one block for all reads, so no fill or
  transfer lands between them.
- Keep `_decoded`'s rule: a failed sub-call raises, and is never re-read
  alone. Check that the pending-state read works as a sub-call.
- Importance: nice to have. Rough size: 80-150 lines.

### Moving to the replacement market-55 set

- What: provision and drive the vault with the market-55 deployment that
  [IPOR's Fuse Whitelist](SETUP.md#the-hyper-core-market) lists as
  active, in place of the deprecated one
  the code uses.
- What blocks it: the SDK. `CoreVenueVault` reads the vault's pending
  Core action through the SDK's `HyperCorePendingReader`, at the address
  in `HYPERCORE_PENDING_READERS`. The SDK pins the deprecated set's
  reader, and decodes only its `pendingState()`, 23 ABI words. The
  replacement's reader returns 29: its pending action has six more fields,
  for the rewards. Check the SDK's changelog for a release that pins and
  decodes it.
- The set moves whole. A set's fuses and its pre-hooks keep the vault's
  pending-action state together, so a vault never mixes two sets. Once
  an SDK release supports the replacement:
  - replace the `HYPERCORE_*_FUSE` and `HYPERCORE_*_PRE_HOOK` constants in
    `hyperevm.py` with the replacement's addresses. IPOR's `ipor-abi`
    repository lists them; the Fuse Whitelist says which are active;
  - raise the SDK minimum in `pyproject.toml` to that release;
  - provision a fresh vault: an existing one keeps the fuses and
    pre-hooks it was given;
  - run the fork suite, which provisions its sandbox vault from those
    constants.
- Importance: required before production. Rough size: 20-50 lines here,
  plus the SDK's part
  ([Working against an unreleased SDK](#working-against-an-unreleased-sdk)).

## Further ideas

Smaller changes that still need a decision before a design: each says
what it changes, why, and what to decide first. For anyone polishing the
example; the importance uses the scale at the top.

### Checking `CoreVenue` conformance automatically

- What: compare each `CoreVenue` method's signature with the
  implementation's in a test (`inspect.signature`).
- Why: pyright is the only check that `CoreVenueVault` and the test
  stubs take the protocol's arguments. The tests' `isinstance` against
  the `runtime_checkable` protocol checks method names only. Pyright runs
  in CI ([DEVELOPMENT, Checks](DEVELOPMENT.md#checks)), but not under a
  local `pytest`.
- Also: `_leg` in `tests/test_perp_leg.py` passes the stub under
  `# type: ignore[arg-type]`, which hides a stub that drifted from the
  protocol from pyright as well.
- Importance: nice to have. Rough size: 30-60 lines.

### One alpha bot per vault

- What: refuse to start while another alpha bot runs on the same vault,
  for example with a lock file.
- Why: two alpha bots read the same state and each send a step.
  `MAX_STEP_USD` bounds one alpha bot's tick, not their sum. Their perp
  orders' cloids also assume one alpha bot per Hyper Core account
  ([DEVELOPMENT, The perp leg](DEVELOPMENT.md#the-perp-leg)).
- Open: a lock file covers one host only. Running one instance can be
  the deployment's job instead, which the guides leave to the client.
- Importance: should be done. Rough size: 20-50 lines.

### Reporting convergence stalls

- What: a stall reason per leg, kept across ticks: margin move refused,
  order not filled, step capped by `MAX_STEP_USD`, step under the trade
  floor. Warn when one reason repeats for several ticks.
- Why: a leg can stop converging without an error. README's "A step cap
  near the perp minimum stalls the spot leg" is one case; a margin move
  refused every tick is another. The tick event shows the reason one tick
  at a time (`spot_clamped_by`, `perp_clamped_by`, `spot_held_by`,
  `margin_error`).
- Open: how many ticks in a row make a stall. A step held back by
  `usdc_available` or by the lot grid usually clears on its own.
- Where: in `AlphaBot`, across ticks. Never in `step_towards`: raising
  there turns a state worth reporting into a dead tick. The unfilled
  order overlaps [Checking order outcomes](#checking-order-outcomes).
- Importance: should be done. Rough size: 60-120 lines.

### Keys from a file

- What: a `KEY_FILE` setting naming a file outside the repository (mode
  600) that holds `PRIVATE_KEY`. The environment variable overrides it,
  for a one-off run.
- Why: [SETUP, The keys](SETUP.md#the-keys) keeps the key out of `.env`
  and leaves its storage to the client's secret store. A file reader
  gives an operator without one a safe default.
- Open: the reader is an application feature that favors one way of
  storing secrets, a choice the guides leave to the client.
- Where: `config.read_secret`, `main.main`.
- Importance: nice to have. Rough size: 30-60 lines.

### A relative no-trade band

- What: a band in basis points of the target notional, beside the
  absolute trade floors (`SPOT_MIN_TRADE_USD`, `PERP_MIN_TRADE_USD`).
- Why: the short's PnL offsets the spot's, so a price move leaves the
  deployable capital `D` in place
  ([DEVELOPMENT, The tick loop](DEVELOPMENT.md#the-tick-loop)). A BTC
  move by the fraction `e` then opens a gap of about `held_usd x e`,
  where `held_usd` is the spot leg's value. The spot leg trades once that
  gap passes `SPOT_MIN_TRADE_USD` ($5): at 5 bp for $10k of spot.
- BTC moves about 5 bp in a typical minute: one standard deviation,
  2.1 % a day / sqrt(1440)
  ([HYPERCORE, volatility](HYPERCORE.md#btc-on-hyperliquid-volatility-and-funding)).
  A large vault then trades most ticks at `DEFAULT_TICK_SECONDS` (60),
  paying a swap and a perp fee on a book that was hedged all along.
- Where: the dust checks in `SpotLeg.step_towards` and
  `PerpLeg._sized_step`; the target notional from `capital_targets`.
- Importance: should be done before the vault grows. Rough size: 40-80
  lines.

### The hedge's resting residual

- What: choose how the perp leg rounds a step to the lot grid.
  `normalize_sz` floors it, so an order leaves up to one lot of the gap.
  Rounding to nearest halves that, and sometimes overshoots the target.
- Why: at rest, the short sits up to `PERP_MIN_TRADE_USD` ($10) off its
  target: under the spot after the spot grew, over it after the spot
  shrank. A monitor of the hedge must expect this band
  ([README: Residual delta](../README.md#risks-inherent-to-the-strategy)).
- Open: whether the lot matters at all, as the $10 floor is larger.
  Measure first: the tick event's `perp_target_btc` against the next
  tick's `perp_short_btc`.
- Importance: nice to have. Rough size: 10-30 lines.

### `SPOT_MIN_TRADE_USD` as a setting

- What: make `SPOT_MIN_TRADE_USD` ($5) a setting once a second
  deployment needs another value. It trades the swap route's fees against
  how closely the spot leg tracks its target: a cheaper route wants it
  lower.
- `PERP_MIN_TRADE_USD` is Hyper Core's own minimum order value, so it
  remains a constant.
- Where: `config.py`, `load_config`.
- Importance: nice to have. Rough size: 10-30 lines.

## Working against an unreleased SDK

Some extensions need SDK features that no release has yet, such as the
order-outcome reader or the send retry above. This section shows how to
build against your own SDK commit or a local checkout.

- Missing SDK features go into the
  [ipor-fusion.py](https://github.com/IPOR-Labs/ipor-fusion.py) SDK, never
  into this repo.
- Pin the SDK commit the code needs in `pyproject.toml`, then run
  `uv lock`:
  - merged to the SDK's `main`: its dev build, a pre-release on PyPI,
    pinned exactly (`ipor-fusion==<next>.devN`). uv skips a pre-release
    unless it is pinned exactly;
  - not merged yet: a git source in `[tool.uv.sources]`
    (`ipor-fusion = { git = ..., rev = ... }`). Nobody can install it from
    PyPI, so keep it on a branch.

  Go back to a plain version requirement once a release carries the
  commit.
- To work on a local checkout, install it over the pinned SDK:

  ```bash
  uv sync
  uv pip install --editable ../ipor-fusion.py
  ```

- Every `uv sync` reverts to the pinned SDK, including the one a plain
  `uv run` does. While the checkout is installed, use `uv run --no-sync`,
  or reinstall after each sync.
