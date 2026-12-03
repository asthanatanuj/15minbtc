# One-minute spot lab and ten-second comparison

The app collects two distinct forecasting problems while it is running:

| Display | Target | Updates | Controls entries |
|---|---|---|---|
| MINUTE | Current 15-minute contract's official settlement | Every minute | Existing paper-entry rules |
| 10S EXP | The same 15-minute settlement | Every ten seconds, sampled from the existing five-second research engine | No |
| 1-MINUTE SPOT LAB | Coinbase BTC-USD midpoint at minute end versus minute start | Every ten seconds | No |

The first two columns can be compared directly: same contract, cutoff, target,
settlement and baseline model. The ten-second forecast shows its actual issuance
time, does not update an old forecast's timestamp, and disappears when it is
15 seconds old or does not match the current minute. Its probability is an
experimental estimate, not validated trading confidence. The minute model's
existing confidence threshold, $100 budget, entry safeguards and ledger remain
unchanged. A matching Robinhood ask still requires a verified contract and fresh
quote; public data does not guarantee a fill.

## What the one-minute experiment records

For a 4:00–4:01 minute, the reference is the last Coinbase midpoint observed and
available by 4:00, no more than five seconds old. The label uses the same rule at
4:01. It records both prices and their source timestamps, actual price change,
UP/DOWN/FLAT, every issued estimate, its model ID, input features and publication
time. An endpoint already observed before a prediction cannot count as that
prediction's future result. Missing endpoints stay unobserved; flat minutes are
reported separately and excluded from binary training.

With complete coverage this produces 15 distinct minute outcomes per 15-minute
window. The six ten-second updates within a minute share **one** outcome. They
receive one total fitting/evaluation weight. Adjacent minutes can still be
correlated. More observations do not mean 15 times the independent evidence for
the original contract, nor guarantee a better forecast of its settlement.

Inputs include price movement since the minute opened; fresh 10/30/60-second
returns, taker flow and trade counts; book imbalance and spread; cross-exchange
dispersion; observed volatility; and completed 1m/5m/15m/1h price context. The
existing 15-minute model retains its longer context. No Robinhood price or final
outcome is supplied as a one-minute prediction feature.

The fixed, regularized logistic model uses 60/20/20 chronological partitions
with one-hour gaps. Each ten-second stage has a separate later calibration
partition, so easy late-minute forecasts do not determine opening confidence.
At least 500 distinct labeled minutes and sufficient directional observations
in each partition are required. After an initial fit the model stays frozen;
new outcomes measure its forward performance. It cannot activate a trading
model or change the paper account.

## Initial research, November 25

Recorded historical microstructure supplied 4,341 reconstructed input snapshots
from 729 minutes: **727 observed outcomes and two missing endpoints**. None has
a backdated model probability. The initial fit uses 375 fitting minutes,
84 calibration minutes and 146 later validation minutes, with gaps excluded.

The phase-calibrated prototype has 53.1% opening accuracy on 145 observed
openings. Its mean opening confidence is 52.6%, down from 63.3% for a development
prototype that pooled calibration stages. This calibration change did not
establish improved direction accuracy. On the later minute data:

| Metric | Experimental model | Price/volatility benchmark |
|---|---:|---:|
| Brier score, lower is better | 0.18280 | 0.18013 |
| First 80% signal accuracy | 90.4% across 94 minutes | 91.6% across 95 minutes |

The model has **not beaten this simple benchmark**. High accuracy after part of
the minute has elapsed is different from predicting its direction at the
opening. The signal cohorts differ, so differences in their mean times are
not a paired lead-time measurement. These reused dates are retrospective
development evidence; live predictions start only after model publication.
The earlier pooled model and report are archived in `artifacts/spot_minute/`.

One-minute Coinbase-mid labels are not official BRTI outcomes. A useful next
test is whether forecasts of short returns, generated out of sample, improve
the existing 15-minute predictor. That transfer is **not enabled** by this
experiment. It would need its own chronological and prospective comparison.

## Inspect the data

Click the amber **1-MINUTE SPOT LAB** row in the app for a report. Files:

- `data/spot_minute.sqlite3`: `spot_windows` holds reference/terminal prices and
  labels; `spot_predictions` holds timestamped observations and forecasts.
- `artifacts/spot_minute/model.json`: frozen research weights and retrospective
  results; `status.json` holds live counts and forward scores.
- `artifacts/spot_minute/initial_report.json`: preserved initial report;
  `report.json` is the latest command-line report.

Run `python -m btc15.spot_research --report` to inspect scores. On a fresh copy,
`--backfill --train --report` reconstructs available input history and fits an
initial model if none exists. It preserves existing live predictions and an
existing frozen model. Backfill only uses observed availability timestamps and
marks rows `reconstructed`; it never turns reconstruction into prospective
evidence. Collection uses the already connected public feeds and no extra
broker permissions.

Method references: [time-series evaluation](https://scikit-learn.org/stable/modules/cross_validation.html#cross-validation-of-time-series-data),
[probability calibration](https://scikit-learn.org/stable/modules/calibration.html),
[Coinbase market-data channels](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels),
and [Kalshi settlement sources](https://help.kalshi.com/en/articles/13823838-crypto-markets).
