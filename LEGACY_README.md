# BTC15 Review Desk — local prediction and Robinhood trade drafts

**Current state (November 29): RESEARCH ONLY.** New account entries and buy
notifications are disabled after the profitability audit. Prices, predictions
and official outcomes continue collecting. Training stages candidates without
replacing the frozen active model. **Trials** opens the new forward comparison.
Read [the findings and changes](PROFITABILITY_REVIEW.md) before changing these flags.

Run this project on your Windows PC. It monitors Bitcoin and checks historical
data every six hours. A new training candidate is staged after 500 new finalized
markets; the active model stays frozen. When explicitly enabled, simulated entries
and short-lived trade drafts use **Robinhood's actual public contract and quote data**.

The latest [retraining research](RETRAINING_RESEARCH.md) includes a 105,000-forecast
chronological experiment, mathematical baselines, research sources and the fixed
14-day prospective review protocol. Extra batched order-book flow is collecting
for a future experiment without changing current model inputs. Raw feeds/trades
now retain 30 days instead of seven; prediction and trial receipts are separate.
The [immediate entry-development study](ENTRY_DEVELOPMENT.md) tests execution
delays, model-error margins and a small quote-based probability correction.
Development can continue before the fixed trial's end; its results are research,
with no automatic promotion. **Trials** also scores the market-midpoint benchmark.

**November 30:** [INDEX+QUEUE](INDEX_QUEUE.md) is a newly trained, separate
ten-second forecaster using actual BRTI and new resting-queue flow. Its amber
card replaces the old 10S EXP display. **Trials** now opens the corrected v2
simulation, which allows a fresh current-minute entry after the five-second wait
and permits retries after failed attempts. The MINUTE reference and original
trial remain frozen; account entries and buy alerts remain disabled.

When a draft is ready, press **Review in Robinhood**. The app rechecks the quote
and opens the exact contract. An optional local browser helper highlights the
suggested side and fills recognized quantity fields. Limit-price autofill
also requires an explicit USD/cents label; ambiguous price units stay manual.

**You confirm the actual purchase in Robinhood.** The app and helper do not click
Buy, Review, Submit or Place order. They never log into your broker, call an order
API, or infer that a handoff was filled. This is a semi-autonomous review workflow,
not a verified one-click brokerage integration. Depending on the Robinhood page,
you may still need to choose the side, set a limit price, and review fees.

## New research displays

**Decision notifications:** press **Alerts** beside Dismiss for PC banners, an app
popup and a short sound burst. Link a free Telegram bot for private phone pushes.
See [notification setup and delivery rules](NOTIFICATIONS.md). Alerts use the
existing 80% model / below-90¢ ask rule once per market and show an expiry.

Each YES/NO card now shows **MINUTE**, **10S EXP** and **RH ASK** side by side.
Both forecast columns predict the same current 15-minute contract outcome.
The amber ten-second column uses alternate snapshots from the existing
five-second experimental engine; timestamps are shown and stale or mismatched
samples are hidden. The estimated price gap remains the **minute** model's gap.
The experimental column does not control entries.

The clickable **1-MINUTE SPOT LAB** row is a separate experiment predicting
Coinbase midpoint direction within each minute and saving observed boundary
prices. Its new labels and scores do not replace CF Benchmarks settlements.
See [the one-minute lab](ONE_MINUTE_LAB.md) for data, initial results and commands.

## Run it

On Windows, `install-desktop-startup.ps1` installs a shortcut for the current user. After a reboot the desk starts at the next sign-in; it cannot record while the PC is off or before sign-in. Run the installer with `-Remove` to undo. Both the shortcut and `run.bat` retry unexpected exits, but closing the window normally stops collection. Automatic starts and retries require paper entries and alerts to be disabled. A second launch cannot start another dashboard collector.

After an outage the BRTI recorder and history recovery run together. Forecasts wait for sufficient real index history and fresh live inputs. Downloaded history keeps its actual receipt time; missed live predictions and trades are not reconstructed.

A one-time temporary provider schedule is stored in `data/temporary_provider.json`.
For November 26, 2026 it selects **Polymarket US paper markets until 2:00 AM
Pacific**, then expires automatically and the app returns to Robinhood/Kalshi
discovery on its next poll. The paper ledger also enforces that deadline before
and after waiting for its write lock. Restarting the app preserves the deadline;
an expired schedule cannot reactivate the temporary provider. There is no funded
Polymarket order integration. The account balance and existing orders remain in
the same ledger; `PMUS:` identifiers distinguish temporary-venue records.
Pending Polymarket positions keep using Polymarket's official settlement after
the provider switch. Quotes use fresh public book snapshots and actual displayed
top-level sizes, with whole-contract simulated fills, configured slippage, and
the market's taker-fee coefficient estimate; rebates are excluded. The predictor
is reused for the verified matching 60-second BRTI-average outcome definition,
with no claim that its calibration or trading returns improve on the new venue.

The dependencies and a model have already been installed/trained in this folder.

1. Double-click **`run.bat`** to open the desktop app and start monitoring.
2. For browser autofill, select **Browser helper setup** and follow the one-time
   Chrome/Edge unpacked-extension instructions. Start the app before installing
   the helper so its public verification key exists. Sign into Robinhood yourself
   in that browser/profile, and keep that profile open while using the desk.
3. When a fresh draft appears, press **Review in Robinhood**. The helper verifies
   the signed draft and the exact event, symbol, target, closing time and quote.
4. Check the proposed side, **limit price**, quantity and actual broker fees, then
   confirm inside Robinhood. If a limit field is not recognized, enter it manually.

The default forecast starts **at the opening of each 15-minute market**, as soon
as its target and completed price data are available, and **updates every minute**.
For a 12:00–12:15 window, it forecasts at 12:00, 12:01, …, 12:14.
YES turns **green** at an estimated probability of at least 80%; NO turns **red**
when its probability reaches that threshold. Both remain neutral below the threshold
and when the previous forecast becomes stale or monitoring is paused.

**Account entries are currently disabled.** The saved budget is $10, including
assumed fees and slippage, from the persistent account that started at $1,000.
When enabled, the simulator can open **one position per 15-minute contract**.
Whole-contract sizing can leave change. The saved `value` policy requires at
least 80% model confidence, a fresh ask strictly below 90 cents, at least a 3-cent
estimated advantage after assumed costs, and a spread no greater than 5 cents.
The legacy optional `confidence` policy omits the value/spread gates and can
therefore enter at negative estimated value; it is not the saved policy.
A low-confidence first forecast does not consume the opportunity: a later
qualifying minute can trigger the entry. Later forecasts and side changes keep
updating the display but never add to or reverse that position.

Change **ENTRY BUDGET ($)** in the sidebar and press **Apply**. The amount is
saved in `config.json` and applies to future eligible entries, including after
restarting. It does not resize an existing position or reset the paper account.
If simulated cash is below the selected budget, the entry is skipped.

Each YES/NO card shows **MODEL** beside **ROBINHOOD ASK**. A 70-cent ask displays
as 70%: this is the break-even probability before fees, rather than an independent
Robinhood forecast. YES and NO asks can total more than 100% because of the spread.
The **gap** is the model probability minus that side's actual ask. **After costs**
also subtracts the configured fee and slippage assumptions. For example, model
85% versus ask 80% is a +5 percentage-point gap and +2 points after the default costs.
Probabilities are never increased to make the comparison positive.

The reader verifies the exact contract against Robinhood's public event metadata,
then polls the unauthenticated quote endpoint used by its public website. The
display includes source and quote age. Missing or mismatched quotes show no
comparison; stale quotes remain gray and marked delayed. Public endpoints can
change or lag, and displayed asks do not guarantee fills. The comparison is
informational. New paper entries use Robinhood's public ask plus the configured
slippage and fees. Robinhood's public feed does not provide order size, so the
simulator retains Kalshi reference-book size as a liquidity proxy. These are
hypothetical fills. Older paper trades retain their original reference-book
prices; each saved decision records its policy and quote source.

Keep the app running to collect the **Quote audit**. It pairs a forecast with the
first fresh Robinhood quote timestamped after the prediction, then records fresh
executable bids about 30 and 60 seconds later. The report filters for confidence
and estimated net edge, counts distinct markets, and includes assumed round-trip
costs. Missing follow-ups stay missing. This prospective record tests whether
prices follow forecasts; a positive displayed gap alone does not demonstrate a lead.
These observations are not actual orders, and successive minute forecasts are correlated.

The **Validation** button summarizes **every recorded minute prediction**, including
untraded markets, after a verified official settlement. The report refreshes every
minute while the desktop app runs. Its files are in
`data/reports/forecast-validation/latest/`: open `report.html` for the summary,
`forecast_rows.csv` for each prediction and observed quote, and
`market_trajectories.csv` for each market's full path. Local timestamps include
the UTC offset; original issue timestamps and model IDs are retained.

A market is marked **overall wrong** when most observed, non-neutral minute
leans disagree with settlement, even if the last minute recovers or no trade
was placed. Missing minutes stay missing; complete 15-minute histories are
reported separately. Mean trajectory probability is descriptive, not a new
trading signal. Reliability bands count the first observed call per market per
band, rather than treating 15 correlated updates as 15 independent outcomes.
The report also separates model versions and minutes remaining. Versions ran
during different market periods, so those scores alone cannot justify a rollback.

The 70% versus 80% **quote-based experiments** select the first eligible minute
per market at each threshold. They use only probability and quote information
available at entry, keep losers and pending outcomes, and evaluate later bids
and settlement separately. Quotes must be fresh, timestamped after issuance,
received within 10 seconds, and inside the configured input-age window. Missing
quotes never become invented fills. Net returns assume one contract and the
recorded fee/slippage assumptions; depth, fills, cash limits and other account
rules are not simulated. Paper orders use a separate Kalshi reference book.
Confidence-mode comparisons use the active ask cap without the edge/spread gates;
the chosen rules are recorded in `report.json`. These diagnostics **do not lower
the live 80% threshold or activate model weights**.

Refresh the same report without the desktop app:

```powershell
.\.venv\Scripts\python.exe -m btc15.forecast_validation
```

`forecast_schedule: "every_minute"`, `paper_entry_policy: "confidence"`,
`paper_quote_source: "robinhood"` and `max_entry_ask: 0.90` in `config.json`
enable the current rule. Exactly 90 cents is excluded. The $100 cap, one-entry
rule, input-age window and fresh-quote checks are retained. An unavailable
Robinhood quote prevents entry; it never falls back to a different venue's price.
The optional `value` policy adds edge, spread and maximum-payout checks as well
as the Coinbase cushion safeguard below. Those checks are inactive in confidence
mode. The legacy daily-loss/open-position filters remain specific to `edge`
policy and manual drafts where applicable. A missing or stale book prevents a
paper fill, while the probability forecast stays visible.

Open **Data & learning** to inspect the actual connected feeds and verified
prediction mistakes. The background feedback process labels both traded and
untraded forecasts using official outcomes. New depth, flow, index, news and stock
features run through a separate prospective validation process before they can
alter predictions. See [feed setup and learning details](FEED_SETUP.md).

The `value` paper-entry policy now also rechecks **fresh Coinbase Bitcoin prices
after obtaining the contract quote**. If the price crosses the target against
the proposed side, or loses more than half the target cushion observed when the
minute forecast was created, that market is skipped for the rest of its window.
The veto is saved in `entry_vetoes` in the paper ledger and survives a restart or
model refresh. An unavailable or stale Bitcoin feed prevents entry but does not
permanently veto the market. The ledger rechecks the observation expiry after
waiting for its write lock. The model's displayed probability keeps updating.
This is an entry safeguard using a proxy price, not an official BRTI reconstruction.

The November 25 loss review is saved at
`data/reports/loss-review-2026-11-25/review.html`, with one-minute candlestick
charts, original entry probabilities and prices, official settlement values,
and 200 earlier analogous contracts for each post-update loss. The accompanying
`audit.json` preserves the evidence and all ten recorded entry rechecks;
`historical_analogues.csv` includes the winning and losing historical matches.
The analysis uses the fixed 9 AM report cutoff, not later trades.

Reproduce the review with `python -m btc15.loss_analysis`; add `--train` to compare
the incumbent specification with bounded 2× and 3× fitting weights for similar
price/volatility/trend states. Both wins and losses get the same similarity-based
emphasis, mirrored across up/down directions. Calibration and final metrics use
natural, unweighted outcome frequencies. These hypotheses were chosen after
observing the losses; historical reuse is explicitly retrospective. The reviewed
loss outcomes are excluded from research fitting, calibration and scoring.
`--publish` performs a later-data comparison and only releases focused weights
if both overall and focused Brier scores improve; otherwise the incumbent is
preserved. If released, `artifacts/loss_focus.json` also carries the bounded
emphasis into future six-hour retraining. Refit deployment probabilities still
need forward evaluation. An 80% estimate continues to allow losing outcomes.

## Five-second signal timing research

The desktop app now evaluates a separate fast challenger every five seconds
using timestamped Coinbase depth, 10/30/60-second trade flow and returns,
cross-exchange price agreement, current target distance and time remaining.
The existing 15m/1h/3h/24h model supplies its prior probability and volatility
context. Robinhood contract prices are excluded from prediction features and
reserved for independent price comparisons. Actual BRTI inputs remain optional
and require the existing entitled feed setup.

The fast model learns a bounded correction to the incumbent's log odds; its
strength is selected on a separate chronological calibration period, with zero
as an option. Existing incumbent signals at or above 80% are retained. Each
contract has one total fitting weight, regardless of how many five-second
samples it contributes. The initial exploratory fit used 3,741 reconstructed
snapshots from 25 verified markets. Its small five-market later test did not
improve probability quality, so it is **shadow only**. Experimental probabilities
do not change the main cards, the $100 simulation budget, or entry decisions.

Select **Signal timing** for collection and validation progress, or run:

```powershell
.\.venv\Scripts\python.exe main.py fast-report
```

`data/lead.sqlite3` keeps every recorded prediction, its creation time, the
incumbent's actual creation time, official outcomes, and fresh Robinhood public
quotes. Price pairing requires a quote timestamp **after** the prediction,
receipt within ten seconds of prediction creation, and quote age no more than
five seconds at receipt. Earlier cached quotes cannot manufacture a lead.
Missing later 80-cent ask crossings remain missing; the report distinguishes
pending/unobserved crossings from measured lead times. Public quotes do not
guarantee fills.

Once at least 500 distinct labeled markets are available, the app can train a
release-eligible challenger with a one-hour purge between chronological
fitting, calibration and validation partitions. It freezes that challenger and
requires at least **100 observed earlier, cheaper signals across seven UTC
days**, each at least 15 seconds ahead of the incumbent's actual 80% prediction.
They must have a fresh Robinhood ask below 80 cents and at least three cents of
estimated edge after configured assumed costs.

Activation requires all declared checks to pass: retained incumbent coverage;
nonnegative 95% UTC-day bootstrap lower bounds for paired first-signal accuracy,
overall forecast accuracy, selected-signal accuracy, early-signal accuracy and
probability-score improvement; an early-signal accuracy lower bound of at least
80%; and supported entry-price improvement averaging at least two cents.
There is no accepted accuracy-loss margin. A frozen trial gets one release
decision at that evidence threshold; trials with insufficient evidence expire
after fourteen days. Exploratory fits remain ineligible regardless of apparent
scores. Reconstructed rows never count as prospective evidence. A further
replacement after the first active fast model needs a new incumbent comparison.
The fast learner reads a rolling 21-day window and limits fitting to two CPU
threads; older observations stay saved. The underlying minute model retains its
existing longer historical training process.

These are empirical gates, not a guarantee of unchanged future accuracy or
profitable trades. Until qualification, the existing minute model and fresh-price
entry veto remain in control. If a fast model qualifies, live probabilities can
use its current five-second inputs while the original minute forecast remains
saved separately. No probability is raised to force an 80% signal.

To reproduce input reconstruction and the initial small exploratory trial on a
fresh copy of the data, use `python -m btc15.lead_research --backfill
--train-exploratory`. An existing frozen challenger is preserved. The initial
research summary is in `data/reports/lead-research-2026-11-25/initial_research.json`;
live status is in `artifacts/lead/status.json`.

Feed and methodology references: [Coinbase's public market-data channels](https://help.coinbase.com/en/developer-platform/websocket-feeds/exchange)
and [scikit-learn's explanation of data leakage](https://scikit-learn.org/stable/common_pitfalls.html).

### Follow-up losses and fresh-price experiment

The next review is frozen at November 25, 3:18 PM Pacific in
`data/reports/loss-followup-2026-11-25-1518/review.html`. It covers all nine settled
entries since 9 AM, including the 11:56 AM YES loss ($99.96) and 3:07 PM NO loss
($99.44). Both passed the existing half-cushion veto after losing roughly one
third of the forecast-time live cushion. The actual minute-model price input
was older still. Earlier same-horizon analogues favored continuing the entry
direction in 182/200 and 190/200 cases; two observed reversals do not establish
a profitable rule to flip those signals. BRTI final outcomes verify settlement;
the live index was not connected, and no news catalyst is asserted.

The original fast challenger remains frozen. Its early-only policy preserves
incumbent probabilities already above 80%, so it cannot respond to erosion of
an existing high-confidence forecast. A separate **fresh-price experiment**
tests bounded price/time updates plus a regularized trade-flow/order-book
correction at every confidence level. It can lower stale confidence as well as
raise it. A chronological calibration partition chooses correction strength
from 0, 0.25, 0.5 or 1; zero retains the incumbent. The first fit used 46 markets
and selected **zero**: the changes did not improve its calibration-period
Brier score. Its ten-market later test consequently matches the incumbent;
this is not evidence of a new forecasting advantage.

`data/lead_refresh.sqlite3` stores this experiment separately. Old observed
inputs were copied with `origin="reconstructed"`, without challenger
probabilities or quote pairs; they cannot become prospective evidence.
The app collects new predictions and post-prediction Robinhood quote pairs
every five seconds, and **Signal timing** shows its progress. The experiment
does not control trades or automatically activate. It retains the 500-market
training requirement and the existing seven-day, 100-early-signal accuracy,
coverage, probability-quality and entry-price checks for any future review.
The original minute model, entry rules and configured $100 budget stay in
control while these hypotheses are tested.

Commands for reproducible research (use a new output directory for a new audit):

```powershell
python -m btc15.loss_followup --since 2026-11-25T09:00:00-08:00 --until 2026-11-25T15:18:00-08:00 --output data/reports/loss-followup-2026-11-25-1518 --fetch-charts --train
python -m btc15.lead_research --price-refresh
```

The loss-focused retraining compares the incumbent specification with bounded
2x/3x historical-pattern emphasis, includes successful and failed analogues,
and excludes the reviewed period plus a 27-hour context purge from fitting,
calibration and testing. Calibration and final scores are unweighted. This
research command cannot publish weights. Loss-selected hypotheses and reused
historical dates require new forward evidence, even if retrospective scores
improve. Existing reports and account transactions are preserved.

In this follow-up run, 3x emphasis won earlier model selection but failed the
1,328-contract later comparison: first-80% accuracy was 88.67% versus 88.98%
for the unmodified specification; Brier score was 0.158653 versus 0.158520
(lower is better). Focused-pattern Brier score also worsened. Those weights
were retained for research and **were not deployed**.

Paper entries use the latest completed-minute forecast and a fresh quote. A
minute forecast is actionable only within `entry_grace_seconds` of its input
cutoff (currently 20 seconds), including quote-fetch and ledger-lock waits.
The number remains visible afterward, with entry highlighting removed, until
the next minute forecast. A delayed forecast cannot renew old candle inputs
merely by giving them a newer publication time. A prospectively qualified fast
model can use its actual fresh-input timestamp, bounded by the current minute.
Expiry is transient: a later fresh minute can still qualify, with one position
per market. The manual Robinhood helper retains the configured review window.

The latest failure review is in `data/reports/failure-audit-2026-11-25/audit.json`.
The 4:17 PM YES loss used a 37-second-old input cutoff after a sharp spike;
the prior model also favored YES. The paper branch had allowed 60 seconds even
though the configured entry grace was 20. That mismatch is corrected. Replay
rejects the recorded entry times of five losses and three wins; it does not
prove those markets would be avoided or profitable under subsequent entries.
Delayed completed candles now name the missing feed and actual input-window
length, retry without fabrication, and do not suppress paper-account refreshes.

Use **Pause** to stop new drafts and handoffs. Closing the app stops monitoring;
paper positions and review history remain saved. `preview.bat` opens an isolated,
network-free example of the review interface. `run-paper.bat` retains the original
console-only paper monitor.

On a fresh PC with Python **3.11 or newer**, double-click **`setup.bat`** first.
It creates `.venv`, installs dependencies, requests up to 730 days of public history,
and trains an opening-and-every-minute model. Internet access is required.
Downloads resume from the local cache. The desktop app refreshes history and
models every six hours in a background thread while the loaded model keeps monitoring.
Outages are retried; stale models cannot create new actionable drafts.

Commands from PowerShell in this folder:

```powershell
# Install and train, if you prefer commands to setup.bat:
py -3 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
.\.venv\Scripts\python.exe main.py setup --days 730

# Observe once, then exit:
.\.venv\Scripts\python.exe main.py watch --once

# Watch continuously and simulate qualifying entries:
.\.venv\Scripts\python.exe main.py watch

# Desktop monitoring, expiring drafts and manual Robinhood handoff:
.\.venv\Scripts\python.exe main.py dashboard

# Offline interface preview, with no real contract or broker navigation:
.\.venv\Scripts\python.exe main.py dashboard --demo

# See simulated cash, settled P&L and recent decisions:
.\.venv\Scripts\python.exe main.py status

# See the model's held-out results:
.\.venv\Scripts\python.exe main.py report

# See prospective Robinhood quote follow-ups:
.\.venv\Scripts\python.exe main.py lead-report

# Offline smoke test with synthetic data, isolated from real artifacts:
.\.venv\Scripts\python.exe main.py demo

# Run the offline automated checks:
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
```

You can also run `fetch --days 730` and then `train --days 730` separately.
The downloader accepts 1-730 days, combines live and archived official outcomes,
and uses only the history actually available for this contract series;
training needs at least 500 complete windows and both outcomes in each split.
`training_history_days` in `config.json` controls the default and automatic refresh
history length (730 days requested; only available history is used). If the browser helper is already installed, reload it
on the browser's Extensions page after this update: version 0.4.0 recognizes the
new horizon-specific drafts. Older helpers will reject those drafts.

## What is verified, and what remains experimental

The public reader was checked against a live Robinhood BTC contract: its exchange
symbol, target and actual closing time matched the reference market. It uses the
explicit **Contract resolves** timeline, because `expectedExpirationTime` can be
five minutes later and `expirationDate` can be a week later.

The helper's signature, field handling, stale-data rejection and no-submit behavior
are tested against local mock pages. Its quantity selector also recognizes the
native field in a captured public Robinhood page. **It has not been validated
against your authenticated Robinhood order flow.** Unknown controls, missing
metadata, open dialogs, stale quotes or an already populated different quantity
block automatic preparation. It does not bypass authentication or security checks.

Matching currently requires a Kalshi-listed Robinhood contract with the same exact
symbol, strike, window and recognized settlement rules. Contracts routed to another
exchange are skipped. Page data is public and can be cached or delayed; no public
snapshot guarantees an executable price. The user must check the final broker order.

Signed drafts contain proposed terms, not account credentials. The helper has no
background network, cookie, account API, wallet or history permission. It runs only
on Robinhood's public crypto prediction event-page paths. The signature fragment is
removed after verification. Keep `data/review-signing-key.pem` private; it is a local
draft-signing key, **not** a Robinhood credential.

Review history records `ready`, `expired`, `dismissed`, `handed off`, or `open failed`.
**Handed off never means purchased.** The local daily draft budget counts proposed
spend on handoffs, regardless of whether you actually purchased anything. It does
not inspect or enforce your Robinhood account balance, losses, or orders.

## What it predicts

Robinhood's BTC Up/Down contract compares a **60-second average of CF Benchmarks'
BRTI** at the end of the window with the average before the start. Equal values
resolve Yes/Up. It is not simply the last Bitcoin trade versus the opening trade.
See an [official Robinhood contract and settlement description](https://robinhood.com/us/en/prediction-markets/crypto/events/btc-up-or-down-15-minutes-mar-09-2026-eddfd9b4/).

The research data consists of:

- Official final Yes/No outcomes and published target prices from Kalshi's
  `KXBTC15M` series. Contracts with unrecognized rules, durations or provisional
  outcomes are excluded. An unavailable outcome is never replaced with a candle label.
- Public Coinbase BTC-USD one-minute prices and volume as model inputs. Coinbase
  prices are a proxy input to predict the official index outcome, not the settlement source.
- Independent public **Bitstamp BTC/USD** minute prices and volume. This adds
  cross-exchange price differences, relative returns, volume and lagged-return
  relationships. Coinbase and Bitstamp both contribute to the BRTI index, but
  these two feeds cannot reconstruct the complete official settlement index.
- Public **Bitfinex BTC/USD** minute prices add a third historical comparison
  venue. Bitfinex is an additional market-price input, not the settlement index.

Every prediction uses **27 hours of completed minute data** before the decision.
For a 12:00–12:15 window, the opening forecast uses bars ending at **12:00**, the
next forecast uses bars ending at **12:01**, and so on. Every update predicts the
same official Yes/No result at **12:15**. Later bars cannot enter earlier features.
The original one-hour features are retained and expanded with:

- Completed, UTC-aligned **5-minute, 15-minute, 1-hour, and 3-hour candles**, with
  eight candles per timeframe for returns, candle bodies and wicks, volume,
  range position, RSI, and moving-average relationships.
- Rolling **15-minute, 1-hour, 3-hour, 6-hour, 12-hour, and 24-hour** returns,
  volatility, trend strength, price/volume relationships, and VWAP distance.
- Distance from the contract target normalized by several volatility estimates,
  plus daily and weekly cycles.

The active, unfinished higher-timeframe candle is excluded from completed-bar
patterns. Its return so far is a separate causal input. The longer context uses
Coinbase; an additional three hours of complete Bitstamp bars provides independent
cross-venue inputs. Missing required minutes cause a skip instead of invented data.
The monitor warms a rolling buffer from the local cache before the decision and
fetches only missing completed bars. Its forecast detail shows 15m/1h/3h/24h returns.

## Training and evaluation

The every-minute model includes the time remaining as an explicit input and
learns from **all 15 minute cutoffs**, with a separate later probability
calibration for each horizon. It uses **164 inputs**, including longer timeframes,
cross-venue features, and explicit quiet/trend/reversal/range features. Five
declared candidates compare the previous two-venue specification with three-venue
trees, regime calibration, and 45-day recent-data weighting. Completed Bitfinex
minutes add a third independent venue; absent minutes and return lookbacks have
availability flags, without made-up candles. Coinbase/Bitstamp context remains
strictly complete. The saved model records which feeds its selected specification uses.
At an opening horizon without a validated learned direction, calibration can
fall back to its historical base rate instead of reporting unjustified confidence.

All minute examples from a contract stay in the same final partition. The model
is scored separately at each horizon; 15 forecasts for one outcome are not 15
independent contracts. Reports also describe the first ≥80% forecast per contract,
which matches the simulator's one-entry rule, without claiming historical fills.

The earlier fixed-horizon research retained ten candidates covering
regularized logistic regression, boosted trees, recent-90-day alternatives,
a linear/tree blend, and trees constrained to have increasing probability as
distance above the target increases (holding other features fixed).

Three expanding chronological folds **inside the fitting partition**
choose the every-minute candidate by lowest validation **Brier score**, breaking
ties with log loss. Probability quality matters when deciding whether a contract
is favorably priced. The older fixed-horizon experiments used accuracy selection.
Every fold has separate training, probability-calibration, and validation periods.
With at least 60 days of history, the **last 14 calendar days** are held out, the
preceding 14 days are reserved for calibration, and all earlier data is available
for fitting the **frozen evaluation model**. Smaller/synthetic datasets use a
60/20/20 split. All boundaries purge **27 hours**
between an earlier settlement and the next partition's first decision, preventing
overlapping feature histories across boundaries. Scalers fit only training rows.
Boosting's random early-stopping split is disabled. The frozen test partition is
never used to choose candidates or refit the evaluation weights.

**Candidate training is separate from deployment.** Scheduled data checks run
every six hours, but fitting waits for 500 new distinct finalized contracts.
**Train candidate** can force a research fit. The current staged refit reserves
seven days for calibration, with a 27-hour purge. Neither path replaces the active
model. Older `deployment_plan.json` files describe historical fits, not current
authorization to promote weights. Frozen forward results and manual review are
required. Old frozen weights can continue forecasting beyond the normal model-age
limit only while both simulated account entries and buy alerts are disabled.

`training_plan.json` records the declared search before final scoring. Reports
include every validation candidate, a comparison with the old one-hour model on
the same test rows, and paired UTC-day bootstrap intervals for the accuracy
difference from the current-direction baseline. Recent test dates have appeared
in previous project runs; independent prospective confirmation is still required.

`artifacts/minute_model.json` contains the active inspectable JSON weights and
all 15 live calibrations. `artifacts/minute_updates/model.json` and
`evaluation_report.json` preserve frozen evaluation weights and metrics.
`artifacts/minute_updates/report.json` includes those research metrics alongside
the separate deployment fit dates and an explicit limitation on their applicability.
`artifacts/minute_updates/held_out_predictions.csv` contains the individual
forecasts with their minute cutoffs. No pickle is loaded.

The current three-venue evaluation used **456,075 minute examples across 30,405
complete contracts**, 164 inputs, and a 1,328-contract test period. Past validation
selected `recent_weighted_regime_depth2`, with a 45-day training half-life and
regime calibration where there were at least 150 calibration examples per regime
and horizon. Test direction accuracy was **75.27% versus 75.18%** for the current-side
baseline; Brier score was **0.1583**. The first ≥80% forecast per market was correct
in 1,115 of 1,282 cases (**86.97%**), averaging 7.55 minutes remaining. These are
classification results, not profit, and do not establish superiority over the
previous model. The live deployment refit needs its own future evaluation.

The previous two-exchange run requested 730 days and obtained **32,695 verified
outcomes**, from December 10, 2025 through November 25, 2026 UTC. Older outcomes
were unavailable for this series; this is about 350 days, not two full years.
It cached **504,661 Coinbase and 504,809 Bitstamp minute bars**. Complete inputs
at all horizons left **30,023 contracts / 450,345 minute examples** (2,672 contracts
excluded). The selected model is depth-two boosted trees using both venues.

Its recent test has **1,328 contracts / 19,920 minute forecasts**:

| Minutes remaining | Direction accuracy | Current-side baseline |
| --- | --- | --- |
| 15 (opening) | 55.65% | 54.37% |
| 8 | 75.90% | 75.30% |
| 7 | 77.86% | 77.56% |
| All 15 cutoffs pooled | 75.37% | 75.17% |

The pooled gain's paired daily bootstrap 95% interval is **-0.18 to +0.54
percentage points**, including zero. The previous frozen every-minute model
scored **75.38% on these same new test rows**, so the added data has not demonstrated
an accuracy improvement. Its use is selected from past validation, not those test
scores. The frozen model reproduces all 19,920 saved probabilities exactly;
`artifacts/multivenue_data_manifest.json` records the data snapshot and comparison.

The first ≥80% estimate per market occurred in 1,300 test contracts, and **1,122
were correct (86.31%)**, with an average 7.83 minutes left. No opening estimate
reached 80%. Across all ≥80% minute estimates, the model and the current-side
baseline had identical accuracy on that selected subset. High confidence alone
therefore does not demonstrate incremental skill, a lead over Robinhood prices,
or profitable entries. Historical Robinhood executable quotes were not available
for this training run; the live Quote audit starts collecting that missing evidence.

The previous every-minute run used **444,795 forecast examples across 29,653 complete
contracts**. Its test period contained 1,110 contracts, each evaluated at all 15
cutoffs. Opening accuracy was **57.21%**, and no opening forecast reached 80%
estimated probability in that test. Across the first qualifying minute per
contract, 935 of 1,080 predictions were correct (**86.57%**), with an average of
7.82 minutes remaining. This is classification performance with no historical
fill prices, not evidence of profit. The fixed 7–8-minute figures below belong to
the previous experiment and do not carry over to opening forecasts.

`artifacts/horizons/5m`, `7m`, and `8m` and `horizon_comparison.json` retain the
previous fixed-horizon experiment below. Those results do not describe opening
forecasts or the new model. Test results never choose or tune the active model.
Previous active-model artifacts are copied under `artifacts/previous/` before a refresh.

The **previous fixed-horizon experiment** requested a year and obtained 32,689 official outcomes from
December 10, 2025 through November 25, 2026 UTC, plus **504,503 one-minute bars**.
After requiring complete shared context, 29,669 windows remained (3,020 skipped).
The recent 14-day test contained 1,112 complete windows. These results use the
same test windows for every horizon; they should not be compared directly with
the previous 55-day run's different test sample.

| Minutes remaining | Overall accuracy | Current-side baseline | Old one-hour model on same rows | Gain vs baseline |
| --- | --- | --- | --- | --- |
| 8 | 75.54% | 74.91% | 72.57% | +0.63 percentage points |
| 7 | 77.16% | 77.07% | 76.62% | +0.09 percentage points |
| 5 | 80.40% | 81.21% | 80.67% | -0.81 percentage points |

The seven-minute model got **one additional prediction correct**, and the
eight-minute model got **seven additional predictions correct**, out of 1,112.
Their paired UTC-day bootstrap 95% intervals for the gain are respectively
**-0.97 to +1.22** and **-0.38 to +1.67 percentage points**. Both include zero:
these are small positive test estimates, not a statistically established edge.
Earlier walk-forward validation also did not consistently beat the baseline.

At eight minutes, 474 forecasts met the 80% threshold and their observed accuracy
was 89.87%. Selection on confidence changes the sample: compare the current-side
baseline on that exact subset in the individual report rather than treating this
as an improvement over overall baseline accuracy. An 80% estimate is **not** an
80% guarantee. There is no demonstrated trading advantage or measured profitability.
Windows with missing data are excluded, which can affect which regimes are tested.

Live operation loads fitted weights once and evaluates new inputs; it does not
train during a prediction. `horizon_comparison.json` records 1,000-call inference
benchmarks for each selected model, excluding data fetching and feature
calculation. The 7- and 8-minute models measured median inference of **0.060 ms**
and **0.104 ms** on this PC. Public candle publication, network requests, and the polling
interval still add seconds. Pretraining makes computation quick; more history does
not guarantee better predictions or remove uncertainty about the remaining minutes.

This is a classification evaluation, **not a profitability backtest**: historical
executable entry books, broker-specific fees and fill latency have not been measured.
Historical minute bars also do not show exactly when each bar became available.
The live watcher waits for complete data only inside its short decision window.

## Paper entry rules

Edit `config.json` to change the simulation assumptions. Defaults are:

| Setting | Default |
| --- | --- |
| Estimated confidence | At least 80% on the chosen side |
| Forecast timing | Opening and each minute; predictions expire at the next minute |
| Pretraining history | Up to 730 days requested; verified outcomes and available prices, refreshed every 6h |
| Paper trigger | First minute meeting 80% estimated probability and the price/cost checks |
| Starting simulated cash | $1,000 |
| Maximum simulated spend per entry | $100 including costs; editable in the app |
| Entry count | At most one simulated purchase per contract, including restarts |
| Assumed fee | 2 cents per contract |
| Assumed adverse slippage | 1 cent per contract |
| Minimum estimated net edge | 3 cents per contract after assumed costs |
| Maximum value-policy / manual-draft spread | 5 cents |

Fees are configurable **assumptions**, not a verified account-specific fee
schedule. A positive model-estimated edge is still uncertain: high prediction
accuracy can lose money when probabilities, prices, costs or fills are wrong.
The previous confidence-only policy remains available for reproducing older
experiments, but is no longer the default. Existing paper history is never reset.

## Additional context and external-factor research

The app records Coinbase trade flow and reconstructed Level 2 depth at 10/30/60
second lookbacks, plus fresh four-venue price agreement. It collects Federal
Reserve and CoinDesk headlines with publication and first-seen timestamps and
records the official BEA release calendar. Actual BRTI and historical access
are implemented using locally configured Kalshi credentials; access requires
entitlement. Optional completed IEX stock bars cover QQQ, SPY, NVDA, AMD, COIN,
MSTR, TLT and UUP using a separate local Alpaca data key. Both authenticated
integrations are data-only and show `not_configured` until credentials exist.

These **115 additional context inputs** are saved with each forecast for the
feedback learner. They are separate from the main 164 minute-history inputs.
No historic order books or historical news sentiment are invented. Old headlines
first downloaded today cannot appear in yesterday's forecasts, revised calendars
do not overwrite earlier knowledge, and closed/stale stock sessions have missingness
flags. The new feedback model stays inactive until it has 500 qualified distinct
settled markets, beats later validation, then improves Brier score on at least
100 genuinely later markets spanning three UTC days. See `FEED_SETUP.md` for the
full procedure, feed health, storage, retention, commands and limits.

Research supports testing external factors, with important limits:

- **Technology equities, rates and broad risk appetite:** an
  [IMF working paper](https://www.elibrary.imf.org/view/journals/001/2023/163/article-A001-en.xml)
  finds crypto co-movement with equities, especially technology and small-cap
  stocks, increased in its sample, and finds sensitivity to US monetary policy.
  This is a reason to test equity/bond/USD proxies, not evidence that a stock move
  gives a profitable next-15-minute BTC signal.
- **Macro announcements:** the
  [New York Fed's intraday event study](https://www.newyorkfed.org/research/staff_reports/sr1052)
  found Bitcoin largely unresponsive to macro news in its studied period. That
  contrasts with broader-sample findings about monetary conditions. Effects can
  depend on period, event and horizon; the app records event context instead of
  assuming that a particular inflation headline predicts a direction.
- **Attention and crypto-specific news:**
  [Liu and Tsyvinski's research](https://www.nber.org/papers/w24877) found momentum
  and attention effects in its sample. It does not validate our headline topic
  counts or a 15-minute trading rule. ETF/regulatory, security/outage, corporate
  treasury and liquidation topics are prospective hypotheses to test.

The [BEA calendar](https://www.bea.gov/news/schedule) listed GDP and Personal Income
and Outlays releases for November 25, 2026 at 8:30 AM Eastern (5:30 AM Pacific).
Calendar coverage is partial: BLS CPI/payroll and every Fed announcement are not
claimed as automatically covered. No published study establishes an edge for this app.

## Robinhood Gold

Robinhood documents Level II as Nasdaq securities order-book data, while Cortex
Digests provide synthesized stock/crypto market summaries. No Gold-only historical
BTC prediction or settlement-index training feed was verified from these published
features, so no private Gold data is claimed as a model input. Current summaries
would also need a historical, timestamped archive for valid model training.

Gold's documented event-contract benefit includes lower probability-weighted
commissions. The paper simulator still uses the visible, configurable 2-cent fee
assumption; it does not read or infer your actual account fees or Gold entitlements.
See [Level II coverage](https://robinhood.com/us/en/support/articles/level-ii-market-data/),
[Cortex Digests](https://robinhood.com/us/en/support/articles/cortex-digests/), and
[event-contract commissions](https://robinhood.com/us/en/support/articles/event-contracts-overview/).

Each minute's forecast is saved independently, with at most one simulated purchase
per contract across restarts or two watcher processes. The forecast, paper ledger,
signed draft and browser helper must agree on that minute's trained horizon.
Requests that finish after the grace window are
rejected. Once a model's most recent evaluation data is over seven days old, it
requires a refresh before considering new entries.

The simulator reads the public Kalshi order book, derives asks from opposite-side
bids, caps quantity at the top level's whole-contract size, checks quote freshness,
and subtracts the full simulated cost. These are indicative reference snapshots;
HTTP timestamps cannot prove an executable live exchange price. API caching,
network delay, queueing, and Robinhood pricing can affect actual fills.

Positions settle only when the reference API publishes a final binary outcome.
They stay pending through outages, provisional results or unfamiliar settlement
types. Restart the watcher to settle saved positions after downtime. No outcome
is inferred from Coinbase, and no open position is counted as a realized profit.

## Local files

| Path | Purpose |
| --- | --- |
| `main.py` | Command line entry point |
| `run.bat` / `preview.bat` | Desktop monitor / offline preview |
| `run-paper.bat` | Console paper monitor |
| `btc15/` | Public readers, model, simulator, review ledger and desktop UI |
| `handoff_extension/` | Optional Chrome/Edge signed-draft helper and setup guide |
| `config.json` | Simulation settings |
| `data/history.sqlite3` | Resumable public price/outcome cache |
| `data/bitstamp.sqlite3` | Independent public Bitstamp minute-bar cache |
| `data/bitfinex.sqlite3` | Third-venue minute bars and completed download ranges |
| `data/research.sqlite3` | Timestamped depth, trades, cross-venue prices, news, calendar and feed health |
| `data/feedback.sqlite3` | All monitored predictions paired with verified official outcomes |
| `data/feed_credentials.json` | Optional local data-access credentials; never shared or emailed |
| `artifacts/feedback/` | Mistake reports, shadow candidates and prospectively validated feedback weights |
| `data/paper.sqlite3` | Persistent simulated cash, orders and decisions |
| `minute_forecasts` table | Separate per-minute probability log, unaffected by the one-entry rule |
| `data/review.sqlite3` | Expiring drafts and manual-review handoff history |
| `data/quote_audit.sqlite3` | Prospective paired Robinhood quotes and later executable bids |
| `data/logs/review.log` | Rotating local monitor log |
| `artifacts/` | Real-data model, report and test predictions |
| `artifacts/demo/` | Separate synthetic smoke-test artifacts |
| `tests/` | Offline feature, timing, accounting and evaluation checks |

The starting balance is stored when the paper database is first created. Changing
`initial_paper_cash` later does not reset an existing account. There are no broker
API keys, passwords, wallet connections, broker logins or real order-submission code.

## Verification

```powershell
.\.venv\Scripts\python.exe -m unittest discover -s tests -v
.\.venv\Scripts\python.exe -m pip check

# Optional browser-helper DOM checks; development only, not needed to run the app:
npm install --prefix data/js-tests --ignore-scripts jsdom
node --test tests/handoff.test.cjs
```

Node.js is optional for running the app. It is needed for browser-signature
interoperability checks and the separate DOM tests. Model and paper-account tests
run in Python. No test submits a funded order or accepts a broker agreement.

## Public API references

- [Kalshi market data and outcome fields](https://docs.kalshi.com/api-reference/market/get-markets)
- [Kalshi reference series metadata](https://external-api.kalshi.com/trade-api/v2/series/KXBTC15M)
- [Kalshi archive cutoff](https://docs.kalshi.com/api-reference/historical/get-historical-cutoff-timestamps)
- [Kalshi archived markets](https://docs.kalshi.com/api-reference/historical/get-historical-markets)
- [Kalshi bid-only order book format](https://docs.kalshi.com/api-reference/market/get-market-orderbook)
- [Coinbase one-minute candle API](https://docs.cdp.coinbase.com/api-reference/exchange-api/rest-api/products/get-product-candles)
- [Bitstamp public OHLC API](https://www.bitstamp.net/api/)
- [CF Benchmarks index constituents](https://www.cfbenchmarks.com/blog/who-signs-the-price-the-cme-cf-real-time-indices-through-cfb-oracle)
- [How Robinhood event-contract pricing works](https://robinhood.com/us/en/learn/articles/how-event-contract-pricing-works/)
- [Robinhood's published agent tools](https://robinhood.com/us/en/support/articles/trading-with-your-agent/)

The Robinhood agent tool list checked for this project documents equities,
options and spot crypto; it does not document a prediction-contract integration
used by this program. Matching settlement descriptions do not establish identical
listings, quotes, fees or availability between Robinhood and Kalshi.
