# IPOR Fusion Alpha – Delta-Neutral BTC Strategy

An alpha bot for a USDC-denominated, delta-neutral BTC basis strategy on an
IPOR Fusion Plasma Vault on HyperEVM: long spot wrapped BTC, hedged 1:1 by a
short BTC perp on Hyper Core. The yield is the perp funding.

## Status and known limits

A proof of concept: not ready for use with other people's money.
Development has stopped. The repository stays as a reference example, and
no limit below is planned to be lifted. The alpha bot has run on HyperEVM
mainnet, from a freshly provisioned vault to a hedged position. This
section lists what the code does not do and the risks no code removes.

Provided as is, without warranty of any kind (see [LICENSE](LICENSE)). If you
run it with real funds, you run it at your own risk.

### Limits of the current code

- **Margin only goes up.** Margin above its target stays on Hyper Core,
  where it earns nothing and cannot pay withdrawals
  ([Returning excess margin](docs/EXTENDING.md#returning-excess-margin)).
- **Withdrawals are paid from idle USDC only.** Nothing unwinds the legs,
  and the alpha bot deploys idle USDC to about zero, so a vault whose legs
  have converged cannot pay a withdrawal until the legs are unwound by
  hand ([Winding down a vault by hand](docs/SETUP.md#winding-down-a-vault-by-hand);
  [extending it](docs/EXTENDING.md#withdrawals-beyond-idle-usdc)).
- **No liquidation monitoring.** The short runs at Hyper Core's default
  leverage (a vault cannot set it), with margin sized as if at
  `MARGIN_LEVERAGE` (5x); the alpha bot neither reads the short's
  liquidation price nor warns near it. The price can be computed from the
  precompiles the alpha bot already reads
  ([The liquidation price, from precompiles](docs/HYPERCORE.md#the-liquidation-price-from-precompiles);
  [extending it](docs/EXTENDING.md#liquidation-monitoring)).
- **A liquidated vault does not recover by itself.** When a liquidation
  leaves the Core account at 0 or below with the vault's capital in UBTC,
  every tick stops before the spot leg can sell, and the error asks for a
  USDC deposit; with negative equity, that deposit may need repeating
  ([Recovering a liquidated vault](docs/EXTENDING.md#recovering-a-liquidated-vault)).
- **Nothing runs while the alpha bot is stopped.** Nothing rebalances the
  legs or tops the margin up, and only a tick refreshes the vault's stored
  Hyper Core value. A BTC move large enough meanwhile trips the NAV-jump
  breaker. Every Hyper Core action then reverts, the alpha bot's own
  refresh included, and so does every deposit and withdrawal, until
  FUSE_MANAGER re-grants the guards by hand. A small vault trips on a
  move of a few percent: about 2.5 % for a $160 vault
  ([Stopping the alpha bot](docs/SETUP.md#stopping-the-alpha-bot);
  [The Hyper Core market](docs/SETUP.md#the-hyper-core-market);
  [a refresh command](docs/EXTENDING.md#refreshing-market-55-from-vault-admin)).
- **A second alpha bot on the same vault is not refused.** Two alpha bots
  on one vault read the same state and each send a step, so a tick can
  move up to twice `MAX_STEP_USD`, and their perp orders' client ids can
  collide
  ([One alpha bot per vault](docs/EXTENDING.md#one-alpha-bot-per-vault)).
- **Provisional guard values.** The vault's Hyper Core market limits
  (order and position caps, the margin transfer cap, the mark-to-oracle
  deviation, the NAV-jump breaker, the transfer timeout, send caps) are
  proof-of-concept defaults. A margin move over the transfer cap is
  refused every tick, and spot increases wait meanwhile
  ([The Hyper Core market](docs/SETUP.md#the-hyper-core-market);
  [choosing them](docs/EXTENDING.md#guard-values-for-a-production-vault)).
- **The guards do not grow with the vault.** `provision` sizes the position
  cap, the margin transfer cap and the NAV-jump floor from
  `--expected-tvl-usd`. A vault that grows past it has its hedge orders
  refused at the position cap. No command resizes the guards: they are
  re-granted by hand
  ([The Hyper Core market](docs/SETUP.md#the-hyper-core-market);
  [a resize command](docs/EXTENDING.md#resizing-the-guards)).
- **The Core account mode is not checked.** The vault's Hyper Core fuses
  support only the standard mode (API values `default` and `disabled`),
  which keeps Spot and Perps balances apart. On an account in another
  mode, the margin moves and the vault's valuation of its Core account
  can be wrong ([Account modes](docs/HYPERCORE.md#account-modes);
  [a startup check](docs/EXTENDING.md#liquidation-monitoring)).
- **The Hyper Core fuses are deprecated.** `provision` adds the market-55
  fuses and pre-hooks that
  [IPOR's Fuse Whitelist](docs/SETUP.md#the-hyper-core-market) lists as deprecated;
  the alpha bot and `vault-admin` use them. The IPOR app warns
  the vault's Atomist about deprecated fuses. A vault cannot mix them with
  the replacement set
  ([Add the route from Core back to HyperEVM](docs/SETUP.md#3-add-the-route-from-core-back-to-hyperevm);
  [moving to the replacement](docs/EXTENDING.md#moving-to-the-replacement-market-55-set)).
- **Only Hyperliquid's own HyperEVM node is accepted.** The alpha bot and
  `vault-admin` take a node whose client version does not start with
  "hyperliquid evm" for a fork, and refuse it. Some RPC providers run
  reth-based HyperEVM nodes, which identify differently and are refused
  ([Creating and funding the vault](docs/SETUP.md#creating-and-funding-the-vault)).
- **Transient RPC errors stop the alpha bot.** A read or a swap that hits
  an RPC error (the public HyperEVM endpoint reports "invalid block height"
  now and then) ends the process; a failed Hyper Core write is logged and
  the tick goes on. The alpha bot does not restart itself; a restarted one
  re-reads everything and carries on
  ([Surviving RPC errors](docs/EXTENDING.md#surviving-rpc-errors-and-failed-steps)).
- **A crash after a swap hides the swap.** The `tick` event is logged only
  when a tick completes. If a read or the perp leg raises after a swap has
  landed, the traceback carries no swap transaction and no sign that the
  vault moved. The next start re-reads the legs and hedges the swap
  ([Surviving RPC errors](docs/EXTENDING.md#surviving-rpc-errors-and-failed-steps)).
- **Provisioning cannot resume.** A `vault-admin provision` that fails
  after the vault is cloned leaves a partly configured vault; `verify`
  lists what is missing, but no command finishes it
  ([Resuming provisioning](docs/EXTENDING.md#resuming-provisioning)).
- **The big-block flag is not checked at startup.** A `provision` whose
  clone times out can leave the alpha bot signer's big-block flag on. The
  alpha bot does not read the flag, and every transaction it sends then
  waits up to a minute for a big block
  ([Small and big blocks](docs/SETUP.md#small-and-big-blocks)).
- **UBTC is priced by a push oracle.** The vault values its UBTC by a
  RedStone feed (0.5 % deviation, 6 h heartbeat) and the short at Hyper
  Core's live mark; NAV can be off by up to 0.5 % of the spot leg, and a
  deposit or redeem can be timed against it. `vault-admin` shows the
  feed's age but refuses nothing
  ([Pricing UBTC from Hyper Core](docs/EXTENDING.md#pricing-ubtc-from-hyper-core)).
- **Swaps set no minimum output.** A spot swap is bounded only by the
  swapper's slippage cap
  ([a real minimum](docs/EXTENDING.md#a-real-minimum-output-on-swaps)).
- **Every tick refreshes the market value.** A tick that sends no perp
  order refreshes the vault's Hyper Core market value: a steady gas (HYPE)
  cost
  ([refreshing on a moved mark](docs/EXTENDING.md#refreshing-the-market-value-only-when-the-mark-moved)).
- **Gas is checked at startup only, and its price is not capped.** The
  alpha bot signer's HYPE is checked when the alpha bot starts; the per-tick
  refresh can drain it unnoticed while it runs. A tick sends at whatever
  gas price the node quotes, short spikes included
  ([Watching the signer's gas](docs/EXTENDING.md#watching-the-signers-gas)).
- **Order outcomes are not checked.** A perp order is immediate-or-cancel,
  and its fill is not confirmed; the next tick re-reads the position and
  corrects it. A dropped order shows only as an unchanged position. In a
  fast market, a limit priced off the mark may not cross the book for
  several ticks in a row, and the hedge stalls quietly until it does
  ([Checking order outcomes](docs/EXTENDING.md#checking-order-outcomes)).
- **A Core transfer that settles without effect goes unnoticed.** The tick
  waits while a transfer is pending, but does not tell a transfer that
  timed out without its credit from one that landed
  ([telling them apart](docs/EXTENDING.md#a-core-transfer-that-settles-without-its-credit)).
- **A step cap near the perp minimum stalls the spot leg.** A
  `MAX_STEP_USD` within about one lot of `PERP_MIN_TRADE_USD` ($10) passes
  the startup check, but every perp step rounds down under the minimum, so
  the hedge never trades. The alpha bot then holds spot increases back
  every tick (`spot_held_by`: `hedge_lag`) and buys nothing unhedged. Keep
  `MAX_STEP_USD` well above $10; the default, `DEFAULT_MAX_STEP_USD`, is
  $25.
- **Deposit quotes are wrong after a full exit.** When the vault holds
  assets but no shares (dust left after every share was redeemed),
  `vault-admin deposit` and `redeem` show a wrong share count in their
  prompt. The vault itself mints and pays correctly.
- **One depositor at a time.** `vault-admin release` cannot tell its own
  earlier release from another depositor's request of the same size, and
  may drop the other request
  ([Withdrawals beyond idle USDC](docs/EXTENDING.md#withdrawals-beyond-idle-usdc)).
- **`vault-admin` prints no transaction hashes.** Its commands report
  what changed (shares, USDC received, gas per provisioning step), but no
  transaction hash or block. They are on a HyperEVM explorer, under the
  alpha bot signer's address.
- **`vault-admin` sends into a pending vault.** While a Hyper Core transfer
  of the alpha bot is pending, the vault reverts deposits and redeems.
  `deposit` and `redeem` do not check for a pending action first: they
  send, revert and spend the gas
  ([refusing them](docs/EXTENDING.md#refusing-vault-admin-sends-into-a-pending-vault)).
- **A redeem can be sent too late.** `redeem` checks that the request is
  redeemable but ignores how much of its window is left. A window ending
  in the next block makes the redeem revert.
- **`vault-admin status` can show false cache drift.** Its reads are not
  pinned to one block, so a tick trading meanwhile shows part of its trade
  as drift.
- **`vault-admin status` needs `PRIVATE_KEY`.** It signs nothing, but reads
  the key to name the depositor whose withdrawal it shows, so a read-only
  command takes the hot key.
- **`vault-admin deposit` trusts the vault address.** It checks the
  vault's configuration, not that the address is a known deployment; a
  look-alike contract or a clone whose creator kept admin roles passes.
  `verify` checks that every fuse the strategy needs is installed and that
  the alpha bot signer holds its roles. Extra fuses and other role holders
  pass.
- **A short below the trade floor stays open.** At a target of zero, a
  short worth less than `PERP_MIN_TRADE_USD` ($10) is not closed.
- **Problems are logged at `info`.** The `tick` event is always logged at
  `info`, including ticks with a refused order or margin move, or a
  held-back spot leg; a log level above `info` hides them.
- **The vault address is not checksum-validated.** `PLASMA_VAULT_ADDRESS`
  is read without checking its EIP-55 checksum, so a mistyped mixed-case
  address is read as another address.
- **`PRIVATE_KEY` is not validated.** Any non-empty value is accepted,
  anvil's published test keys included. A malformed key fails with a
  library traceback, not a configuration error.
- **`.env` is searched upward.** With no `.env` in the checkout, the
  alpha bot and `vault-admin` load one from a parent directory, so a stray
  `.env` there can supply `PRIVATE_KEY` or `PLASMA_VAULT_ADDRESS`.

### Risks inherent to the strategy

- **Negative funding.** The yield is the perp funding; when funding turns
  negative, the short pays it
  ([measured funding](docs/HYPERCORE.md#btc-on-hyperliquid-volatility-and-funding)).
- **Liquidation.** A sharp BTC rise can liquidate the short. Margin sized
  as if at 5x leaves room for a rise of about 18.5 % (at BTC's
  `maxLeverage` when measured) while the margin is at its target, and
  less once BTC has risen and the margin waits for a tick to top it up
  ([distance to liquidation](docs/HYPERCORE.md#the-liquidation-price-from-precompiles)).
- **The wrapped BTC.** The spot leg holds a wrapped BTC token on HyperEVM:
  its peg, its issuer and the swap's liquidity are risks the hedge does
  not cover.
- **Residual delta.** Between ticks, and while one leg has traded and the
  other has not, the vault is not exactly neutral. At rest the alpha bot
  leaves gaps under its trade floor, `PERP_MIN_TRADE_USD` ($10)
  ([the hedge's resting residual](docs/EXTENDING.md#the-hedges-resting-residual)).
- **Costs.** Swap fees and slippage, perp fees and gas come out of the
  yield; a small vault may not cover them.
- **Venues and contracts.** Hyperliquid (Hyper Core and HyperEVM), the swap
  venue, the price oracles and the IPOR Fusion vault with its fuses can
  fail, pause or be exploited.

## Guides

- [Setup and operation](docs/SETUP.md) – set up and run the alpha bot.
- [Development](docs/DEVELOPMENT.md) – change it.
- [Hyper Core facts](docs/HYPERCORE.md) – measured facts about the venue
  the hedge lives on: leverage, liquidation, account modes, BTC's
  volatility and funding.
- [Extending](docs/EXTENDING.md) – designs for what the code leaves out,
  towards production.

## License

MIT, see [LICENSE](LICENSE).
