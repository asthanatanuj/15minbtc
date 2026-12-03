# Short-forecast and settlement-index experiment

The background collector joins the actual live one-minute model forecast to a
subsequent 15-minute input snapshot. It records the short-model ID, publication
time, current-minute target horizon, probability and residual versus the
price/volatility benchmark. Reconstructed one-minute rows, future forecasts,
finished-minute forecasts and forecasts older than 15 seconds are excluded.
The short probability is an input; it is never substituted for the probability
of a different 15-minute outcome.

The existing fast input vector already includes real BRTI distance, trailing
average distance and missing-feed flags. Once Kalshi data access is configured,
new observations can enter this dataset automatically. No Coinbase quote or
Robinhood chart is labeled as the settlement index. Kalshi credentials are now
configured locally and live BRTI reception was verified on November 25.
For reconnection, follow FEED_SETUP.md, save credentials locally, and run
`python -m btc15.brti --check`. Creating/entitling the key needs the account
holder; do not paste a private key into chat.

## Spike and reversal monitoring

The helper also records symmetric up/down diagnostics in `spike_observations`
and `artifacts/transfer/spike_watch.json`. It watches impulses of at least three
volatility units, a subsequent ten-second giveback of at least half the prior
50-second impulse, opposing order-book/trade-flow pressure, and whether fresh
BRTI agrees with Coinbase about the target side. These are diagnostic flags,
not claims of manipulation or automatically profitable countertrades. View
`diagnostic_spike_watch` in the app's Data & learning report; check the age.

A separate 90-day candle study is saved in
`data/reports/spike-patterns-2026-11-25.json`. Its predeclared definition is a
completed one-minute move of at least three preceding-hour standard deviations
and ten basis points, with continuous data and a five-minute event cooldown.
Among 1,155 events, 55.0% touched a half-spike retracement within five minutes;
10.3% had fully retraced at the five-minute close. These are different outcomes,
use Coinbase candles, and do not establish a contract-trading edge or a fraud
cause. Live sub-minute diagnostics are a separate hypothesis. Existing trading
weights and entry rules are preserved while these patterns are evaluated.

After 500 distinct officially settled 15-minute contracts, two frozen models
can be trained on identical chronological splits: one with the existing inputs
and one also using the short forecast. They retain separate calibration,
one-hour purges, one total fitting weight per contract, and a zero-correction
option. Both the original minute model and the same-data control must be
compared with the augmented model prospectively. The existing seven-day,
100-early-signal, accuracy, Brier-score, coverage and cheaper-entry checks apply.
There is no automatic activation or forced 80% probability.

Quotes must arrive after the augmented forecast's actual publication, within
ten seconds, and be fresh. A quote after the source forecast but before the
augmented forecast cannot manufacture an early-price advantage. Official
outcomes remain the labels. Files are `data/transfer.sqlite3` and
`artifacts/transfer/status.json`. Run `python -m btc15.transfer` for status.

The helper is running alongside the current app to avoid another restart.
Future app starts include it automatically. A shared process lock prevents a
duplicate collector. It waits when app inputs stop, polls every five seconds,
and evaluates progress once a minute. No broker calls are made by this helper.
No large historical retraining is run while the dataset is too small.

Robinhood Gold tick-chart visibility has not supplied a verified downloadable
tick API or BRTI entitlement. The app already records raw Coinbase trades with
event/receipt timestamps, size and taker side. Those provide tick detail for
the current depth/flow features without extracting prices from chart images.

Official references: https://docs.kalshi.com/cfbenchmarks/rest-passthrough and
https://docs.kalshi.com/websockets/cfbenchmarks-value.
