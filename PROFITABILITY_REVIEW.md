# Profitability review — November 29, 2026

The original simulation has 270 settled entries, 223 correct outcomes (82.6%),
and **-$939.2559** realized P&L, leaving $60.7441. These are simulated results,
not a reconciliation of the user's real brokerage account. The account and all
transactions were preserved; there was no reset or retrospective repair.

178 entries had negative model-estimated value after the configured costs;
those entries lost $716.36. The remaining entries also lost money. A high win
rate or a positive estimated edge alone did not establish a profitable strategy.

## Findings from the supplied advice

- Confirmed: the GUI retrained and published its **base** minute model every six
  hours. The inactive feedback model shown in the UI did not prevent base changes.
  `minute_model.json` is the active path under the every-minute schedule; the
  pasted `train_horizons` function handles the separate fixed-horizon path.
- Original versus current weights were compared on identical later features:
  24 contracts / 359 minutes. The old model's Brier was 0.1798 versus 0.1684 for
  current weights, while first-80% accuracy was 87.5% versus 83.3%. This small,
  mixed comparison cannot justify blaming all losses on retraining or rolling back.
- Price/volatility/index alignment is relevant. A popular chart layout or more
  indicators is not evidence of a cost-adjusted advantage in this exact contract.
  The existing main features already cover multiple timeframes through 24 hours.
- Most useful non-candle data is already being collected: actual BRTI index and
  its minute average, BTC book imbalance, microprice, signed trade flow, spread,
  cross-venue dispersion and price agreement, plus timestamped news/calendar data.
  Equities are not configured. No missing equities values are represented as a
  working stock signal.
- The CoinGlass heatmap is modeled liquidation concentration; its API requires
  a subscription. It is not a verified map of every future forced order. Some
  derivatives data is delayed: the documented Deribit summary open interest is
  eight hours late. No such observation was inserted as real-time training data.

## Experiments completed

1. Replayed the first qualifying causal quote for predeclared confidence/value
   policies, including last 8, 5 and 3 minutes. All lost after costs. The later
   chronological comparison also lost. Replaying at a fixed $10 budget is a
   counterfactual, not the actual ledger with its historical changing budgets.
2. Tested 20/30/40% stop rules at a later observed bid, with two distinct ticks,
   five-second confirmation and five-second execution latency. Only 27 of 233
   matching RH orders had full paths without an observation gap over 15 seconds.
   The 20% version improved that narrow cohort but still lost and cut seven
   eventual winners. Stops can execute below their threshold. None was enabled
   as an account guarantee or a real Robinhood order.
3. Retrained three historical specifications with fit/calibration/selection/test
   partitions and 27-hour purges. The 45-day control won the earlier selection
   period. Shorter weighting and a linear alternative did not establish better
   trading performance. New operational weights remain shadow candidates.
4. Trained a BRTI/microstructure residual early on 449 contracts (66,691 repeated
   snapshots, not 66,691 independent labels), without lowering the existing live
   release threshold. Its later Brier improved slightly. The separate broad
   context model was rejected for a worse Brier score.
5. Added a quote-anchored residual to test incremental information beyond current
   market odds. On the common quote-paired 84-market comparison: Brier was 0.1510
   for issued predictions, 0.1490 for the index/flow candidate, 0.1379 for the
   quote-anchored model and 0.1347 for market midpoint alone. Lower is better.
   These probability improvements did not establish profitable entries.
6. Checked the published Gold commission: `min(round_up_cent(.05*p*(1-p)*n), .01*n)`,
   plus an exchange fee. New trials use a conservative one-cent exchange upper
   bound. A fee-only substitution on identical old positions improves the loss by
   about $55.47 to -$883.79; it does not make that history profitable. Actual
   order-review fees and fills may differ. Existing ledger costs stay recorded.

The tests reuse dates from earlier research and were conducted after observing
losses. They are retrospective evidence, not independent proof or promised returns.

## Operational changes

- `paper_entries_enabled: false` and `trade_alerts_enabled: false` in config keep
  new account entries, trade drafts, handoffs and buy notifications disabled.
  The existing $10 budget, $1,000 initial-account record and transaction history
  were preserved. Forecast and market-data collection continue normally.
- Scheduled training and **Train candidate** stage files under `artifacts/candidates/`;
  refresh completion no longer swaps the active model. In research mode, optional
  feedback/fast-model promotions cannot change the frozen baseline probabilities.
  Data checks run every six hours; scheduled fitting now waits for 500 new distinct
  finalized contracts. A manual candidate fit remains available. See the
  [105,000-forecast follow-up](RETRAINING_RESEARCH.md).
- Fixed a risk-policy bug: `value` mode now applies both daily-loss and open-position
  caps. It already required positive estimated value after costs and limited spread.
- Frozen forward trials compare baseline, retrained, index/flow and quote-anchored
  models at 15/5/3-minute limits. They have a **separate** append-only database and
  independent hypothetical $10 stakes. Entries require a later quote after five
  seconds, fresh model rechecks, costs, a positive 3c estimated edge, and whole
  contracts. Stops are compared on subsequently observed complete quote paths.
- Trial model checksums and settings are pinned in `artifacts/profitability_trial.json`.
  Signal-window prediction receipts are saved even below 80%, with immutable
  timestamps and prices. Official labels produce per-model Brier scores,
  first-80% reliability and 70–80% missed-opportunity calibration groups.
  No earlier observations are backfilled as new prospective results. The predeclared
  primary policy is `index_flow_5`; other cells are diagnostic. No-trade earns zero.
- No model or policy auto-promotes. The primary needs 100 settled new trades over
  at least seven settlement days, a positive daily-block 99% bootstrap lower bound
  and positive results under an extra 1c/contract cost stress before manual review.
  Passing those screens still requires checking calibration, quote coverage and
  sensitivity to fees/fills. A positive result on one of many tried policies is
  not sufficient.
  These screens are now evaluated once at the end of a declared 14-day window,
  after all recorded forecast markets have official labels. A failed or
  insufficient window stays recorded; it is not repeatedly retested until it passes.

## Where to see results

- App **Trials**: `data/reports/profitability/live.html`
- Audit: `data/reports/profitability-2026-11-29/report.html`
- Machine-readable audit, transactions, policy entries, stop comparisons,
  frozen-model comparison and retraining/auxiliary results are alongside it.
- Forward receipts: `data/profitability_trials.sqlite3`
- Before-change config, model and paper-ledger backup: `data/reports/profitability-2026-11-29/before_changes/`

Keep the desk running and the PC awake to collect forward evidence. No real
order is submitted by this project. The current evidence supports remaining in
research mode, rather than resuming real purchases from an 80% label.

Primary references checked November 29:

- [Robinhood event contracts and current Gold commissions](https://robinhood.com/us/en/support/articles/robinhood-event-contracts/)
- [Kalshi crypto settlement and index averaging](https://help.kalshi.com/en/articles/13823838-crypto-markets)
- [Coinbase exchange order-book and trade channels](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels)
- [Deribit summary data and open-interest delay](https://docs.deribit.com/api-reference/market-data/public-get_book_summary_by_currency)
- [CoinGlass API permissions](https://docs.coinglass.com/reference/plans-and-permissions)
- [CoinGlass modeled liquidation workflow](https://docs.coinglass.com/reference/common-workflows)
