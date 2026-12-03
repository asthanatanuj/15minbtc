# BTC15 retraining research — November 29, 2026

The best next step is a controlled comparison of honest probabilities and
executable prices. More training alone has not established a profitable edge.
The existing 270 settled simulated trades won 82.59% of the time and still lost
$939.26. That makes cost, entry selection, calibration and timing central to the
problem. The account history is preserved; account entries and buy alerts remain
disabled. This document distinguishes completed work from hypotheses.

## The proposed 100,000 tests / update every 500

Use large chronological datasets, but never repeatedly optimize against the same
test set. A prediction row is not an independent outcome. Fifteen minute forecasts
for one contract share one settlement; overlapping 10-second snapshots share even
more information. A one-minute spot experiment has a different label and cannot
be counted as additional independent 15-minute settlements.

A 100,000-contract study would span about 2.85 years at 96 contracts/day, before
missing data. A 100,000-row minute study can cover only about 6,667 contracts.
Both are useful, with different claims. Separate dates for fitting, calibration,
development selection and final evaluation. Keep every snapshot of a contract
together, purge feature overlap, and count uncertainty in blocks of days.

Scheduled main-model refits now wait for **500 new distinct officially finalized contracts**
since the last training watermark. Data still sync every six hours. This is a
reasonable resource/cadence choice, not a demonstrated optimal threshold. The
**Train candidate** button can force a research fit. Neither path publishes it.
Repeatedly running a test does not create more data or advance this clock.

## Completed chronological experiment

`btc15/settlement_research.py` tested a simple settlement-average probability
baseline and three calibration schedules over **7,000 contracts / 105,000 minute
forecasts**, in 14 consecutive blocks of 500 contracts. Each block's calibration
used earlier settled data, with a 27-hour purge. The models and penalty were
declared before block scoring; all four results are retained.

| Specification | Brier, lower is better | Log loss, lower is better | First ≥80% accuracy | Contracts reaching ≥80% |
| --- | ---: | ---: | ---: | ---: |
| Raw settlement-average baseline | 0.160890 | 0.478307 | 85.69% | 6,689 |
| Beta calibration fitted once | 0.161420 | 0.479695 | 86.06% | 6,641 |
| Beta recalibration on rolling 60 days, every 500 contracts | 0.161064 | 0.478594 | 86.62% | 6,616 |
| Beta recalibration on expanding history, every 500 contracts | 0.161084 | 0.478887 | 85.43% | 6,719 |

Rolling recalibration slightly improved on frozen calibration, but not on the
raw baseline's overall Brier/log loss. The 99% paired daily bootstrap range for
its Brier gain over frozen calibration was -0.000050 to +0.000756; the range
against the raw baseline was -0.000596 to +0.000296. Both include zero. These are
descriptive dependent-data uncertainty estimates, not guaranteed coverage.
First-80% accuracy is not a paired improvement: entry times and qualifying
contracts differ across rows. Aggregate averages also hide horizon differences.

This is a **recalibration study**, not a trial of refitting the entire boosted
model every 500 observations. It reused historical dates inspected in earlier
research, used Coinbase candles as a BRTI price proxy, and had no historical
executable Robinhood quotes. It cannot demonstrate profitable trades, an early
80% edge, or 100,000 independent successful tests. No resulting weights were
deployed.

Results and individual predictions:

- `data/reports/retraining-research-2026-11-29/settlement-baseline/report.json`
- `data/reports/retraining-research-2026-11-29/settlement-baseline/predictions.csv`
- `data/reports/retraining-research-2026-11-29/settlement-baseline/paired_comparison.json`

## What to fix and test, in order

### 1. Match the actual target and all information timestamps

Kalshi describes most crypto settlements using a CF Benchmarks average over the
final minute; its 15-minute markets compare the corresponding pre-close and
pre-open averages. The specific contract rules govern. A last Coinbase price is
an imperfect substitute. The entitled BRTI collector is already working here;
it is not currently blocked waiting for credentials. Preserve the actual strike,
index observations, missing-coverage flags and official binary outcomes.
[Kalshi settlement documentation](https://help.kalshi.com/en/articles/13823838-crypto-markets)

Research should use the index's distance to strike, its deviation from Coinbase
and other venues, volatility, and time remaining. During the final averaging
minute, the already observed part of that **fixed** window matters. A trailing
moving average is not interchangeable with it. Do not fabricate missing index
ticks or historical announcement timestamps. Save both venue event time and
local receipt time; a historical join must satisfy availability before decision.

As an inspectable mathematical baseline, suppose locally
`dS = μ dt + σ dW`, with τ seconds remaining and averaging length h=60 seconds.
For τ≥h, the final-average moments conditional on the current price S are:

```
E[average]   = S + μ(τ − h/2)
Var[average] = σ²(τ − 2h/3)
```

For τ<h, let I be the observed price integral from the actual settlement-window
start to now:

```
E[average]   = (I + Sτ + μτ²/2) / h
Var[average] = σ²τ³ / (3h²)
```

These are model assumptions and a mathematical derivation, not a claim that BTC
is Gaussian. They explain why time remaining and observed averaging progress
change uncertainty. The new implementation refuses partial-window calculations
without I. The historical experiment uses only minute boundaries, zero drift
and a candle-based volatility proxy. Actual sampled-index averaging, rounding
and missing-data rules need separate validation before a live index baseline.
Heavy tails, jumps and volatility changes are subsequent prespecified ablations.

### 2. Require information beyond the market's own probability

Compare the complex model to simple current-direction, settlement/volatility and
quote-midpoint baselines on identical contracts and timestamps. A useful next
model estimates a small regularized correction to market log odds:

```
logit(p) = logit(market_midpoint) + correction(index, flow, basis, time, regime)
```

That research model is already in the frozen trial. In the earlier common
84-contract comparison, the market midpoint's Brier (0.13471) beat the
market-residual candidate (0.13792), index/flow candidate (0.14901) and issued
baseline (0.15096). This small reused sample does not justify promoting any
candidate. An additional input earns its place by improving future comparable
predictions and net value, not by sounding plausible.

Do not raise forecasts to 80% or above the ask to make the screen look stronger.
For a $1 settlement and all-in cost c per contract, expected profit is `p − c`.
At p=0.80 and c=0.85, it is -$0.05 even if calibration is perfect. A visible ask is
a purchase cost, not Robinhood's independent forecast. The midpoint is also only
a reference probability, with spread, market limitations and sampling effects.

### 3. Add genuinely new information, then ablate it

| Priority | Hypothesis | Status / required evidence |
| --- | --- | --- |
| Highest | Actual BRTI basis, settlement averaging and causal coverage | Collector already active; index/flow challenger frozen for prospective scoring. |
| High | Signed trade pressure, queue changes, spreads and microprice | Existing trade/depth feeds plus new batched BBO-flow collection; no new feature promoted. |
| High | Agreement/divergence across exchanges and volatility regimes | Already available in project variants; compare with and without on the same forward cohort. |
| Medium | Return-distribution / heavy-tail and jump models instead of only classification | Future fixed comparison against the simple average baseline; do not assume every spike reverses. |
| Medium | Derivatives basis, open interest, funding and options-implied volatility/skew | Some public derivatives context already collected. Audit publication delays, missingness and incremental value before expansion. |
| Medium | Scheduled macro releases and equity/risk-market changes | Calendar/headline context exists; equities require configuration. Use true release times and availability flags outside trading hours. |
| Lower for now | Large news-language models, named candle patterns, paid liquidation heatmaps, deep learning/RL | More complexity/cost without current local evidence. Test only after target, quote and calibration failures are controlled. |

The new collector records resting-queue BBO order-flow imbalance at 10/30/60s,
raw BTC units and depth-normalized units, plus separate coverage/count fields.
This differs from signed executed volume and static book imbalance. It resets
on snapshots/gaps, rejects invalid clocks, and does not count a snapshot as flow.
Coinbase supplies 50ms batches: intermediate events and separate cancellations
versus executions cannot be reconstructed. This is explicitly **batched net BBO
flow**, not a complete order-level feed. Existing auxiliary/lead feature schemas
and frozen model weights are unchanged.
[Coinbase channel specification](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels)

The microstructure motivation comes from Cont, Kukanov and Stoikov's study of
50 U.S. stocks, which found short-horizon price changes related to BBO imbalance
and depth. It supports an experiment; it establishes neither BTC settlement
prediction accuracy nor profitable Robinhood execution.
[Paper](https://arxiv.org/abs/1011.6402)

More candles can provide history and regime context, but 1m/15m/1h/4h indicators
derived from the same feed do not create independent information. Test additional
data in groups, compare the same timestamps, and keep a missing-data control.
External Polymarket/Binance data can support microstructure research, but oracle,
venue, clock and cost differences prevent treating its P&L as Robinhood P&L.

### 4. Test the price-catching-up claim directly

An 80% outcome estimate is not evidence that a quote is about to move. Measure
whether a prediction observed at time t improves over the market probability
known at t, whether the executable ask remains favorable after a realistic
decision delay, and whether its settled P&L survives costs. Use later bids for
exit markouts, not a later midpoint. Track rejected, missing and expired signals
as well as the attractive examples.

A directly relevant 2026 preprint, OpenMarket, reports a null out-of-sample result
for a 43-feature Polymarket/Binance BTC model after costs. Its collector-clock
event study found a median 347ms quote response to large Binance moves. This is
a different venue, not a universal impossibility proof. It makes a seconds-long
phone approval delay an important constraint to test.
[OpenMarket](https://arxiv.org/abs/2607.26245)

The current trial requires an actually observed later quote after five seconds
and rechecks the model and price; an already stale historical quote cannot fill.
A future separately registered execution study should compare 5/10/20/30-second
delays and actual observed approval delays. Keep the existing trial fixed. If an
edge disappears before plausible approval, do not advertise it as tradable.
Public Robinhood depth/fills remain unknown, so even passing this screen would
not establish achievable real fills. Full queue simulation cannot fix absent
venue depth; queue-reactive research helps define what data would be needed.
[Queue-reactive model](https://arxiv.org/abs/1312.0563)

### 5. Calibrate where the strategy actually trades

Score Brier and log loss, with equal weighting by market and separate horizons.
Also score first ≥80% signals, 70–80% predictions, cost/edge bands, time-left bands,
quiet/trend/reversal regimes and index/quote coverage. Different minute forecasts
can legitimately change as information arrives; retain them all and report both
per-horizon quality and whole-contract/first-entry summaries. Do not retroactively
label every earlier probability wrong because the final outcome surprised it.

A 70% forecast winning once is not a missed profitable trade by itself. A calibrated
70% group should still lose about 30% of the time, and entry cost can exceed its
chance of winning. Conversely, 80% forecasts must occasionally lose. Diagnose
repeated errors in groups, not by fitting exceptions to individual losses.
If losses reveal a hypothesis, fit it in development data, preserve ordinary
examples, and judge it on later untouched dates. Heavily repeating only losses
can alter class balance and destroy probability calibration.

Beta calibration was tested because it can include the identity mapping. It is
not automatically better than an uncalibrated baseline; the new results show
why it must be compared. Keep calibration after fitting and before final scoring.
Partial pooling by horizon/regime is a future alternative to tiny independent
bins. Proper scoring rules reward honest probabilities, but do not substitute
for an after-cost strategy test.
[Beta calibration](https://proceedings.mlr.press/v54/kull17a.html),
[proper scoring rules](https://sites.stat.washington.edu/raftery/Research/PDF/Gneiting2007jasa.pdf)

### 6. Evaluate once, and include not trading

The current prospective registry pins baseline/retrained/index-flow/market-residual
model hashes and 15/5/3-minute entry limits. The predeclared primary is the
last-five-minute index/flow policy; the other eleven combinations are diagnostic.
The control that never trades earns zero. All trials use independent hypothetical
stakes in `data/profitability_trials.sqlite3`, separate from account cash.

The window ends at the first quarter-hour boundary at or after 14 days from
registration. New predictions/entries stop at the window boundary, and the
review waits for official labels for **every forecast contract**, including those
that never traded. The result is then frozen once in `trial_reviews`. Watching
the dashboard cannot retry a failed/insufficient window until a lucky day passes.
An extension needs a new declared study; it is not the same untouched test.

Manual review eligibility requires the fixed primary to have at least 100 settled
trades over at least seven settlement days, positive P&L with a positive daily-block
99% bootstrap lower bound, and positive P&L after another 1c/contract cost stress.
These are conservative screens with limited-sample/dependence assumptions, not
formal proof of future profit. Calibration and fill-coverage review are still
required. Sparse trades mean insufficient evidence, not permission to weaken the
threshold. There is no automatic promotion.

Repeated strategy searches create backtest overfitting. Ordinary confidence
intervals also do not justify looking every day and stopping at the first pass.
A fixed review was chosen here instead of claiming an unimplemented valid
time-uniform statistical test. The papers explain these problems, not a shortcut
to a profitable strategy.
[Backtest overfitting](https://www.davidhbailey.com/dhbpapers/backtest-prob.pdf),
[confidence sequences](https://arxiv.org/abs/1810.08240)

### 7. Add exits and sizing only after a positive edge is credible

Earlier stop research had complete paths for only 27 of 233 RH positions. A 20%
stop improved that narrow cohort but still lost money and cut seven eventual
winners. Stops therefore remain a paired prospective comparison with complete
quote coverage, delayed bid execution, fees and slippage. They are not deployed
as a cure. An economic exit compares current holding value with attainable sale
proceeds after costs; the original purchase price is a sunk cost for that choice.
Stop rules can help in some dynamics and harm in others, as the theoretical
stop-loss literature illustrates; its equity results do not validate BTC binaries.
[Kaminski and Lo](https://papers.ssrn.com/sol3/papers.cfm?abstract_id=968338)

The saved $10 budget is unchanged, but it is now about 16.5% of the remaining
$60.74 simulated cash, so it would be aggressive to resume even at that size.
Do not increase stakes to recover losses. Once an edge survives validation,
evaluate small bankroll fractions, daily limits and drawdown stress. For a
known win probability p and all-in unit cost c, the idealized Kelly wealth fraction
is `(p−c)/(1−c)`, clipped at zero; uncertain p, correlation, costs and drawdown
constraints undermine aggressive use. This formula supplies a risk benchmark,
not a recommendation to turn on Kelly sizing now.
[Kelly's original paper](https://swh.princeton.edu/~wbialek/rome/refs/kelly_56.pdf)

## Saved operational changes and limits

- Scheduled candidate fitting waits for 500 unique new finalized contracts;
  manual candidate fitting never replaces the active model.
- The prospective trial now has a fixed 14-day boundary and a one-time saved
  review, including no-trade forecast outcomes.
- Old frozen weights can keep collecting research forecasts beyond the normal
  seven-day age limit **only when account entries and buy alerts are both off**.
  Either trading flag restores the normal stale-model rejection. Future-dated
  model data are always rejected. Research forecasts are tagged with model age.
- New BBO-flow fields collect for later hypothesis testing. They do not change
  the existing model schemas, thresholds, trial weights or account history.
- Raw feed/trade retention is extended from seven to **30 days**, preserving
  multiple weeks for later feature/coverage checks. Prediction/trial receipts
  remain separate. This does not recover any data already removed by old runs.
  Disk growth remains bounded by time, with more storage required than before.
- The 105,000-forecast comparison is saved and reproducible. No new trading model
  passed a profitability release test; no trading weights were promoted.

Validation: **242 tests passed**. The desktop was restarted and visually checked
in research mode. Read-only database checks confirmed all 270 account orders and
the frozen main-model bytes match the pre-audit backup, with $60.7441 simulated
cash and no open account positions. The new BBO fields and actual BRTI samples
were observed arriving after restart. The fixed trial review is collecting and
ends December 13, 2026 at 9:30 PM Pacific, followed by official-outcome waiting.
Only two trial contracts had finalized at the initial check; that is far too
little prospective evidence to draw conclusions.

Keep the PC awake and the desk running to collect. App **Trials** opens the live
report. A larger dataset can narrow uncertainty; it cannot create missing
information, fix leakage, remove execution costs or guarantee an 80% edge before
the market responds.
