# Delta-neutral alpha bot: Hyper Core facts

Facts about Hyper Core that the code relies on or an extension needs,
measured on mainnet. For anyone changing the perp leg, the margin stage or
the vault's guards ([DEVELOPMENT.md](DEVELOPMENT.md)), extending them
([EXTENDING.md](EXTENDING.md)), or weighing the strategy's risks.

- Each fact names the info API request or the precompile that shows it,
  so it can be checked again. Info API requests are POSTed to
  `https://api.hyperliquid.xyz/info` as JSON, e.g.
  `{"type": "meta"}`; the precompiles are read through the SDK's
  `HyperCoreReader`.
- Hyperliquid's parameters can change (`maxLeverage`, the margin tiers):
  they are given as "when measured", next to the request that shows the
  current value.
- Facts SETUP and DEVELOPMENT already state are linked from here.
- Hyperliquid's docs:
  [Info endpoint](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint)
  (the requests),
  [Interacting with HyperCore](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/hyperevm/interacting-with-hypercore)
  (the precompiles).

## Contents

- [Leverage and margin mode](#leverage-and-margin-mode) – Core's default
  leverage, what the setting changes, the maintenance margin, the margin
  tiers.
- [The liquidation price, from precompiles](#the-liquidation-price-from-precompiles)
  – the formula, where it holds, the distance to liquidation by margin
  ratio.
- [`withdrawable`](#withdrawable) – the perp margin Core lets an account
  move out, and when it binds.
- [Account modes](#account-modes) – which modes keep Spot and Perps
  apart, and what breaks in the others.
- [Moving USDC back from Core](#moving-usdc-back-from-core) – the route
  from Core spot to HyperEVM, in short.
- [BTC on Hyperliquid: volatility and funding](#btc-on-hyperliquid-volatility-and-funding)
  – measured price moves, the funding rule and two years of funding, the
  costs a rebalance pays.

## Leverage and margin mode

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
  ([The perp leg](DEVELOPMENT.md#the-perp-leg)).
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

## The liquidation price, from precompiles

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
    ([The Hyper Core venue](DEVELOPMENT.md#the-hyper-core-venue)).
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
  ([The perp leg](DEVELOPMENT.md#the-perp-leg)).
- Hyperliquid's docs:
  [Liquidations](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/liquidations)
  (the formula above is its formula, with the mark substituted away),
  [Info endpoint: perpetuals](https://hyperliquid.gitbook.io/hyperliquid-docs/for-developers/api/info-endpoint/perpetuals)
  (`clearinghouseState`, `activeAssetData`, `meta`).

## `withdrawable`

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

## Account modes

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
    Core spot USDC (`CoreSpotUsdc.free`,
    [The tick loop](DEVELOPMENT.md#the-tick-loop)) is wrong too.
- Setting the mode: the exchange API's `userSetAbstraction` action (the
  SDK's `Exchange.user_set_abstraction`), or CoreWriter action 16. No
  market-55 fuse sends action 16, and a contract cannot sign the API
  action, so a vault stays in the mode it has.
- The code does not read the mode
  ([README, known limits](../README.md#limits-of-the-current-code)).
- Hyperliquid's docs:
  [Account abstraction modes](https://hyperliquid.gitbook.io/hyperliquid-docs/trading/account-abstraction-modes).

## Moving USDC back from Core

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

## BTC on Hyperliquid: volatility and funding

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
  ([The tick loop](DEVELOPMENT.md#the-tick-loop)).
- The hourly funding premium (below) also shows how far the perp's
  trading prices stray from the oracle: p99 0.11 %, max 0.32 %, above
  0.25 % in 2 of 17 520 hours. Hourly averages understate instant gaps.
- How often bands around the margin target would fire on these moves:
  [Returning excess margin](EXTENDING.md#returning-excess-margin).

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
  `capital_targets` ([The tick loop](DEVELOPMENT.md#the-tick-loop)). At
  the mean, the vault earns about 8.4 % of `D` a year, before costs.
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
