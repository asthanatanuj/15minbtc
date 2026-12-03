# Data feeds and feedback learning

The app collects public research data automatically while it is running. Check
**Data & learning** to see which sources are collecting, unavailable, or waiting
for credentials. It continues collecting while paper entries are paused.

## Included public feeds

- **Coinbase:** live `level2_batch`, `matches`, and heartbeat WebSocket channels.
  The app reconstructs depth, saves trade ticks, and records a depth/flow summary
  about once per second. Features cover the preceding 10, 30 and 60 seconds.
  A maker-side `sell` trade is counted as aggressive buying. Trade-ID gaps and
  reconnects reset coverage; an unobserved period is not recorded as zero activity.
- **Bitstamp, Bitfinex and Kraken:** timestamped public quote/depth observations.
  Four-venue agreement and price dispersion are recorded when all are fresh.
  Coinbase/Bitstamp/Bitfinex minute history is used in the main research model.
- **Federal Reserve and CoinDesk RSS:** publication time, first-observed time,
  headline and URL. Features count recent headlines and topics. Words such as
  "ETF" or "inflation" do not automatically imply Up or Down.
- **BEA release calendar:** GDP, Personal Income and Outlays/PCE, and other listed
  releases. Calendar revisions apply only after first observation. This covers
  BEA releases, not the full macro calendar. The BLS calendar did not permit this
  downloader's access, so CPI/payroll calendar coverage is not claimed.

News, live depth, the official index and equities are **additional prospective
inputs**. They do not have fabricated historical feature values. The separate
feedback model must collect and validate them before affecting forecasts.

## Optional actual CF Benchmarks BRTI

Kalshi's official API offers a CF Benchmarks WebSocket and REST history
passthrough. Both require your own Kalshi API credentials and the relevant
entitlement. A Robinhood Gold subscription does not provide these credentials.
No BRTI connection is claimed until real index observations arrive.

1. In your Kalshi account, open **Account & security → API Keys**. Use an
   appropriately restricted data-access key. Ask Kalshi to confirm CF Benchmarks
   entitlement if your account/key cannot subscribe.
2. Keep the downloaded private key on this PC. It is separate from this app's
   signed-draft key. Do not paste it into chat or replace the draft-signing key.
3. Copy `feed_credentials.example.json` to `data/feed_credentials.json` and edit
   that local copy. Set `kalshi_api_key_id` and `kalshi_private_key_path` to your
   key ID and PEM file path. A relative path is resolved from the project folder.
   JSON Windows paths need doubled backslashes, or you can use forward slashes.
4. The collector checks for configuration about every 30 seconds. The status
   must change from `not_configured` to `collecting`, and index samples must be
   arriving, before BRTI is available to prospective features. Authentication,
   entitlement and outage errors stay visible; another exchange is never called BRTI.

Environment variables `KALSHI_API_KEY_ID` and `KALSHI_PRIVATE_KEY_PATH` can be used
instead. Start the app from the shell that has those variables set.

The authenticated code only signs GETs for the two CF data routes and the market
data WebSocket. It has no account, balance, order or transfer methods. API keys
and signatures are never included in source-status logs or reports.

Download one entitled hour of actual history, after configuring access:

Check configuration and the authenticated data route without exposing keys:

```powershell
.\.venv\Scripts\python.exe -m btc15.brti --check
```

A missing key remains `not_configured`. A successful REST check still needs live
WebSocket observations before BRTI can appear as a model input. The collector
already running in the app rechecks the local credentials every 30 seconds.

```powershell
.\.venv\Scripts\python.exe main.py fetch-index --ending-at 2026-11-25T10:00:00Z
```

The raw response is saved under `data/brti_history/` with the download timestamp.
Historical index values can be amended. A later download does not establish
exactly what was published at an earlier prediction time, so this archive is not
silently inserted into prospective feedback training. Live BRTI values and
provided trailing averages retain their observation times and coverage counts.

## Optional tech stocks and macro-market proxies

An Alpaca market-data account/key can provide completed **IEX** minute bars for
QQQ, SPY, NVDA, AMD, COIN, MSTR, TLT and UUP. Set `alpaca_api_key_id` and
`alpaca_api_secret_key` in the same local credentials file, or use
`APCA_API_KEY_ID` and `APCA_API_SECRET_KEY` in the launching shell.

The reader uses only `data.alpaca.markets/v2/stocks/bars`; no Alpaca trading API
is used. IEX is one exchange, not a consolidated US feed. Access, coverage and
latency depend on the account's data entitlement. Bars more than two minutes old
are excluded, and missing lookbacks have separate flags. A closed US stock
session is not represented as a fresh, unchanged stock price. New credentials
are checked at the next poll, roughly every minute.

## How learning works

The main model compares a prior two-venue specification, three-venue models,
regime calibration and recent-data weighting using past-only validation. The
selected current specification weights recent training data with a 45-day
half-life and calibrates by minute, with separate regime calibration where the
sample is large enough. The exponential weighting retains a 15% floor for older
training observations. Quiet, trend, reversal and range definitions use past data.

Every refresh preserves the frozen evaluation model and predictions, then fits
separate deployment weights on available settled history. The last three calendar
days are reserved for live probability calibration, with a 27-hour purge from
training. Research test scores describe the frozen model, not these later weights.
The default refresh is every six hours, and it includes newly confirmed outcomes.

Every monitored minute's forecast, base probability, feature vector and observed
context are saved. The feedback worker retrieves verified final outcomes for
both traded and untraded markets. It separates direction errors, expensive
entries, and predictions that were correct but lost after costs. It learns from
wins as well as losses, without treating 15 forecasts from one market as 15
independent outcomes.

The additional-context learner requires **500 distinct settled markets** with
full recent trade/depth coverage. It fits a fixed regularized model with recent
weighting, uses later data for calibration and validation, and retains the base
incumbent if validation does not improve its issued-probability Brier score. A successful candidate then
runs **in shadow mode**: it records predictions but cannot change trades.
Activation requires **at least 100 subsequently settled markets across at least
three UTC days**, with a positive 95% day-block bootstrap interval for the Brier
improvement over the probability actually issued by the incumbent at the time.
An unsuccessful frozen candidate is rejected rather than tested
repeatedly until it wins. A later trial needs at least 50 newly settled eligible
markets. Unsupported feed-availability modes fall back to the base model.

These thresholds require several days of live observations. A handful of losing
trades does not establish a reliable correction, and no profitability improvement
is promised. Thresholds are recorded in code rather than tuned on tonight's losses.

## Local records and inspection

- `data/research.sqlite3`: timestamped quotes, microstructure, headlines, calendar
  versions and feed health. Raw trade ticks and non-news observations retain a
  rolling seven days; forecast feature snapshots remain in the ledger.
- `data/feedback.sqlite3`: predictions and verified official outcomes.
- `artifacts/feedback/status.json`: mistakes, entry economics and learning status.
- `artifacts/feedback/challenger.json`: a frozen shadow candidate, when eligible.
- `artifacts/feedback/active.json`: prospective evidence and active feedback weights,
  only after the validation gate passes.

```powershell
.\.venv\Scripts\python.exe main.py feed-status
.\.venv\Scripts\python.exe main.py feedback-report
```

Keep the PC awake and the app running to collect live data. Previously saved
paper trades and the scheduled statement are preserved.

## Primary documentation

- [Kalshi CF data and entitlement](https://docs.kalshi.com/cfbenchmarks/rest-passthrough)
- [Kalshi BRTI WebSocket](https://docs.kalshi.com/websockets/cfbenchmarks-value)
- [Coinbase channels and maker-side semantics](https://docs.cdp.coinbase.com/exchange/websocket-feed/channels)
- [Bitfinex historical candles](https://docs.bitfinex.com/reference/rest-public-candles)
- [Alpaca IEX versus consolidated data](https://docs.alpaca.markets/us/docs/historical-stock-data-1)
- [Alpaca historical stock bars](https://docs.alpaca.markets/us/reference/stockbars)
- [BEA release schedule](https://www.bea.gov/news/schedule)
