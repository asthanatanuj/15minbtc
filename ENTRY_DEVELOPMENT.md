# Work completed before the fixed trial review — November 29, 2026

December 13 is the end of one frozen forward comparison, not a waiting period
for research or bug fixes. We can run bounded development experiments now and
inspect new data tomorrow. A shorter development check does not establish a
profitable model or silently shorten the independent comparison.

## New immediate experiments

The read-only `btc15.execution_research` tool replays issued minute probabilities
and actual recorded Robinhood quotes. It does not change the account, weights,
configuration, trial registry or buy notifications. It predeclared four policies
and four delays, reporting every cell instead of deploying a lucky winner.

Policies compare the existing positive-value rule across all 15 minutes or the
last five, then add a five-percentage-point model-error margin in the last five
or three. The margin is a sensitivity assumption, not a measured confidence
bound or a new calibrated probability. All keep the 80% confidence threshold,
ask below 90c, maximum 5c spread, at least 3c value after costs, whole contracts
and the saved $10 hypothetical budget.

Costs use Gold commission rounded per order, a conservative 1c exchange fee and
recorded slippage. Selection uses only information then available. A delayed
entry requires a new source/receipt quote after the delay, rechecks the first
fresh quote, and abandons that minute if it fails. It never searches later
favorable prices after rejection. The app's 20-second minute-entry deadline
still applies. Unknown settlements never become losses or wins.
[Published fee schedule](https://robinhood.com/us/en/support/articles/robinhood-event-contracts/)

There were **425 settled contracts with both forecasts and recorded quotes**.
These span different historical model versions and only six settlement days.

| Policy, five-second entry delay | Filled hypothetical trades | Net | Net with another 1c/contract cost |
| --- | ---: | ---: | ---: |
| Existing value rule, all minutes | 31 | -$45.88 | -$49.73 |
| Existing value rule, last five minutes | 18 | -$28.45 | -$30.71 |
| Five-point model-error margin, last five minutes | 9 | -$21.69 | -$22.89 |
| Five-point model-error margin, last three minutes | 7 | -$29.45 | -$30.53 |

The lower dollar loss from some filters largely reflects fewer trades. The
five-minute margin policy's return on stakes was worse, not evidence of a fix.
All cells with fills, including the optimistic zero-delay diagnostics, lost.
The no-trade control earns zero. These are independent fixed-stake hypothetical
replays, not additional transactions in the account.

In the optimistic zero-delay all-minute replay, 133 trades averaged **88.37%
confidence but won 74.44%**. That is a problem specifically in the signals selected
as underpriced by older models. It does not imply all current frozen-model
forecasts have that reliability. Larger disagreements can select model errors;
raising confidence or demanding a larger model-estimated edge is not a cure.

Ten- and fifteen-second delays produced no fills within the existing deadline.
All-minute zero-delay intents arrived a median 12.28 seconds after the cutoff;
the predictions themselves were created at a median 6.75 seconds. This leaves
little room for a notification/approval plus a new source quote. The result
reflects the app's entry-window and recorded quote availability; it does not
prove that a statistical advantage disappears in exactly ten seconds.
Relaxing that deadline to create more fills is a separate hypothesis, not a fix
supported by this study. Real displayed depth and achieved fills are still unknown.

Results: `data/reports/entry-development-2026-11-29/report.html`, with full JSON,
entry receipts and the declared plan alongside it.

## A small probability correction, tested today

A second study tested four fixed log-odds pools:

```
logit(p) = w * logit(issued model) + (1-w) * logit(RH YES midpoint)
w in {0, 0.25, 0.5, 1}
```

One weight was selected by equal-contract Brier on 175 earlier contracts. A full
27-hour gap precedes the later cohort's first decision. The later comparison
contains 142 contracts / 1,582 minute forecasts. It has been used in earlier
project research, so it is not an untouched test.

| Later comparison | Equal-contract Brier, lower is better |
| --- | ---: |
| Market midpoint alone, w=0 | 0.136274 |
| 25% model log odds, w=0.25 | 0.137164 |
| 50% model log odds, w=0.5 | 0.138677 |
| Issued model alone, w=1 | 0.144457 |

The earlier selection picked **w=0: market midpoint alone**. It also scored best
on the later dates, but found zero qualifying after-cost entries. This is a
better probability benchmark, not a profitable trading model. The selected
research artifact is saved with `research_only: true` and `release_eligible: false`.
Transfer from this historical model-version mix to the current frozen model is
unvalidated. No replacement weights were deployed.

Results: `data/reports/entry-development-2026-11-29/quote-calibration/report.html`.

## What changes now, and what can happen sooner

- **Trials now includes a market-midpoint probability benchmark**, derived from
  the baseline's immutable saved quote cohort. Missing quote fields do not
  create invented probabilities. A later quote has more recent information
  than an earlier model creation time; this comparison alone is not a lead-lag test.
- The two offline research commands can be run without waiting for the fixed
  review. New research candidates can be staged manually; they never replace
  frozen trading weights automatically.
- New BBO queue-flow data are already collecting separately. Test whether they
  add information beyond the index, volatility and market probability. Keep
  that future candidate separate from the registered model comparison.
- A 24–48-hour development check can reject broken feeds, missing quote coverage,
  stale signals, gross calibration failures or a clearly poor candidate earlier.
  A short run can also justify continuing a promising hypothesis. It does not
  guarantee profitability or supply seven days of independent evidence.
- Keep account entries and buy alerts disabled while those questions remain.
  The immediate benefit supported here is avoiding unsupported entries and
  measuring the right benchmark. There is no newly proven profitable strategy.

Reproduce the offline studies from this project directory:

```powershell
.\.venv\Scripts\python.exe -m btc15.execution_research --output data/reports/entry-development-next
.\.venv\Scripts\python.exe -m btc15.execution_research --quote-calibration --output data/reports/entry-development-next/quote-calibration
```

Each run stamps its data cutoff and preserves its own reports. Use a new output
folder to keep older results. The frozen comparison remains in its separate
database. More frequent development does not mean repeatedly optimizing that
comparison until it passes.
