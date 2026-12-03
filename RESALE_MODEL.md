# Offline one-minute resale trainer

## Combined gold movement and contract model

Run `.\.venv\Scripts\python.exe -B -m btc15.gold_combined`. This pairs the cached GC=F gold minute bars with historical gold contract quotes. Gold features use consecutive completed bars through decision minus 60 seconds. They include 1-minute through 3-hour context and signed movement since the contract opened, volatility normalization, time remaining and a proxy probability/quote gap. The proxy is based on futures returns relative to the futures price at contract opening; it does not compare the raw futures price to the Pyth target or claim to reproduce Pyth prices.

The contract-only baseline is refit on exactly the same matched rows. Both use fixed classifiers, training before November 30 UTC, November 30 validation temperature scaling and December 1 onward historical testing, whole contracts and the existing purge. Missing underlying history is excluded equally. Results: `data/reports/gold-combined-20261202T070837Z/report.json`; saved isolated research models are in the same directory. No pointers or BTC trial files changed.

Across 68 historical test contracts, combined two-minute accuracy was 60.07% versus 61.30% baseline; three-minute accuracy was 60.46% versus 62.00%. At the fixed >=80% UP-score policy, combined net after the shared costs was -$12.294 over 37 entries (baseline -$27.262 over 52); three-minute net was -$22.289 over 35 entries (baseline -$24.226 over 35). The separate >=50% and delayed-entry scenarios also lost money. No model was deployed. This remains a futures-proxy experiment with uncertain actual candle latency, depth and fills, previously inspected dates and correlated outcomes; it is not evidence of funded profitability.

## Separate underlying gold-movement model

Run `.\.venv\Scripts\python.exe -B -m btc15.gold_movement` to train separate two/three-minute underlying gold futures direction models. This uses only GC=F gold futures OHLCV and time-of-day, with return/volatility/range context from one minute through three hours. It does not use BTC prices, BTC model weights or prediction-contract prices. Cached raw minute data: `data/external_gold/GC-minute-*.json`. All outputs are isolated under `artifacts/gold_movement_runs/`; no display/trial/trading pointer changes.

Run `20261202T065425Z` used 25,261 valid completed minute bars from November 4 through December 1 UTC, yielding 16,961 eligible samples. Dates are split chronologically 60/20/20, labels are kept away from boundaries, and missing sessions are never interpolated. Test accuracy was 47.07% for two minutes and 50.23% for three minutes over four test dates, versus majority baselines 49.32% and 49.28%. Both models had worse probability log loss than their prior baseline. Neither supports deployment.

The exact Pyth historical endpoint requires an API key; Dukascopy spot requests returned 429/503. The accessible alternative used here is COMEX gold futures history via Yahoo Finance, explicitly a futures proxy rather than spot/Pyth settlement gold. Continuous-contract rolls, historical bar latency, overlapping observations and the absence of executable contract prices limit interpretation. This predicts gold's own movement, so its accuracy is not contract-trading profitability.

## Gold versus BTC matched contract experiment

Run `.\.venv\Scripts\python.exe -B -m btc15.gold_compare`. It caches public KXGOLD15M bid/ask/volume/open-interest candles and matches BTC contracts by closing time, reusing earlier cached BTC history. Data cache: `data/external_contract_history/gold-btc-matched-14days.json`; isolated research models/results: `data/reports/gold-btc-comparison-20261202T065039Z/`. No display or trading model pointers change.

The run downloaded 813 matched 15-minute windows between November 18 and December 2 UTC. Five failed request batches are recorded; missing prices are not fabricated. Identical price/volume/OI features and fixed two/three-minute classifiers are trained separately for each asset, with training before November 30, validation November 30 for temperature scaling, December 1 onward testing, whole-contract groups and a 15-minute label purge. These price-only BTC controls differ from the richer live BTC models. Gold settlement uses Pyth Gold, not BTC's BRTI.

At fixed UP score >=80%, simulated historical test results after the common Robinhood Gold fee/slippage assumptions were: gold two minutes 89 entries -$33.345; gold three minutes 84 entries -$31.499; BTC two minutes 65 entries -$25.649; BTC three minutes 73 entries -$34.464. Direction accuracy was 64.30%/65.25% for gold, 61.51%/62.06% for BTC, across 118 test contracts per asset. The fixed >=50% comparison also lost money. None was deployed.

Profit replay uses $10 whole-contract budgets, buying the ask and selling the bid, Gold commissions, 1-cent exchange fee upper bound and 1-cent slippage per leg, one open position per contract, and unknown/uneconomical exit bounds. Same-candle-close entry remains an optimistic zero-delay proxy; a separate one-minute delayed-entry stress retains the original forecast exit time. Historical candle prices do not prove live execution size, fills, actual gold account fees or Robinhood gold-contract availability. Minute/outcome observations are correlated and there are no portfolio cash constraints.

## Current display: two- and three-minute contract direction

Run `run-resale-view.bat` for the independent display, or use the `2 & 3 minute outlook` tab on the dashboard's next normal startup. This has no order/alert controls and starts no collector. It reads the current trial's fresh quotes, settlement forecasts, BRTI and Coinbase flow/depth inputs through read-only connections. Direction is the future same-side selling bid versus the bid at the actual displayed decision time, not the settlement outcome and not guaranteed profit. Refreshes every five seconds; hides stale forecasts and horizons extending past expiry. Select YES or NO; use `Details & model results` for both sides, all probabilities, movement/net estimates, features and training diagnostics.

Explicit training: `.\.venv\Scripts\python.exe -B -m btc15.contract_direction`. It caches public Kalshi one-minute bid/ask candles over fourteen earlier days, in batches of 16 contracts to respect request-size limits. Cache: `data/external_contract_history/kalshi-14days-before-20261125.json`. Three rate-limited batches remain documented as gaps; no prices were invented. Training added 29,220 historical outcome rows from 1,280 contracts to the 11,080 causally matched local outcome rows. Historical candles are marked with missing-context/source flags, are restricted to training, and never masquerade as Robinhood fills or real-time receipt records.

Each horizon compares a fixed local-only classifier with a history-augmented classifier. Earlier training, November 30 UTC validation, and December 1 onward historical testing use whole contracts and a 15-minute label purge. Validation alone fits a confidence-softening temperature and chooses the variant; previously inspected test dates remain development evidence. A separate regression estimates bid movement for details. The display-only pointer is `artifacts/contract_direction_display.json`, isolated from all trading/trial model pointers.

Current run: `artifacts/contract_direction_runs/20261202T052413Z/`. Selected history-augmented models scored 60.15% / 60.75% historical direction accuracy (2 / 3 minutes), versus momentum baselines 51.85% / 52.83%, over 78 distinct contracts. **Scores >=80% were correct only 67.74% / 74.05%**, so the UI explicitly shows that overconfidence. Outcomes/minutes are correlated; these results do not establish profitability or reliable 80% confidence. All three UP/FLAT/DOWN probabilities are retained; flat means a bid change within 0.05 cent. Labels use the first fresh quote in the horizon-to-horizon+10s window. Actual historical candle dissemination times, manual execution delays and available contract size remain unverified.

## Earlier one-minute trainer

Run from this project folder:

```powershell
.\.venv\Scripts\python.exe -B -m btc15.resale_train
```

This command explicitly starts training. Merely starting the dashboard does not run it. It uses existing quote-audit signals and quote history, with read-only database connections and no downloads. It writes separate timestamped outputs beneath `artifacts/resale_minute_runs/`: `model.joblib`, `report.json`, and `test_trades.json`. It does not publish a model or change the running trials.

The target is the future executable bid 60–75 seconds after a hypothetical entry delayed five seconds. Inputs are known at decision time: contract bid/ask, spread, opposite-outcome quotes, 10/30/60-second quote changes and coverage, time remaining, and the previously recorded settlement probability. Both outcomes are included; duplicate market/minute signals across model versions are removed. Settlement results are not the target, and no 80% settlement-confidence filter is imposed.

Three fixed candidates are compared: unchanged bid, scaled ridge regression, and a small gradient-boosted regressor. Training uses the earliest 60% of UTC market days, validation the next 20%, and evaluation the last 20%, with a 15-minute boundary purge. Model choice uses validation only. The unchanged-bid benchmark may win; there is no automatic retraining or promotion after seeing test results. At least five days and ten labeled markets per partition are required. The optional `--as-of UNIX_TIMESTAMP` freezes the cutoff, subject to historical retention.

The test policy requires at least 2¢ predicted net advantage per contract, a spread no wider than 5¢, $10 independent budgets, Gold commissions, the 1¢ exchange-fee upper bound per contract per leg, and 1¢ adverse slippage per leg. It chooses at most one side at a time, rechecks price at delayed entry, and reports missing exits and worst/best bounds. It does not assume every minute is a trade. Low prediction error alone does not establish profit; check net returns, trade count, and missing-label coverage in the report.

These dates have already been used in earlier research. The chronological test is historical evidence, not a new prospective profitability trial. Public quotes do not establish available size or actual fills. There are no new live trading connections.

## Execution audit, opportunity census, and display-only projections

Run `.\.venv\Scripts\python.exe -B -m btc15.resale_opportunities` for a reproducible saved audit of the largest recorded win and a model-free census on all existing quotes through the command's frozen start time. Outputs are timestamped under `data/reports/resale-audit-census-*/`: `winner_audit.json`, `census.json`, and individual `opportunities.json`. The census samples every observed contract-minute, both sides, regardless of confidence. It reports missing pairs separately and splits results by price and time remaining. Its overlapping hypothetical $10 entries are not portfolio returns.

Costs use the existing Gold schedule with the 1-cent exchange-fee upper bound per contract per leg; actual account fees may be lower. Spread is already in the entry ask and exit bid. A nonpositive sale after fees is flagged as uneconomical, not fabricated as a fill. The all-row mean assigns those positions zero recovery as a conservative bound; a separate mean includes only economical exits. Neither establishes real execution or capacity. Existing trial and older report accounting are unchanged.

The **Near-term resale** tab displays the already-saved enriched boosting model's expected YES/NO resale bids, bid changes, and hypothetical net after costs. It does not train, promote, place orders, or send alerts. A regression estimate is not a calibrated up/down probability. Forecast inputs stay frozen at their recorded decision time, with receipt-time checks; current bids are a separate column. The target is 60–75 seconds after a delayed entry (about 65–90 seconds after the recorded decision), and forecasts expire rather than silently carrying into another contract.

To view it without restarting the collecting dashboard, run `run-resale-view.bat`. This opens only a read-only companion window with the same tab. The main dashboard includes the tab on its next normal startup. No collector starts in the companion and it makes no network requests.

## Fixed holding-period and net-dollar experiment

Run `.\.venv\Scripts\python.exe -B -m btc15.resale_horizons compare`, then `.\.venv\Scripts\python.exe -B -m btc15.resale_horizons fit --run <comparison-directory>`. The stages are deliberately separate. The first compares 30/60/120/180-second holds with identical delayed entries, reports common eligible and common recorded cohorts separately, and freezes a horizon using validation equal-contract mean net with zero-recovery bounds. The second fits one fixed net-dollar boosting regressor and a shallow price/time net-profit control. It reports both predicted-net-positive entries and the existing 2-cent-per-estimated-contract buffer without test-selected thresholds.

The experiment uses the census's saved data cutoff and original chronological validation/test dates, known-at-decision inputs, whole-contract groups and a 15-minute label purge. Missing exits remain in policy evaluation, block reentry to expiry and receive zero recovery for the bound. Uneconomical exits have the same conservative recovery treatment. Common horizon eligibility excludes late entries where a three-minute hold cannot finish before expiry. Opportunity means are not portfolio returns. Protected model/configuration hashes are checked before/after; artifacts remain isolated and research-only.

Latest run: `data/reports/resale-horizons-20261202T050843Z/`. Validation selected 120 seconds. Historical test net-profit policy: 25 entries, -$32.641 after modeled costs; fixed 2-cent buffer: 16 entries, -$10.713. The price/time control abstained. Nothing was promoted, and the settlement trial was not changed.

## Matched BTC/index and trade-flow comparison

Run `.\.venv\Scripts\python.exe -B -m btc15.resale_enrichment` to reproduce the separate comparison using the original run's saved data cutoff. It compares identical ridge and small boosting configurations on a shared cohort, with and without previously observed BRTI, distance to target, averaging-aware probability, volatility, Coinbase flow, depth, and microprice features. Feed receipt times must precede each decision; queue-flow features are excluded because early coverage was inadequate.

The comparison retains missing validation exits, reports loss/payout bounds, and evaluates the same fitted models at five- and fifteen-second entry delays. The minimum validation screen requires twenty entry markets over at least two days, positive worst-missing net at both delays, and no negative worst-missing validation day. These are preliminary screens, not proof of skill. Outputs and all fitted models go only to `artifacts/resale_enrichment_runs/`. Existing trial files are not modified. Historical results already examined remain development evidence.
