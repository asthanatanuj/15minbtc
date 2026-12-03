# BTC15 project handoff: one-minute contract resale research

Prepared December 1, 2026, approximately 8:28 PM America/Los_Angeles.
Workspace: `C:\Users\prate\Desktop\15minbtc`.
This handoff distinguishes implemented behavior, historical results, proposals, and unfinished work. The saved JSON reports and source code are authoritative for exact receipts. Values below are simulated dollars unless otherwise stated.

## 1. Immediate situation and user expectations

The user wants a profitable Bitcoin prediction-market strategy. The newest endeavor predicts the resale bid of an existing 15-minute contract approximately one minute after entry, rather than holding it to binary settlement. This is not a new one-minute exchange contract and not a spot-BTC trading model.

The user explicitly requires low usage: reuse recorded data and code, calculate with scripts, return small summaries, avoid broad parameter searches, and leave the current live settlement trial collecting. They welcome disagreement when warranted, but expect concrete action and dislike repeated caveats in place of performing a requested analysis.

This file was updated December 2, 2026 after the later holding-period, loss-audit, 2/3-minute direction, reversal-frequency, and gold experiments. Sections 17 onward supersede older statements about the "most recent" experiment, live process IDs, and next actions. No research model described in those sections was deployed for funded trading.

Current conclusion: matched-quote historical test results are positive, but concentrated in one large winning trade; all other executed trades collectively lost. Validation and data coverage do not establish a robust profitable strategy. Do not describe the result as either proven profitability or universally negative historical P&L.

## 2. Protect the running project

- Keep the existing dashboard and settlement trial running; offline resale scripts do not require a restart.
- Account paper entries and buy notifications are both disabled in `config.json`: `paper_entries_enabled=false`, `trade_alerts_enabled=false`. Offline research trades are separate from the account ledger.
- No resale model has been deployed, connected to funded trading, or made an automatic promotion candidate. The saved resale artifacts are research only.
- Do not rewrite the active settlement models, trial registry, review dates, or historical paper ledger to accommodate resale research.
- Public quotes are not proof of executable size or actual fills. All resale entry/exit values are simulated using recorded quotes and stated cost assumptions.
- Never print or copy credentials from `data/feed_credentials.json`, `data/notification_settings.json`, private keys, or signing files. Credentials and a Telegram token appeared in older chat messages; their values are deliberately omitted from this file.

Live state checked at preparation time:

| Item | Observed state |
|---|---|
| Dashboard | `BTC15 Review Desk`, responsive, actual Python process 10492; launcher process 8408 |
| Uncertainty status | About 8 seconds old, collecting matched index/volatility forecasts and later quotes, no error |
| Trial | `uncertainty-2026-11-30-v1` |
| Baseline minute model | `60ced58ef880c05f` |
| Index + queue model | `64a3fc09dd2e89de` |
| Uncertainty model | `11a20e2316897c53` |
| Gaussian index reference | `4afafbca20c7999c` |
| Development review | December 2, 2026, 8:30 PM Pacific |
| Fixed evaluation end | December 7, 2026, 8:30 PM Pacific; allow final outcomes to settle |

Latest live issued first-80%-signal accuracy was baseline 40/54, index+queue 41/55, uncertainty 41/55, Gaussian index 41/55, over 56 labeled markets. In the new trial's final-five-minute, five-second-delay simulated policies, baseline had 14 settled entries for -$64.32; index+queue 2 for +$2.92; uncertainty 1 for +$2.30; Gaussian index 1 for +$1.46. These are a separate experiment from resale results and are time-sensitive.

## 3. Background and why resale was considered

The original aim was to forecast whether BTC finishes above or below a 15-minute market target, ideally reaching 80% confidence before the Robinhood ask reflects it. The user first discussed entering with 5 minutes remaining, then 7–8 minutes, then forecasting from the opening and updating each minute. An early simulated account started at $1,000; budgets evolved from $10 to requested $100, and the saved research-era budget is now $10.

Earlier work added or researched multi-timeframe price patterns, several exchanges, settlement-index differences, trade volume and microstructure, market regimes, economic calendars/news, one-minute BTC spot research, calibration, delayed execution, and stop-loss diagnostics. Do not assume every earlier suggestion was deployed. In particular, stop losses are diagnostics, not a proven enabled remedy; optional equities feeds require separate credentials. More indicators, repeated retraining, and high confidence do not themselves establish an edge.

The legacy paper ledger had 270 settled trades, 223 winners and 47 losers, losing $939.26. Average winning trade profit was about $8.24 while the average losing stake was about $59.09. Entries at or above 80 cents lost $963.64 across 233 trades; the 37 cheaper trades gained $24.38. Entries with more than five minutes left lost $868.01, and later entries lost $71.24. Price and time groups overlap: these are descriptive associations, not causal filters or evidence a new rule generalizes. Ledger monetary storage uses `UNITS=10000`; forgetting this scale produces wildly incorrect dollar amounts.

The project consequently moved to research-only mode with frozen models and prospective comparison, rather than continually publishing each retrained candidate. README describes staged training after sufficient new finalized markets. Do not override this policy or restart training on a dashboard status request.

The user later asked about correct predictions skipped at high prices. At that historical check, among 47 settled markets and using each model's first 80%+ signal strictly above 90 cents in the final five minutes, excluding markets it entered: index+queue was correct in 42/44, uncertainty in 43/45. Using at-or-above-90 rather than strictly-above-90 changes the first selected signal and the correct count. These calls were not all rejected solely by the price cap; value/spread checks also applied. One loss at a 95-cent purchase wipes out 19 five-cent settlement wins before fees.

The current settlement trial checks confidence >=80%, ask strictly below 90 cents, estimated net edge >=3 cents, spread <=5 cents, and fresh quotes, followed by a delayed recheck. The main new policies operate in the final five minutes, with 5/15/30-second diagnostic delays and $10 stakes. A model can forecast correctly without offering an economically favorable entry.

The user then proposed forecasting minute-to-minute changes in contract prices and selling before settlement. This can profit independently of the final YES/NO outcome, but incurs entry and exit costs. Predicting spot BTC direction alone is insufficient: contract prices also reflect target distance, time remaining, volatility, and market quotes.

## 4. Operational interruption and unrelated infrastructure tangent

The app stopped overnight because Windows Update requested a planned reboot, not because a model error was established:

- December 1, 1:22:20 AM Pacific: Windows Event 1074, `MoUsoCoreWorker.exe`, planned restart.
- 1:22:43 AM: shutdown; 1:23:03 AM: boot.
- App did not relaunch and collection was absent until explicitly restarted at approximately 11:13 AM.

After restart BRTI history initially lacked sufficient coverage. Existing `BrtiHistoryRecovery` runs with the learning runtime, retrieves real entitled historical samples, preserves actual receipt times, and does not fabricate missed predictions. It recovered 22,389 samples in the observed recovery and later reported zero gaps. Live collection resumed normally.

A request to fix 'issues' was initially misunderstood as restart reliability rather than profitability. Files added/modified during that tangent include `btc15/desktop_recovery.py`, `install-desktop-startup.ps1`, `run.bat`, `btc15/cli.py`, and `btc15/dashboard.py`:

- Optional startup shortcut installer, removable with `-Remove`.
- Launcher retries unexpected exits with backoff, stops after repeated startup failures; normal window close stops.
- CLI single-dashboard file lock, and `--research-only` automatic-start checks.
- Dashboard exits on a dead monitor worker so a supervising launcher can recover it.

The user clarified that profitability was the intended issue. This tangent was not fully completed or validated as an installed recovery system. The startup shortcut was explicitly checked while preparing this handoff and does not exist. The current instance was launched directly through `main.py dashboard --research-only`, so do not assume a supervising launcher is protecting it. Do not install new startup behavior unless that becomes the requested scope.

## 5. Profitable-wallet research and UI, distinct from resale models

Before resale, the user asked about following profitable public Polymarket traders. `btc15/polymarket_wallet_scan.py` is a GET-only public-data scanner. Results are under `data/reports/polymarket-btc15-wallets-2026-11-30/`:

- `report.html`, `report.json`, candidate discovery, per-wallet results, and cached raw request receipts.
- 284 discovered candidates; 80 wallets assessed; 77 passed pagination/history checks; 26 had positive realized and total canonical BTC15 position P&L. Three incomplete wallets are excluded from rankings.
- Strict canonical `btc-updown-15m-TIMESTAMP` classification; other BTC horizons and unclassified positions are not guessed into BTC15.
- All losing positions and both outcomes are included. Closed/redeemable views of the same economic position are reconciled instead of double-counted.
- Reported total includes marked open/unredeemed exposure. Fees/rewards were not independently reconciled; totals are not audited cash withdrawals or net returns on capital. This is a candidate sample, not a global exhaustive ranking.
- Leading sampled totals: bosona 91,443.3540 USDC; mo-money 89,091.3680; almach 85,871.9522; Sharky6999 54,467.8581; drfc4eybh7i8 27,818.3276. Full list and addresses are in the report.
- Bosona, mo-money and almach had activity in both outcomes in 57.4%, 60.5%, and 55.4% of their BTC15 markets; drfc4eybh7i8 88.2%. This may reflect hedging, reversals or market making; it does not establish predictive accuracy. Sharky6999's last BTC15 market in the snapshot was November 3.

The scanner reuses cached responses in an existing output directory. Use a new directory for a fresh scan; `--offline-rebuild` performs no requests. The completed scan is expensive to repeat unnecessarily. Nine accounting tests passed at implementation.

The user asked for a simple whale tab, initially saying Coinbase. This was misunderstood; the user clarified that they meant the profitable Polymarket wallets. The provisional anonymous Coinbase-whale UI and collector edits were removed before deployment. The actual implemented tab is **Profitable traders**, next to **Forecasts**:

- `btc15/wallet_ui.py` reads the frozen shortlist of 26 wallets.
- Fetches public Polymarket.com `/v2/trades?user=WALLET&limit=500`, roughly every 20 seconds, four workers. No wallet/broker credentials or order endpoints.
- Displays BTC15 public fills, trader, action, outcome, amount, historical price and market; filter by trader; double-click opens profile.
- 'Recent buyers' counts distinct tracked wallets that bought each outcome in the same contract in the last five minutes. A wallet may count on both sides. Counts are not current holdings, net exposure, independent people, or model confidence; subsequent sells are not netted out.
- Displays unavailable-wallet and capped-history counts; older fills may be retained after fetch failure. A shortlist based on an older profitability snapshot is not a live ranking.
- These wallet signals are not resale-model features, and no forward copy-trading experiment was started.
- Tests in `tests/test_wallet_ui.py`, with stream tests, totaled 11 passing checks at implementation. An integration error involving footer packing after adding the notebook was fixed (`before=pages`).

Polymarket.com is not Polymarket US or Robinhood. Do not silently substitute venue quotes, settlement definitions or fees when comparing/copying trades.

## 6. Data and reproducibility for resale

Primary offline inputs:

| File | Relevant contents |
|---|---|
| `data/quote_audit.sqlite3` | `signals`: recorded forecasts paired with fresh asks; `followups`: 30/60-second later bids |
| `data/lead.sqlite3` | `quotes`: ticker, quote timestamp, receipt timestamp, both sides' bid/ask; other research predictions |
| `data/paper.sqlite3` | `minute_forecasts.details`: original forward forecasts, features, target and timestamps where present; legacy account ledger |
| `data/research.sqlite3` | Indexed `samples` for BRTI and Coinbase microstructure, with event and available/receipt timestamps; feed status |

Existing historical BTC/index prices are used as inputs. They cannot substitute for the contract bid that determines resale proceeds. The analyses use actual recorded contract entry asks and later bids, not changes in BTC dollars as synthetic contract P&L.

`signals` contains an existing model's settlement probability, not a one-minute profitability label. Both YES and NO are reconstructed for training from quotes; duplicate model-version signals are reduced to one observation per ticker/minute/outcome. Thus two outcome rows do not represent two independent market decisions.

The initial audit inspection found 7,175 signals across 602 contracts, with 6,528 60-second followups. The active minute model supplied approximately 1,939 signals at that moment. Counts increased slightly as the app kept collecting.

Frozen training/enrichment cutoff: **1796184131.6500862**, equivalent to **December 1, 2026, 8:02:11.650086 PM Pacific**, or **December 2, 04:02:11.650086 UTC**. Artifact folder dates beginning `20261202` are UTC; they are still December 1 locally. Later matching/enrichment diagnostics reuse this cutoff.

The sources are opened read-only, and no missing exit price is interpolated. A usable exit must be a fresh recorded bid in the permitted 60–75-second window after the delayed entry. Missing exits are unknown simulated outcomes, not failed real sell orders.

## 7. First experiment: resell using existing settlement forecasts

Code: `btc15/resale_check.py`; tests: `tests/test_resale_check.py`.
Output: `data/reports/resale-60s-2026-12-01/report.json`.

Used 1,940 active-minute-model signals across 170 markets and 21,316 quote records. Tested fixed confidence-only and existing value-style policies, $10 budgets, five-second entry delay, actual later asks/bids, Gold fees, and two slippage assumptions. No new resale model was trained for this experiment. Overlapping positions within the same contract are prevented; these are independent fixed-stake simulations, not account cash/daily-loss replay.

| Policy/scenario | Completed | Missing exits | Completed-trade net |
|---|---:|---:|---:|
| >=80% settlement confidence; no extra slippage | 408 | 58 | -217.761 |
| Same; 1 cent adverse slippage per leg | 367 | 23 | -281.383 |
| Existing confidence/value/price/spread filters; no extra slippage | 81 | 0 | -102.058 |
| Same; 1 cent adverse slippage per leg | 71 | 0 | -97.087 |

Different costs can change eligibility, quantity and subsequent nonoverlap, so slippage variants need not have identical trade counts. For the 81-trade case gross P&L before fees was already -66.288. The later chronological 30% check lost 49.922 across 26 trades under the quoted/no-extra-slippage value policy. These historical dates had already been examined elsewhere; this was not fresh prospective evidence.

Conclusion: settlement confidence alone did not demonstrate an advantage for short resale. The user then requested a distinct resale model, initially code only to conserve usage.

## 8. Dedicated resale trainer and its first run

Code: `btc15/resale_train.py`; docs: `RESALE_MODEL.md`; tests: `tests/test_resale_train.py`.
The code was first written and tested without fitting real data, as requested. It was run only after the user explicitly asked.

Target and inputs:

- Predict the executable future bid 60–75 seconds after a hypothetical entry delayed five seconds from the decision.
- Estimators learn future bid minus current bid; predictions add back current bid and clip to [0,1]. This residual target was already implemented; do not propose it as a new fix.
- Eighteen original features: current/opposite bids and asks, spread, midpoint, time remaining, recorded settlement probability/gap, 10/30/60-second quote changes and history indicators.
- Inputs are known at decision time. Later entry prices and exit labels are evaluation metadata, not model features. No 80% settlement-confidence entry gate is used by the resale model.
- Three fixed candidates: unchanged-bid baseline; `StandardScaler` plus ridge alpha 10; small boosting with 100 iterations, depth 3, minimum leaf 40, L2 1, no early stopping, random seed 17.
- Fit uses inverse-market sample weights. Original selection minimizes equal-market validation MSE, not net profit.
- Original split is chronological **60/20/20 by UTC market days**, whole contracts grouped, with a 15-minute boundary purge. This is not a random split and percentages need not equal row counts.

First run: `artifacts/resale_minute_runs/20261202T040212979026Z/`.

| Partition | Rows | Markets |
|---|---:|---:|
| Training | 6,604 | 303 |
| Validation | 3,902 | 188 |
| Historical test | 1,476 | 73 |

Original test had 110 missing-label outcome rows. Selection chose unchanged bid, so the selected policy entered zero trades and earned $0. This is abstention, not profitability and not proof that every individual candidate's test P&L is zero.

| Candidate | Validation MSE | Test MSE | Test equal-market MAE, cents |
|---|---:|---:|---:|
| Unchanged bid | .0202609258 | .0220029606 | 9.68587 |
| Ridge | .0202713321 | .0220809708 | 9.70113 |
| Small boosting | .0204862555 | .0225595133 | 9.77157 |

Ridge's validation MAE improved slightly while its MSE worsened; selection explicitly used MSE. The unchanged-bid baseline was not a learned alpha model. Original `model.joblib` stores only the selected model (None for unchanged bid), while later enrichment saves all fitted candidates.

## 9. Diagnostics and research findings

`btc15/resale_diagnostics.py` reproduces the two fixed fits at the frozen cutoff, checks reproduction of original MSE, profiles errors and existing feed availability, and saves `diagnostics.json` inside the first run directory. It does not publish a model or change training policy.

Measured findings:

- Typical predicted absolute changes in the test set were approximately 0.72 cents for ridge and 1.23 cents for boosting. Most did not clear round-trip costs and the extra safety margin.
- Baseline test MAE was 17.10 cents with <=3 minutes left, versus 8.81 cents with >5 minutes left. The largest 10% of changes contributed about 65.5% of squared error.
- Original boosting's validation completed-trade P&L was +101.658 across 23 trades, despite worse global price MSE. Original test completed 3 trades for -13.92 and had 8 missing exits. This revealed that price accuracy and trading performance differ, but did not prove profitable generalization.
- All eight of those missing exits had no quote records in the permitted exit window, rather than an observed sell fill. Do not assume their P&L, or treat absence as evidence the model was right/wrong.
- In probes of 100 decisions per partition, fresh BRTI was available in 91/100 training and 100/100 validation/test cases. Coinbase microstructure was available in all sampled cases; full 60-second trade flow was 100/100, 99/100, 100/100.
- Full 60-second queue coverage was 0/100 training, 37/100 validation, 75/100 test. Queue features were excluded from the next model because this shift would make a fair training comparison unreliable. These are sampled coverage measurements, not a complete census.

Research was requested before changing models. Primary sources consulted:

- Cont, Kukanov & Stoikov, https://arxiv.org/abs/1011.6402 : order-flow imbalance and short-interval price impact. Contemporaneous explanatory power is not automatically profitable prediction.
- Gould & Bonart, https://arxiv.org/abs/1512.03492 : queue imbalance predicts the next mid-price move in their equity sample.
- Kolm, Turiel & Westray, https://doi.org/10.1111/mafi.12413 : stationary flow inputs and effective horizons around two price changes in Nasdaq data.
- Jha et al., https://arxiv.org/abs/2010.01241 : Coinbase BTC forecasting at a two-second horizon; this does not establish a one-minute contract resale edge after approval delay/costs.
- Kalshi settlement mechanics, https://help.kalshi.com/en/articles/13823838-crypto-markets : CF benchmark index and final-minute averaging; individual contract rules control.
- Bailey et al., https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf : strategy-selection/backtest overfitting. Repeatedly consulting the same test period makes it development data.
- Robinhood costs, https://robinhood.com/us/en/support/articles/robinhood-event-contracts/ : Gold commission formula and fees on opening and closing.

Resulting design decision: compare the same small models on a shared input-available cohort, add observed BTC/index/trade-flow information, respect receipt timestamps, test slower execution, and judge cost-aware performance without ignoring missing exits. No broad hyperparameter search, neural-network buildout, news-feature expansion, or threshold optimization was authorized/performed for this iteration.

## 10. Matched feature-enrichment experiment

Code: `btc15/resale_enrichment.py`; tests: `tests/test_resale_enrichment.py`.
Run: `artifacts/resale_enrichment_runs/20261202T041559218214Z/`.

Models and rules remain fixed. Price-only and enriched variants share the same causal-input cohort. Enrichment adds 22 features (40 total): BRTI distance in basis points and volatility units, averaging-aware Gaussian probability/gap, completed-price volatility input, BRTI/Coinbase basis, depth, microprice, spread, and 10/30/60-second index returns, coverage indicators, trade pressure and Coinbase returns. Directional quantities reverse sign for NO. Queue features are excluded.

`ContextReader` only uses feed event timestamps at/before the relevant time and receipt/availability timestamps no later than the decision. Forecast metadata must already exist at the decision, contain the target, and match the feature schema. The Gaussian probability is a feature, not an assertion that prices are fair or BTC returns are Gaussian. It uses `average_moments` to account for final-minute averaging.

Input availability removed 288 decision contexts for missing fresh BRTI/microstructure and 29 for incomplete trade flow. The matched cohort changes which market days appear. Reapplying the fixed day-based 60/20/20 split therefore changed training/validation composition versus the original run; do not attribute differences between the original run and this run solely to features. Within this run the variants are paired fairly.

| Partition | Outcome rows | Markets | Missing-label rows retained |
|---|---:|---:|---:|
| Training | 8,528 | 373 | 514 |
| Validation | 2,058 | 92 | 144 |
| Historical test | 1,458 | 73 | 110 |

Training excludes unknown targets for fitting. Validation/test retain missing outcomes for policy accounting and loss/payout bounds. `chronological_parts(..., keep_missing=True)` was added for this experiment; the old trainer default remains unchanged. `build_samples(..., entry_delay=15)` was also added; default stays five seconds. Models fitted for five-second entries are reused without refitting for the fifteen-second stress.

Validation selection screen requires >=20 entry markets, >=2 validation days, positive worst-missing net at both delays, and nonnegative worst-missing net each validation day. **The actual enriched validation period contains only November 30 UTC, one day**, so the two-day floor is not met by any candidate, independently of its P&L. The floor is a minimum screen, not a statistically sufficient proof. Selected fallback remained unchanged bid. No model was promoted.

Completed-trade P&L below excludes unknown exits; the reports separately give bounds:

| Model | Validation 5s: completed / missing / net | Validation 15s: completed / missing / net | Historical test 5s: completed / missing / net | Historical test 15s: completed / missing / net |
|---|---|---|---|---|
| Price-only boosting | 7 / 22 / +21.863 | 5 / 23 / +16.650 | 9 / 13 / +86.683 | 6 / 14 / +216.398 |
| BTC+flow boosting | 5 / 15 / -10.464 | 4 / 17 / -26.390 | 2 / 11 / +126.182 | 3 / 11 / +207.528 |

Both ridge variants had zero completed validation trades and one missing-exit entry, and zero test trades. Unchanged bid never qualifies for a profitable purchase after costs.

At five seconds, enriched validation's missing-stake-loss bound was -160.254; price-only's was -197.617. Enriched historical test's analogous bound was +16.732, but this is previously inspected historical data dominated by one win and is not prospective validation. Enriched validation forecast error worsened versus price-only; historical-test boosting MSE improved slightly (.022536 versus .022658), while both remained worse than unchanged bid (.022098) on that cohort. Do not summarize these mixed results as a consistent improvement.

Saved `models.joblib` holds all fixed fits and `feature_names_by_model`: price models need 18 inputs; enriched models need 40. Do not feed the full 40-vector to price-only models.

## 11. User correction: filter the reserved test to complete pairs

The user objected to dwelling on missing exits and explicitly directed us to filter the existing reserved test data to observations with both entry and exit quotes. They initially mentioned 70/15/15, then clarified that the exact split ratio was not the point: use the existing reserved test portion. An attempted split-change patch failed before applying and was abandoned. **No 70/15/15 change was made. No model was retrained in response to this correction.**

Code: `btc15/resale_complete_test.py`.
Output: `artifacts/resale_enrichment_runs/20261202T041559218214Z/complete_quote_test.json`.

This script loads saved estimators, reconstructs the original reserved test time bounds, restricts input receipt times, and filters records with a recorded exit. It checks cohort size and reproduces the previously saved forecast errors before replaying identical trading rules. No selection by winning direction or profit is used.

- Original reserved test: 1,476 outcome rows, 73 markets.
- Shared causal-context cohort: 1,458 rows.
- Exclude 110 missing-exit outcome rows.
- Final matched test: **1,348 outcome rows = 674 minute observations across 73 contracts**.

| Saved model | Executed trades | Winners | Gross | Fees | Net after fees, slippage and rounding |
|---|---:|---:|---:|---:|---:|
| Price-only boosting | 9 | 2 | 125.084 | 22.610 | **+86.683** |
| BTC+flow boosting | 2 | 1 | 141.444 | 9.110 | **+126.182** |
| Both ridge variants; unchanged bid | 0 | 0 | 0 | 0 | 0 |

The same largest winning trade made **136.73** in both boosting variants. Price-only's other trades lost **50.05**; enriched's other trade lost **10.55**. Net values are not gross minus fees alone: adverse slippage and order rounding also apply.

These are positive matched-subset results. They are conditional on complete quote records; future recording availability is not a deployable entry filter. They do not retroactively change validation model selection or prove reliability. Respect the user's requested subset analysis and report its numbers plainly rather than refusing it because other records lack exits.

## 12. Latest completed analysis: why only two trades?

The user asked what blocked the other 672 decisions. Instrumentation was added to `resale_train.resale_policy`; it returns a `funnel` alongside existing summary/trades, without changing eligibility. `resale_complete_test.py` saves these counters. Eleven existing trainer/enrichment checks passed after instrumentation; the prior combined suite had fourteen passing tests.

Enriched boosting's mutually exclusive outcomes across the **674 matched minute decisions**:

| Outcome | Count |
|---|---:|
| No predicted positive profit after estimated fees/slippage | **662** |
| Positive expected profit, but below the fixed 2-cent/contract margin | **6** |
| Passed initial margin, but failed delayed profit recheck | **4** |
| Entered | **2** |

Additional overlapping diagnostic counts: 302 decisions had a predicted gross bid-above-ask resale gain; only 12 had any predicted positive net gain after costs; 6 cleared the 2-cent margin initially. Thus dropping the safety buffer could add at most six initial candidates here, not hundreds, and still needs a delayed recheck. Price/spread limits were not the primary blocker in this sample. This resale policy does not impose the settlement model's 80% confidence or 90-cent ask cap.

Price-only boosting funnel for comparison: 674 decisions; 655 blocked by nonpositive expected net, 6 by sub-2-cent margin, 3 by delayed profit recheck, 1 while a position remained open, and 9 entered. It had 362 predicted gross gains, 18 net-positive initial candidates and 12 passing the initial margin.

Current recheck updates the delayed ask/spread and sizes/costs, but **retains the prediction made at the earlier decision**. It does not recompute the resale forecast with entry-time BRTI/book features. This is a concrete potential next experiment, not a demonstrated defect that can be fixed by buying anyway.

## 13. Trading-cost and evaluation details that must remain explicit

- Main resale runs use a $10 budget including entry fees, whole contracts, one position at a time within a market. They may reenter that contract later after a completed exit; this differs from the settlement trial's once-per-market entry rule.
- Current entry decision chooses at most one outcome with at least **2 cents predicted net profit per contract**, after modeled costs; spread <=5 cents. It repeats the net-margin/price check at delayed entry using the earlier prediction.
- Primary delay five seconds; a fresh quote must arrive in the next ten seconds and within the original minute. Exit is the first qualifying bid 60–75 seconds after entry, before contract close. Quote freshness is five seconds. Both sides' quotes must satisfy the existing validation rules.
- Gold commission uses `min(ceil_to_cent(.05 * price * (1-price) * quantity), .01 * quantity)` per order, plus the assumed exchange upper bound of `.01 * quantity` per leg. Source is Robinhood's published schedule linked above. Actual exchange/account order-review fees may differ.
- Stress uses one cent adverse slippage on entry and exit, in addition to bid/ask crossing. Bid/ask spread is already embedded in buying at ask/selling at bid; do not subtract it again as a separate fee.
- Missing exits remain open until close in the full replay, preventing additional positions in that contract; stake-loss/payout bounds are reported. Complete-pair analysis deliberately evaluates a filtered subset instead.
- Trades and minute observations within the same contract are correlated. Report distinct contracts and days, not thousands of rows as independent trials.
- Reusing historical data is allowed for development. It does not turn inspected historical test data into a fresh final holdout.

## 14. Next steps: proposed, not executed

1. Refresh the resale prediction at delayed entry using only data actually available then. Adjust training/target timing consistently rather than accidentally forecasting an extra five seconds or injecting future information. Compare against frozen-prediction rechecks on validation first.
2. One predeclared validation comparison of 1-cent versus 2-cent expected net margin. Do not optimize many thresholds on the now-inspected historical test. Report added trades, net costs, concentration in the large winner, and missing exits; don't count more trades as improvement by itself.
3. Investigate quote-recording coverage without inventing prices. Existing raw logs/other retained snapshots might establish additional genuine pairs, but BTC candles cannot reconstruct exact contract resale bids. Do not relax timestamp/freshness rules simply to manufacture completed trades.
4. The validation-day sample floor currently cannot be met on its one-day validation partition. A future development protocol must address this explicitly; do not silently remove the floor or call the fallback proof all models are unprofitable.
5. If an approach survives development, freeze its complete recipe and evaluate on subsequently collected data in a separate prospective resale study. Keep the existing settlement trial and review schedule independent.

No 1-cent margin, new entry-time predictor, two-minute exit target, giant architecture, or live resale execution has been implemented. Do not imply otherwise.

## 15. File inventory and commands

Relevant code/tests:

- `btc15/resale_check.py`, `tests/test_resale_check.py`: original fixed-rule resale screen.
- `btc15/resale_train.py`, `tests/test_resale_train.py`: dedicated residual-bid trainer, shared policy, sample construction, chronological partitions, latest blocker funnel.
- `btc15/resale_diagnostics.py`: reproducible error profiles and causal feed-coverage probes.
- `btc15/resale_enrichment.py`, `tests/test_resale_enrichment.py`: paired enriched comparison, receipt-time context, delay stress, validation screening.
- `btc15/resale_complete_test.py`: saved-model evaluation on complete pairs in the existing reserved test period; no training.
- `RESALE_MODEL.md`: user-facing run instructions and protocol summary.
- `btc15/quote_audit.py`, `btc15/fees.py`, `btc15/settlement_research.py`: recorded followups, cost arithmetic, averaging-aware moments.
- `btc15/dashboard.py`, `btc15/wallet_ui.py`, `btc15/polymarket_wallet_scan.py`: app and separate wallet work.
- `README.md`, `PROFITABILITY_REVIEW.md`, `RETRAINING_RESEARCH.md`, `INDEX_QUEUE.md`, `ENTRY_DEVELOPMENT.md`, `FEED_SETUP.md`: older project context; read targeted sections as necessary.

Run from the workspace in PowerShell. These are manual offline commands, not scheduled jobs:

```powershell
# Existing saved-model matched test and latest blocker funnel; no fit:
.\.venv\Scripts\python.exe -B -m btc15.resale_complete_test

# Reproduce the paired feature experiment at its fixed original cutoff:
.\.venv\Scripts\python.exe -B -m btc15.resale_enrichment

# Reproduce original error diagnostics (refits the two original fixed models):
.\.venv\Scripts\python.exe -B -m btc15.resale_diagnostics artifacts/resale_minute_runs/20261202T040212979026Z

# New training on available retained data; creates a NEW separate run:
.\.venv\Scripts\python.exe -B -m btc15.resale_train

# Focused checks:
.\.venv\Scripts\python.exe -B -m unittest tests.test_resale_train tests.test_resale_enrichment tests.test_resale_check -q
```

Important artifact roots:

1. `data/reports/resale-60s-2026-12-01/report.json` — existing settlement forecasts used for resale.
2. `artifacts/resale_minute_runs/20261202T040212979026Z/report.json`, `model.joblib`, `test_trades.json`, `diagnostics.json` — first dedicated fit and subsequent diagnostics.
3. `artifacts/resale_enrichment_runs/20261202T041559218214Z/report.json`, `models.joblib`, `complete_quote_test.json` — paired fits, saved estimators, complete-price results and most recent blocker counts.
4. `artifacts/uncertainty_trial.json`, `artifacts/uncertainty/status.json`, `artifacts/index_queue_trial.json`, `artifacts/index_queue/status.json` — separate running settlement studies. `data/uncertainty_trials.sqlite3` and `data/index_queue_trials.sqlite3` store their receipts.

Read small JSON summaries rather than printing entire reports with all trade receipts. Outputs of future reruns are new timestamped directories, while complete-test/diagnostic scripts update their named diagnostic JSON in the referenced run. Source retention can eventually prevent exact reconstruction, so the scripts check reproducibility and should fail rather than silently use different data.

## 16. Communication lessons for the next agent

- The user asked for trading profitability, and an earlier restart-fix detour was unwanted. Keep the requested scope clear.
- When the user asks for a complete-price subset, perform and report that analysis. Explain its conditional interpretation briefly rather than substituting another analysis.
- The 674 figure is minute decisions, not 674 actual trades, and not 674 unique contracts. Correct subset performance is +86.68 for price-only boosting and +126.18 for enriched boosting, heavily concentrated in one +136.73 trade.
- Do not say 'the model never made money': selected fallback earned zero, validation was weak, but individual saved candidates did have positive matched historical-test P&L.
- Do not say the first tests were random or 70/15/15. They used chronological 60/20/20 market-day splits; the proposed split patch never applied, and the user explicitly withdrew split-change emphasis.
- Do not claim the startup installer was installed, wallet trades enter models, queue data had full historical coverage, a new margin was tested, or entry-time predictions refresh automatically.
- Use one narrow script/check per question where possible. Avoid repeated full retraining, reading huge files, broad internet searches, or launching extra agents. Keep final answers short unless the user requests a detailed artifact such as this handoff.

## 17. Later resale holding-period and net-profit experiment

The later study stopped treating a 60-second exit as the only possible horizon. Code: `btc15/resale_horizons.py`; checks: `tests/test_resale_horizons.py`. Authoritative artifact directory: `data/reports/resale-horizons-20261202T050843Z/`, especially `comparison.json`, `net_profit_report.json`, `samples.joblib`, and `net_profit_models.joblib`.

The experiment compared 30, 60, 120, and 180-second holds using the same 5-15 second entry-delay rule. An exit was the first fresh recorded quote in the horizon's following 15-second window. The common eligible cohort had to be able to finish every horizon before market close, so horizon comparisons used like-for-like observations. Missing exits were retained as conservative zero-recovery bounds rather than silently removed.

The validation partition selected 120 seconds as the least-bad fixed horizon. Test mean bounded net result per $10 observation was:

| Hold | Mean bounded net |
|---|---:|
| 30 seconds | -2.24183 |
| 60 seconds | -2.16753 |
| 120 seconds | -2.05713 |
| 180 seconds | -2.31757 |

The net-profit model used one fixed histogram gradient boosting regressor with 40 causal features. A shallow price/time tree and a constant predictor were controls. Validation had 1,651 matched rows from 92 contracts; test had 1,210 rows from 76 contracts. The test MSE was 25.7135, worse than the price/time baseline at 24.8143 but better than the constant at 28.0143.

The model's positive-profit rule made 25 test trades across 22 contracts: 8 winners and **-$32.641 net**. Adding the predeclared two-cent buffer made 16 trades across 15 contracts: 5 winners and **-$10.713 net**. Abstaining made $0 and was superior. The unbuffered trade decomposition was:

- 11 trades where the later bid fell below the entry ask: -$38.05 net.
- 6 trades where the contract rose but not enough to cover costs: -$1.424 net.
- 8 profitable trades: +$6.833 net.
- Gross result before fees and slippage was already -$18.562; modeled cost drag added $14.079.

All 11 true decliners also exited below the contemporaneous entry bid, so their losses were not merely the initial bid/ask spread. No holding period or net-profit estimator demonstrated profitability.

## 18. Audit of the 11 true losing trades

Code: `btc15/resale_loss_audit.py`. Outputs in the horizon report directory: `losing_trade_audit.json` and `eleven_losing_trades.txt`.

Seven simple causal screens were evaluated using validation-only selection requirements. None met the minimum requirement of at least ten entries, positive validation net, and retention of at least 80% of winners. Important observations:

- The contract ask increased between forecast and delayed entry in 8 of 11 decliners, versus 2 of 8 winners. A no-entry-deterioration replay improved the test result materially but remained negative: 10 trades, -$2.674 instead of -$32.641. On validation it made 17 trades and lost $3.937.
- Thirty-second quote momentum removed 5 decliners and 3 winners; test net remained -$8.306.
- Thirty-second index movement removed 4 decliners and 3 winners; test net remained -$10.628.
- Trade-pressure, book-imbalance, index-probability-above-ask, and the existing profit buffer all removed too many winners or remained unprofitable.
- Predicted net profit did not separate outcomes: mean prediction was +$0.27058 for decliners, +$0.26654 for winners, and +$0.47365 for trades that rose but lost after costs.
- Nearest-neighbor training outcomes were negative for all 11 decliners, but also negative for 7 of 8 winners. That is not a usable clean filter.

The entry-time deterioration check is the clearest next feature to study, but it was **not deployed**. A correct follow-up must recompute the forecast with entry-time causal inputs and retrain the target timing consistently; it must not reuse an older prediction while pretending it was refreshed.

## 19. Separate two- and three-minute contract-direction models and UI

The user's workflow changed: they wanted a manual-action aid predicting whether the selected contract's selling bid would rise, stay flat, or fall over the next two and three minutes. This is different from predicting binary settlement and different from directly predicting net profit.

Implemented files:

- `btc15/contract_direction.py`: offline trainer.
- `btc15/direction_view.py`: read-only live inference.
- `btc15/resale_ui.py`: two user-facing horizon cards, YES/NO selector, and details view.
- `run-resale-view.bat`: separate read-only companion launcher.
- Display pointer: `artifacts/contract_direction_display.json`.
- Selected run: `artifacts/contract_direction_runs/20261202T052413Z/models.joblib`.

Training combined 11,080 local matched rows with 29,220 historical outcome rows from 1,280 BTC contracts. The historical cache is `data/external_contract_history/kalshi-14days-before-20261125.json`; three rate-limited batch gaps were recorded rather than fabricated. Local examples had 40 underlying/index/flow/contract features. Historical examples lacked equivalent context, so those fields were set to neutral values with explicit availability flags; no book or flow history was invented.

Targets used the future selling bid 120 or 180 seconds after the decision. A move larger than 0.05 cent was UP or DOWN; otherwise it was FLAT. Chronological partitions were train before November 30 UTC, validation on November 30 UTC, and test from December 1 UTC onward, with whole-contract purging. The historical-augmented model was selected over local-only using validation log loss, not the test set.

| Horizon | Test rows/contracts | Accuracy | Majority | Momentum | Log loss | Prior log loss |
|---|---:|---:|---:|---:|---:|---:|
| 2 minutes | 1,350 / 78 | 60.148% | 49.185% | 51.852% | .737978 | .765342 |
| 3 minutes | 1,200 / 78 | 60.750% | 49.333% | 52.833% | .737747 | .754812 |

Local-only accuracy was 59.26% and 58.25%, so augmentation helped modestly. However, scores of at least 80% were correct only 67.742% over 93 two-minute rows and 74.051% over 158 three-minute rows. The UI prominently warns that its displayed score is not a calibrated guarantee and not a P&L estimate.

The view is read-only. It does not submit orders, trigger alerts, or alter the settlement trial. It hides stale quotes after ten seconds, requires enough remaining time for the horizon, refreshes every five seconds, and anchors predictions to the current fresh quote. The details panel exposes all class probabilities, bid/ask, expected bid change, a rough cost-adjusted value, raw features, and report metadata. Thirty-one focused tests passed at implementation time.

## 20. Ninety-cent reversal census

Two descriptive studies measured how often a side first quoted at an ask of at least 90 cents subsequently fell by at least 10 percentage points. This is not a trading backtest, does not prove an executable short or exit, and is affected by quote-coverage gaps.

First five minutes only: `data/reports/early-90-reversals-20261202T062640Z.json`.

- Local: 58 qualifying first events; 22 later fell at least 10 points (37.9%). Ten did so within two minutes and 13 within three minutes.
- Historical: 169 qualifying events; 42 fell at least 10 points (24.9%). Seventeen did so within two minutes and 23 within three minutes.
- Only 10 of the 58 local events had coverage beginning in the first 60 seconds, and only 14 had usable coverage through the final minute. Historical minute candles can miss brief intraminute reversals.

Any time during the contract: `data/reports/all-90-reversals-20261202T062906Z.json`.

- Local: 576 first 90-cent events; 191 later fell at least 10 points (33.16%).
- Historical: 1,175 events; 202 fell at least 10 points (17.19%). One hundred fifty had no later usable quote; excluding those unknowns gives 19.71%.

The practical lesson is that a 90-cent quote is not equivalent to certainty, but the census alone offers no proven profitable reversal rule.

## 21. Gold experiments: chronology and important correction

The user asked whether the same short-horizon approach might work better for gold. Three distinct experiments followed. They must not be conflated.

### 21.1 Gold contract-only comparison

Code: `btc15/gold_compare.py`; checks: `tests/test_gold_compare.py`. Cache: `data/external_contract_history/gold-btc-matched-14days.json`. Report: `data/reports/gold-btc-comparison-20261202T065039Z/report.json`.

This first study used 14 shared contract OHLCV/open-interest features for gold and matched BTC contracts. It did **not** use underlying gold movement, so it was only a contract-market comparison, not the properly specified gold model the user ultimately requested. It covered 813 exact-close-time matched markets from 876 gold markets; five failed request batches were recorded.

At the fixed 80% UP-score policy with $10 entries and stated costs:

| Instrument/horizon | Accuracy | Trades | Winners | Net |
|---|---:|---:|---:|---:|
| Gold 2m | 64.301% | 89 | 20 | -$33.345 |
| Gold 3m | 65.254% | 84 | 23 | -$31.499 |
| BTC 2m control | 61.511% | 65 | 13 | -$25.649 |
| BTC 3m control | 62.057% | 73 | 8 | -$34.464 |

Gold direction accuracy was higher, but P&L was negative. High median entry asks, fees, spread, slippage, and asymmetric payout meant accuracy alone was not enough.

### 21.2 Underlying-gold-only movement model

Code: `btc15/gold_movement.py`; checks: `tests/test_gold_movement.py`. Raw cache: `data/external_gold/GC-minute-1796169600.json`. Artifact: `artifacts/gold_movement_runs/20261202T065425Z/`.

This second study used 25,261 public one-minute `GC=F` COMEX continuous/front-month futures bars from Yahoo across the latest 28 completed UTC days. It required 181 consecutive completed minutes and did not fill session gaps. It trained on returns, volatility, ranges, candle shape, volume, and time-of-day to predict actual futures direction over two or three minutes. It did **not** use contract quotes and therefore also did not answer the combined trading question.

On the four-day chronological test:

| Horizon | Rows | Accuracy | Majority | Momentum | Log loss | Prior log loss |
|---|---:|---:|---:|---:|---:|---:|
| 2m | 2,218 | 47.069% | 49.324% | 47.385% | .803420 | .781448 |
| 3m | 2,214 | 50.226% | 49.277% | 48.464% | .787343 | .774630 |

It produced no 80% scores and did not beat simple controls. It was never deployed.

### 21.3 Corrected combined gold-underlying plus contract model

This is the experiment that directly answers the later user request. Code: `btc15/gold_combined.py`; checks: `tests/test_gold_combined.py`. Report and isolated estimators: `data/reports/gold-combined-20261202T070837Z/report.json` and `research_models.joblib` in that directory.

The combined model used the contract features plus causal futures movement, volatility, movement since the contract opened, remaining time, a normalized return-distance proxy, a Gaussian zero-drift proxy settlement probability, and the proxy's gap from the current contract midpoint. There were 39 inputs: 14 contract, 20 underlying-gold, and 5 interaction features.

Only futures bars available through decision time minus 60 seconds were used. Missing or nonconsecutive gold history was excluded, never interpolated. The combined and contract-only baseline were fit on the exact same observations. Models, partitions, and hyperparameters were fixed; test performance was not used to choose them. Contract weighting was equalized. The test contained 68 contracts at each horizon.

The underlying is `GC=F`, **not spot gold and not the exact Pyth settlement index**. Raw futures levels were not compared directly with a Pyth strike. Instead, the experiment anchored movement to the futures price at contract open, because basis differences make raw-level comparison invalid. This reduces, but does not eliminate, settlement-feed mismatch.

Primary fixed policy: UP score at least 80%, $10 independent whole-contract budget, spread at most 5 cents, Gold commission, one-cent-per-contract-per-leg exchange upper bound, and one cent adverse slippage per leg. Missing or uneconomical exits received a conservative zero-recovery bound. Same-close entry is still an optimistic candle proxy rather than proof of an executable fill.

| Horizon/model | Test accuracy | Trades | Distinct contracts | Winners | Net after costs |
|---|---:|---:|---:|---:|---:|
| 2m contract-only | 61.302% | 52 | 42 | 8 | -$27.262 |
| 2m combined | 60.074% | 37 | 29 | 1 | -$12.294 |
| 3m contract-only | 61.997% | 35 | 32 | 6 | -$24.226 |
| 3m combined | 60.456% | 35 | 29 | 12 | -$22.289 |

The combined inputs reduced the losses relative to the like-for-like contract-only baseline, but also reduced direction accuracy and did not produce profitability. Results at a 50% threshold and in the 60-second delayed-entry stress were also negative. Thus the corrected conclusion is: **adding actual gold-futures movement and contract data together did not beat abstention or establish an advantage over the baseline.** It is research-only and was not promoted.

Thirteen relevant gold tests passed. They specifically checked that no future gold bar leaked into a prediction, that NO-side signed features correctly invert directional quantities while leaving volatility unchanged, and that missing gold data is not interpolated.

## 22. BTC model clarification

The original BTC settlement system was **not** trained only on BTC15 contract charts. Its feature and training code uses Coinbase BTC candles at multiple horizons, secondary exchange prices, target-relative movement, volatility, and broader context. Newer resale/direction work additionally uses contract quotes and, when causally available, index and market-microstructure context. Do not repeat the mistaken claim that BTC's underlying model was merely a model of prediction-market candle charts.

Relevant source locations include `btc15/features.py`, `btc15/model.py`, and the cached-training path in `btc15/cli.py`. The corrected gold combined model follows the same conceptual requirement: underlying asset context and contract-market state belong together when the target is future contract value.

## 23. Running BTC settlement trial and isolation guarantees

The latest verification after the combined-gold experiment observed the collector process at PID 16248, with `artifacts/uncertainty/status.json` recently updated and state "Collecting matched index/volatility forecasts and later quotes." Process IDs are ephemeral; freshness of the status file and database receipts is the meaningful health check.

The BTC trial remained configured with `paper_entries_enabled=false` and `trade_alerts_enabled=false`. Gold research did not restart the collector, did not change the dashboard's active models, and did not alter these protected files:

- `config.json`
- `artifacts/uncertainty_trial.json`
- `artifacts/uncertainty/model.json`
- `artifacts/index_queue/model.json`

Their SHA-256 values matched the saved protection record in `data/reports/resale-horizons-20261202T050843Z/net_profit_report.json` throughout the later work. Gold estimators live only in their timestamped research directories. The settlement trial's scheduled development review was December 2 at 8:30 PM Pacific and its evaluation end was December 7 at 8:30 PM Pacific; anyone resuming after those dates must inspect current status rather than assuming the trial is still active.

## 24. Current overall verdict and recommended next move

No completed study has shown a reliable profitable strategy after modeled fees, spread, slippage, timing, missing-quote treatment, and chronological testing. Direction accuracy near 60-65% can still lose money when contracts are already expensive. The corrected combined gold model is less unprofitable than its same-row baseline at the fixed 80% rule, but that is not enough to justify deployment.

The disciplined next move is not another broad threshold search on the already inspected test sets. If work continues:

1. Preserve all current artifacts as inspected development evidence.
2. Specify one candidate recipe before seeing new outcomes. The most defensible candidate feature is an entry-time refreshed forecast plus a no-entry-deterioration rule, because that was the clearest causal failure signature; it still needs new validation.
3. Collect a fresh prospective block with exact decision, receipt, quote, depth/size if available, intended order time, and later executable bid. Do not infer fills from candle highs or closes.
4. Evaluate calibration, accuracy, net P&L, drawdown, abstention, coverage, and concentration by distinct contract and day. Compare to abstention and simple price/time/momentum controls.
5. Require positive net performance across more than one regime and without dependence on a single winner before any paper-trading promotion. Funded autonomous trading is not justified by the current evidence.

Keep communication concise and calculations scripted. Never expose API keys, Telegram tokens, private keys, or local credential files in the handoff or terminal output.
