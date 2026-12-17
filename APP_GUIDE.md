# Welcome to BTC Workspace

BTC Workspace brings the BTC15 research platform, Terminal chart terminal, manual paper desk, contract resale outlook, and BTC1H advisor into one local browser app.

## Open your workspace

Double-click **run.bat**. The browser opens at http://127.0.0.1:8787. Keep the server window open; use **Stop workspace** in System & help or press Ctrl+C in that window to stop it. Opening the launcher again returns to the running app.

Double-click **preview.bat** for the complete, clearly labeled synthetic preview at http://127.0.0.1:8788. Preview trades use a different account from live-market paper trades.

For a new installation, install Python 3.11 or newer and run **setup.bat** once. Setup installs the pinned dependencies. Live prices and manual paper trading work without trained models. Setup does not download years of research data or start training automatically.

In a linked Git worktree, the launcher automatically finds the original checkout's Python environment and recordings. There is no need to duplicate large databases or models.

Sign in as **admin** using the random hexadecimal password saved locally in `data/unified/admin-login.txt`. Sessions expire after 12 hours; **Sign out** ends the current session. Live and synthetic preview keep separate browser sessions.

Additional logins can be provisioned locally with `python -m btcdesk.auth --add-user USERNAME`. Enter the password twice at the hidden prompts, then restart the workspace. Existing accounts are preserved, and additional passwords are stored only as salted hashes in the private, Git-ignored account file. Accounts share the existing workspace and app permissions.

For a public HTTPS address without a hosting subscription, see [remote access](REMOTE_ACCESS.md). Tailscale connects to the app on this PC, so the PC must remain powered on, awake, and online. The guide compares Vercel's free quotas, explains market API traffic and bandwidth, and describes setup and shutdown.

## Find your way around

| View | What you can do |
| --- | --- |
| Overview | Follow BTC spot, the latest current minute forecast, hourly direction, trade pressure, and data status. |
| Live terminal | The complete original Terminal chart: 5/10/15-second candles, labeled A/B signals and optional C grades, FVGs, 15m-bias filtering, supply/demand and SR/DR rejection zones, contract/BRTI analytics, four-timeframe alignment, 15/30/60s pressure, chop gate and zone room. Wheel to zoom, drag to pan, and select Follow Live to reset. Contract resale research remains below the chart. |
| One-hour outlook | Read BTC direction to the hourly close and compare the current strike ladder with the frozen BTC1H model. |
| Paper portfolio | Review a simulated purchase, sell an open position, add simulated funds, and export the complete order history. |
| Research library | Search model guides and saved results, inspect structured JSON, preview HTML reports, and download originals. |
| System & help | Check recorded feed freshness, model availability, storage folders, and operating guidance. |

The moon/sun button changes the theme. The layout also adapts to narrow windows. Display timestamps use the browser's local timezone, shown at the bottom of Overview.

## Read the numbers

YES is an estimated settlement at or above the current target. NO is below. Model probabilities and contract asks answer different questions: asks are executable purchase prices before fees, shown in cents.

The minute model predicts the current 15-minute contract's official settlement, which uses the settlement index and its averaging rules. Short-term chart signals describe confirmed market structure. The resale model predicts contract selling-bid direction. The hourly advisor separately estimates BTC direction and each hourly strike's settlement probability.

Live Terminal uses the original Terminal renderer, controls, panels, and calculation engine, with presentation overrides for the workspace themes. S/D mark supply/demand; SR/DR mark wick-rejection zones. Zone labels retain touch counts, origins, full high/low bands, and weakened-zone stroke styles. The original high-theta/stretch, expensive-ask, fresh-zone-block and stale-feed warnings, fair-vs-ask comparisons, and +10c/+15c limit-exit guide are retained. Show C Signals and Require 15m Bias are independent filters. The chart starts with 85 visible candles and polls every 1.5 seconds, matching the standalone terminal.

An older frozen model can continue in research mode and is labeled in Workspace pulse. A current observation is not proof of model accuracy or trading profitability. The library retains the original experiments and findings.

Freshness is checked independently. Old, future-dated, expired, or mismatched minute forecasts are excluded from current probability cards. Hourly estimates older than 150 seconds are labeled delayed. Missing inputs remain explicit. Some feeds are optional or require the original configured collector and provider entitlement.

## One-minute strike calls

Live terminal includes a **BTC15 · 60-second call** panel using the retrained original multiscale features. UP is correct when Coinbase BTC-USD is at or above the active strike 60 seconds after the call. DOWN is correct when it is below. The call and its deadline stay fixed across chart refreshes. Missing endpoint observations remain unscored.

The panel shows both probabilities, the original 15-minute settlement probability, historical accuracy alongside the current-side baseline, and the accumulated live score. Feedback is stored separately in `data/unified/strike-minute-feedback.sqlite3`. Model weights stay fixed while feedback accumulates.

The Desktop **Start Bucko Tracker** launcher records these calls with frozen chart conditions. Open **terminal-tracker** in **Research library**, or its saved `data/reports/bucko-tracker/live.html` report in the original project, to compare individual Bucko indicators, pairs, triples, broader bundles and the original strict setup. It shows call retention and accuracy, controls for model confidence and strike distance, and freezes a small shortlist after a 24-hour discovery period for a separate 24-hour forward check. Full definitions and results are exported beside the report. Existing raw collectors remain paused.

Use `run.bat --no-background-research` to run the chart and strike calls with the older minute/hourly research recording paused. Current chart inputs are held in memory. The source model and detailed experiment report are located under `artifacts/strike_minute/` in the original recordings workspace.

## Practice a paper trade

For the fixed three-filter strategy, the Desktop **Start Combo Paper Test** launcher runs a separate 24-hour forward simulation. Open **combo-paper** in **Research library** to compare its $300 virtual account with a separate model-alone account. It buys one contract at the ask, targets a sale at the original call's +60-second deadline at the bid, and records reaction time, fees, skipped entries, missing/late exits and net P&L. Its ledger is `data/unified/combo-paper.sqlite3`; it does not use the manual paper balance below. The original project's `COMBO_PAPER_TEST.md` gives the complete rules and execution assumptions.

The app creates a separate $300 simulated account. Choose YES or NO, enter a whole quantity, and select **Review paper trade**. Review the side, quote, fee, and total; confirm to record the simulated purchase. Use **Sell** on a position to review an exit at the current bid.

The server rechecks the contract, quote age, closing time, price, displayed depth, and simulated cash. If the price moves against the reviewed price, review again. Fees use the existing manual paper ledger's rounded Kalshi-direct assumption. Fills are hypothetical and limited by displayed top-of-book size; they are not exchange orders or a market-impact simulation.

Pending positions are checked for verified official settlement while the app runs, including after restart. When no fresh matching bid is available, positions display **Entry cost** instead of a live valuation. Deposits are tracked separately from P&L. **Export history** includes all recorded orders, even though the screen shows the most recent 40.

## Existing data and separate storage

The app detects data/research.sqlite3 in its own checkout first. In a linked worktree, it otherwise finds the original checkout through Git's common directory. You can choose an explicit source folder:

    python -m btcdesk --source-root C:\path\to\original-project

The source folder should contain data/ and artifacts/. It is read-only to the unified services. Your original collectors, trials, active model pointers, settings, credentials, notifications, and ledgers are not replaced.

App-owned files are under data/unified/ in this checkout:

- paper.sqlite3: live-market manual paper account.
- demo-paper.sqlite3: separate synthetic preview account.
- hourly-context.sqlite3: newly polled public hourly context.
- minute-forecasts.jsonl: independent minute forecasts created when the original collector has no current forecast.
- app.log: service diagnostics.

Change this destination with --state-dir or BTC_DESK_STATE. Change the source with --source-root or BTC_DESK_SOURCE. These folders are shown under System & help. Do not place the state folder over a legacy ledger directory.

The app reuses current recorded minute forecasts. Otherwise it runs the existing frozen minute model using completed public candles and the same validated feature schema. It never trains or promotes a model from the browser. Independent forecasts are recorded separately from original prospective trials.

## Models and original research tools

Existing artifacts are reused in place. The minute model belongs at artifacts/minute_model.json; the hourly bundle at artifacts/btc1h/model_bundle.joblib; contract resale uses artifacts/contract_direction_display.json and its referenced bundle.

If you have no model, the relevant card explains what is missing. You can still use live prices, the chart, manual paper trading, and the library. Use the original research workflow when you deliberately want to build models:

    python main.py setup
    python -m btc1h.history_loader
    python -m btc1h.features
    python -m btc1h.models
    python -m btc1h.backtest

These commands can download substantial history or fit models; inspect each command's --help and the original research documentation first. Original BTC15 commands such as watch, status, feed-status, report, fast-report, fetch, train, dashboard, and demo remain available through main.py.

The standalone chart, shadow recorder, and resale programs also remain available:

    python -m btc15.terminal_chart
    python -m btc15.late_window_shadow
    python -m btc15.resale_ui

The original platform's full documentation is preserved in LEGACY_README.md. The original desktop can be opened with run-legacy-desktop.bat. The original setup and preview scripts are retained as setup-legacy.bat and preview-legacy.bat. Existing standalone launchers remain in the repository; they require a local .venv as before.

Pressure-model reconstruction and training modules are included as research tools. Their reports and historical handoffs are searchable in the library. They are not automatically fitted or activated. Optional archive-processing dependencies are listed in requirements-research.txt. Existing isolated Polars installations are reused from the source checkout.

## Troubleshooting

- **Port in use:** run python -m btcdesk --port 8790. A second workspace launcher reopens the same mode on its current port; live and preview modes use different default ports.
- **No current forecast:** check System & help for model and input status. Minute forecasts require enough continuous completed multi-venue history. The app retries missing public inputs.
- **Hourly outlook waiting:** the advisor requires a trained bundle and at least three continuous days of completed minute candles. Provider failures are retried automatically.
- **No feed status:** the original recorder may be closed or unconfigured. This app can still fetch public spot trades and contract quotes. The original index and research collectors have their own startup workflow.
- **Paper button disabled:** check quote freshness, contract availability, quantity, displayed depth, and cash.
- **Connection interrupted:** the interface marks its data delayed and disables paper submissions while reconnecting. Restart run.bat if the server stopped.

## Branch preservation

Work was consolidated on codex/unified-btc-workspace in a separate linked checkout. The source branch tips were main at 7fc4d77, the source research snapshot at 5a79492, and 1hbtc at e5242d0. Both newer branches descend from the same BTC15 platform; the consolidation merges their histories. Copies of the existing uncommitted pressure-research modules and tests are included on the consolidated branch. The original working directory and its uncommitted files stay in place.

The nine original uncommitted research files are also committed verbatim on codex/preserved-pressure-research, before integration changes. This snapshot was created with a separate Git index, leaving the original working tree and staging area untouched.
