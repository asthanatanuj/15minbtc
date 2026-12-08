# BTC15 Tardis training continuation handoff

Continue the existing BTC15 pressure-model research. Finish obtaining permitted historical samples, retrain the research bot, test it, and report results. Do not deploy it or enable trading.

## Workspace and usage rules

Project: C:\Users\prate\Desktop\15minbtc

Python: C:\Users\prate\Desktop\15minbtc\.venv\Scripts\python.exe

Shell: PowerShell. User timezone: America/Los_Angeles. Prepared December 4, 2026.

- Reuse code, downloads, feature caches, and baseline datasets.
- Calculate with scripts and return compact summaries.
- Limit numerical processing to two CPU threads.
- Avoid broad parameter searches, repeated retraining, extra agents, and unnecessary internet research.
- Do not read credential files or print secrets. No paid purchases or subscriptions are authorized.
- Keep collectors and trials running. Do not change active model pointers, configuration, trading settings, or ledgers.
- Preserve unrelated edits and untracked files. Do not reset or clean the repository.

## Objective

Determine whether additional historical Coinbase order-book and trade-pressure data improve BTC movement prediction over the next 60 seconds, prediction of binary-contract selling bids about 120 seconds later, and warnings before meaningful movement.

The original experiment and a subsequent partial retraining did not demonstrate an edge. The intended full historical-data experiment remains unfinished.

## Relevant code and artifacts

Paths in this section are relative to the project root.

- btc15/tardis_coinbase.py: downloads, archive parsing, feature reconstruction, retraining, reporting.
- btc15/terminal_pressure.py: original causal terminal replay, features, estimators, metrics, and trading simulation.
- btc15/terminal_pressure_audit.py: verification and interpretation of accounting.
- tests/test_tardis_coinbase.py and tests/test_terminal_pressure.py: related tests.
- artifacts/terminal_pressure_runs/20261204-pressure-v1/: original baseline, including dataset.joblib, models.joblib, protocol.json, report.json, results.txt, and verification.json.
- artifacts/terminal_pressure_runs/20261204-tardis-v1/: already-scored partial archive retraining, trained models, protocol, report, results, predictions, and verification.
- data/external_tardis_coinbase/: raw downloads, metadata, partial files, compact features, manifest.json, and transfer_limit.json.
- data/research_tools/tardis_runtime/: isolated Polars 2.2.0 installation. numerical_runtime() loads it and limits threads. Do not reinstall just because an ordinary import outside that helper fails.

The latest saved JSON reports are authoritative. PRESSURE_MODEL_SECOND_OPINION_2026-12-04.md is an older brainstorming handoff that predates the training.

## Requested downloads and current blocker

Requested: first UTC day of each month from January 2025 through December 2026 inclusive. These are 24 sample days spanning two years, not two continuous years.

For each date, obtain Coinbase BTC-USD trades and book_snapshot_25:

    https://datasets.tardis.dev/v1/coinbase/{data_type}/{YYYY}/{MM}/01/BTC-USD.csv.gz

The endpoint initially served free samples anonymously, then returned:

    HTTP 429
    {
      "code": 277,
      "message": "This account has reached its data transfer limit.",
      "retryAfterSeconds": 2590867
    }

This is a transfer-quota block, not an ordinary short request-rate limit. The response and reset timestamp are saved in data/external_tardis_coinbase/transfer_limit.json.

Do not repeatedly retry or bypass limits through account rotation, proxies, or other identities. Resume only after reset or legitimate authorized access with sufficient allowance. Do not simply delete the guard to force requests.

The downloader uses bounded 8 MiB HTTP ranges, validates Content-Range, preserves partial files, and saves SHA-256 metadata for completed files. Whole-file requests stalled; ranged requests worked. HEAD responses were sometimes inconsistent with successful ranged GETs.

## What downloaded

11 of 48 files completed, totaling 515,997,841 bytes:

- Trades for January through October 2025.
- One complete book_snapshot_25 file for February 1, 2025.

Additional partial books:

- January 1, 2025: 316,669,952 compressed bytes.
- March 1, 2025: 83,886,080 compressed bytes.

complete_prefix() recovered complete decoded CSV rows from those prefixes and wrote valid derived .prefix.csv.gz files. These remain partial days. Original .part files were preserved for resumption.

| Date | Book coverage | Decisions | Valid queue hours |
| --- | --- | ---: | ---: |
| 2025-01-01 | Partial | 1,052 | 9.8725 |
| 2025-02-01 | Complete file | 2,130 | 22.0722 |
| 2025-03-01 | Partial | 274 | 2.5786 |

Total: 3,456 external training examples and 34.5233 valid queue hours.

Inventory actual files and metadata. manifest.json may be incomplete because the downloader was interrupted; the latest retraining report contains an accurate inventory at preparation time.

## Implementation details that matter

1. RUN in btc15/tardis_coinbase.py points to the already-scored partial run. train_models() refuses to overwrite its report. Add a --run argument or another clean destination mechanism before the next fit. Preserve both existing runs.
2. Feature-cache invalidation needs improvement before resumption: build_features() currently reuses any existing per-date cache. When a complete January or March book arrives, rebuild its partial feature table. Prefer source fingerprints, coverage, and feature-version metadata.
3. Trade-only dates were cached but not used to invent books or midpoint labels. Do not fabricate book depth, broker quotes, BRTI, or fills.
4. Top-25 snapshots are projected to top-ten depth, reduced to causal 50ms endpoints, and sampled approximately once per second. Vendor cadence differs from local full-book batching; native update-count features are excluded from the shared model.
5. Preserve event and arrival timestamps. Do not introduce future information, bridge missing monthly dates, or use unconfirmed chart signals.

## Model design

The original terminal model has 241 inputs. The archive/shared classifier uses 205 compatible inputs, excluding absent broker/index/cross-exchange fields and unmatched native update counts.

Three fixed classifier comparisons:

- local_shared: original local training examples with shared inputs.
- external_only: available archive examples.
- pooled: archive plus original local training examples.

Use the existing shallow boosting configuration:

    max_iter=100
    max_depth=3
    max_leaf_nodes=8
    min_samples_leaf=100
    l2_regularization=10
    early_stopping=False
    random_state=17

No broad parameter sweep. Weight examples so each 15-minute window contributes equal total training weight.

Target: next-60-second midpoint return classified DOWN, FLAT, or UP. The meaningful-move threshold is max(2 basis points, half the past-15-minute estimate of 60-second volatility).

Temperature calibration uses validation only.

The contract bot uses real local quote labels and receives three extra probabilities from the external-only classifier. Two regressors predict YES and NO bid changes 120–130 seconds after the decision.

**Critical:** contract-training inputs use RAW external probabilities with temperature=1. In the partial run, reported classifier calibration used later local validation. Feeding those calibrated probabilities into earlier contract-training examples would introduce future-label influence. The saved bundle records contract_external_temperature=1.0.

## Validation

Reuse the original local partitions and three-hour embargoes from the baseline dataset.

- Local validation starts December 1, 2026, 00:00 UTC.
- Local historical test starts December 2, 2026, 12:00 UTC.
- Saved test ends approximately December 4, 2026, 19:19 UTC.

These local dates have already been examined. Results on them are historical development evidence, not an untouched prospective test.

If the intended archive becomes available:

- External training: January 2025–September 2026 monthly sample days.
- External validation: October 1, 2026.
- External test: November 1, 2026.
- Exclude the December 1 archive sample from fitting because it overlaps local validation.

Evaluate the chronological November external test using external_only. A pooled model trained on later November local data cannot claim the earlier November archive date as a chronological future test.

Keep the early-warning rule fixed: directional probability at least 60%, preceding 30-second movement below half the meaningful threshold, and a 60-second cooldown.

## Simulation accounting

Reuse existing assumptions:

- Independent $10 whole-contract budgets and one entry per contract.
- Five-second delayed entry plus a fixed fifteen-second stress.
- Buy ask, sell later bid.
- Existing Gold fee assumptions and one cent adverse slippage per leg.
- Spread at most five cents, ask below 90 cents, and two-cent predicted net buffer.

Separate economical simulated sales, uneconomical exits assigned zero recovery, and missing exits with explicit bounds.

The original simulation's completed count includes observed uneconomical exits assigned zero recovery. Do not describe those as verified sale fills. Public quotes do not establish size or actual execution.

## Results already obtained

Partial pooled fit: 17,713 examples, including 3,456 external examples.

Same local historical test: 6,386 forecasts across 221 windows.

| Model | DOWN/FLAT/UP accuracy |
| --- | ---: |
| Local shared-feature control | 39.35% |
| External only | 32.71% |
| Pooled | 39.64% |
| Original 241-input bot | 40.66% |

No qualifying early warnings.

Partial retrained contract bot, five-second entry delay:

- 13 entries.
- Four economical simulated sales: -$30.26.
- Six uneconomical exit quotes: assumed zero-recovery loss -$59.73.
- Three missing exits.
- All-entry zero-recovery bound: -$119.95.

This did not demonstrate an edge. Do not repeat the unchanged partial fit or tune thresholds against these already-seen results.

18 related tests passed. Reloaded classifiers, contract predictions, accounting, and protected-file hashes were verified.

## Preserve unrelated work

Existing unrelated manual-paper-desk changes include:

- btc15/terminal_chart.py
- btc15/manual_paper.py
- tests/test_manual_paper.py

Pressure research files are also untracked. Untracked does not mean disposable. Inspect git status before edits and preserve staging and unrelated work.

## Next actions

1. Read targeted code, saved reports, quota record, and actual cache inventory.
2. Establish whether legitimate download access is now available. If still blocked, do not hammer the endpoint or rerun the completed partial fit. Report the blocker and make only useful resumability/preparation improvements.
3. When permitted, resume missing files and validate integrity.
4. Refresh partial or stale feature caches, retaining compact reusable tables.
5. Freeze a new output directory and protocol before fitting.
6. Run the small declared comparison once with chronological separation.
7. Verify model reload, accounting, source completeness, and unchanged live files.
8. Report downloaded dates, added training hours, performance against controls, early warnings, simulation assumptions, missing data, and artifact paths.

## Commands

Run from the project root.

    & "C:\Users\prate\Desktop\15minbtc\.venv\Scripts\python.exe" -B -m unittest tests.test_tardis_coinbase tests.test_terminal_pressure

Existing stage commands, only after resolving access and output-directory issues:

    & "C:\Users\prate\Desktop\15minbtc\.venv\Scripts\python.exe" -B -u -m btc15.tardis_coinbase download
    & "C:\Users\prate\Desktop\15minbtc\.venv\Scripts\python.exe" -B -u -m btc15.tardis_coinbase features
    & "C:\Users\prate\Desktop\15minbtc\.venv\Scripts\python.exe" -B -u -m btc15.tardis_coinbase train
