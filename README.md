# IPOR Fusion Alpha – Delta-Neutral BTC Strategy

An alpha bot for a USDC-denominated, delta-neutral BTC basis strategy on an
IPOR Fusion Plasma Vault on HyperEVM: long spot wrapped BTC, hedged 1:1 by a
short BTC perp on Hyper Core. The yield is the perp funding.

## Status and known limits

A proof of concept: not ready for use with other people's money. The
alpha bot has run on HyperEVM mainnet, from a freshly provisioned vault to
a hedged position. This section lists what the code does not do yet and
the risks no code removes.

### Limits of the current code

- **Margin only goes up.** Margin above its target stays on Hyper Core,
  where it earns nothing and cannot pay withdrawals. **Planned:**
  returning excess margin to the vault.
- **Withdrawals are paid from idle USDC only.** Nothing unwinds the legs,
  and the alpha bot deploys idle USDC to about zero, so a vault whose legs
  have converged cannot pay a withdrawal. **Planned:** unwinding for
  withdrawals ([Withdrawing](docs/SETUP.md#withdrawing)).
- **No liquidation monitoring.** The short runs at Hyper Core's default
  leverage (a vault cannot set it), with margin sized as if at
  `MARGIN_LEVERAGE` (5x); the alpha bot neither reads the short's
  liquidation price nor warns near it.
  **Planned:** reading the liquidation price and warning near it.
- **A liquidated vault does not recover by itself.** When a liquidation
  leaves the Core account at 0 or below with the vault's capital in UBTC,
  every tick stops before the spot leg can sell, and the error asks for a
  USDC deposit; with negative equity, that deposit may need repeating.
- **Nothing runs while the alpha bot is stopped.** Nothing rebalances the
  legs or tops the margin up, and only a tick refreshes the vault's stored
  Hyper Core value: after a large BTC move, deposits and withdrawals
  revert at the NAV-jump breaker until the alpha bot runs again
  ([Running](docs/SETUP.md#running)).
- **Provisional guard values.** The vault's Hyper Core market limits
  (order and position caps, the margin transfer cap, the mark-to-oracle
  deviation, the NAV-jump breaker, the transfer timeout, send caps) are
  proof-of-concept defaults. A margin move over the transfer cap is
  refused every tick, and spot increases wait meanwhile. **Planned:**
  settled values
  ([The Hyper Core market](docs/SETUP.md#the-hyper-core-market)).
- **The Core account mode is not checked.** The vault's Hyper Core fuses
  support only the Standard mode, which keeps Spot and Perps balances
  apart; on an account in another mode, the margin moves and the vault's
  valuation of its Core account can be wrong
  ([Hyper Core: the vault's own account](docs/SETUP.md#hyper-core-the-vaults-own-account)).
- **Transient RPC errors stop the alpha bot.** A read or a swap that hits
  an RPC error (the public HyperEVM endpoint reports "invalid block height"
  now and then) ends the process; a failed Hyper Core write is logged and
  the tick goes on. The alpha bot does not restart itself; a restarted one
  re-reads everything and carries on.
- **Provisioning cannot resume.** A `vault-admin provision` that fails
  after the vault is cloned leaves a partly configured vault; `verify`
  lists what is missing, but no command finishes it.
- **UBTC is priced by a push oracle.** The vault values its UBTC by a
  RedStone feed (0.5 % deviation, 6 h heartbeat) and the short at Hyper
  Core's live mark; NAV can be off by up to 0.5 % of the spot leg, and a
  deposit or redeem can be timed against it. `vault-admin` shows the
  feed's age but refuses nothing.
- **Swaps set no minimum output.** A spot swap is bounded only by the
  swapper's slippage cap.
- **Every tick refreshes the market value.** A tick that sends no perp
  order refreshes the vault's Hyper Core market value: a steady gas (HYPE)
  cost.
  **Planned:** refreshing only when the BTC price has moved.
- **Gas is checked at startup only, and its price is not capped.** The
  alpha bot signer's HYPE is checked when the alpha bot starts; the per-tick
  refresh can drain it unnoticed while it runs. A tick sends at whatever
  gas price the node quotes, short spikes included.
- **Order outcomes are not checked.** A perp order is immediate-or-cancel,
  and its fill is not confirmed; the next tick re-reads the position and
  corrects it. A dropped order shows only as an unchanged position.
- **A Core transfer that settles without effect goes unnoticed.** The tick
  waits while a transfer is pending, but does not tell a transfer that
  timed out without its credit from one that landed.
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
  may drop the other request.
- **`vault-admin deposit` trusts the vault address.** It checks the
  vault's configuration, not that the address is a known deployment; a
  look-alike contract or a clone whose creator kept admin roles passes.
- **A short below the trade floor stays open.** At a target of zero, a
  short worth less than `PERP_MIN_TRADE_USD` ($10) is not closed.
- **Problems are logged at `info`.** The `tick` event is always logged at
  `info`, including ticks with a refused order or margin move, or a
  held-back spot leg; a log level above `info` hides them.
- **The vault address is not checksum-validated.** `PLASMA_VAULT_ADDRESS`
  is read without checking its EIP-55 checksum, so a mistyped mixed-case
  address is read as another address.
- **`.env` is searched upward.** With no `.env` in the checkout, the
  alpha bot and `vault-admin` load one from a parent directory, so a stray
  `.env` there can supply `PRIVATE_KEY` or `PLASMA_VAULT_ADDRESS`.
- **The SDK is a pre-release build.** The alpha bot pins a development
  build of the `ipor_fusion` SDK.

### Risks inherent to the strategy

- **Negative funding.** The yield is the perp funding; when funding turns
  negative, the short pays it.
- **Liquidation.** A sharp BTC rise can liquidate the short. Margin sized
  as if at 5x leaves room, not a guarantee.
- **The wrapped BTC.** The spot leg holds a wrapped BTC token on HyperEVM:
  its peg, its issuer and the swap's liquidity are risks the hedge does
  not cover.
- **Residual delta.** Between ticks, and while one leg has traded and the
  other has not, the vault is not exactly neutral. At rest the alpha bot
  leaves gaps under its trade floor, `PERP_MIN_TRADE_USD` ($10).
- **Costs.** Swap fees and slippage, perp fees and gas come out of the
  yield; a small vault may not cover them.
- **Venues and contracts.** Hyperliquid (Hyper Core and HyperEVM), the swap
  venue, the price oracles and the IPOR Fusion vault with its fuses can
  fail, pause or be exploited.

## Guides

- [Setup and operation](docs/SETUP.md) – set up and run the alpha bot.
- [Development](docs/DEVELOPMENT.md) – change and extend it.

## License

MIT, see [LICENSE](LICENSE).
