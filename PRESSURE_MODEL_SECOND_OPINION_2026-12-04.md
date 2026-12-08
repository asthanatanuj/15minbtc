# BTC15 pressure model second opinion handoff

Please give an independent technical opinion on whether the recorded data below could support a separate model that detects buying or selling pressure before a meaningful Bitcoin move develops. Assess whether this would add information beyond price momentum and the project's existing models. Challenge the assumptions and recommend the smallest informative experiment if the idea has merit.

**Scope:** brainstorming and read-only review. Do not train models, edit code or configuration, change model pointers, restart collectors, alter running trials, or enable trading. The user wants a second opinion before deciding whether to implement anything.

Workspace: `C:\Users\prate\Desktop\15minbtc`.

The inventory below was measured from local databases around **December 4, 2026, 12:31-12:32 AM Pacific**. Collection was continuing, so counts are approximate snapshots of that time. No dedicated pressure model was trained in this discussion.

## User objective

The project monitors Bitcoin and 15-minute binary prediction contracts. The user wants to identify movement earlier, ideally before contract prices fully reflect it. They noticed the Bucko-Style Live Terminal's additional indicators and asked whether a separate model could learn from pressure developing before a move.

Three outcomes need separate evaluation:

1. Predicting a meaningful future move in underlying BTC.
2. Predicting a future change in a YES or NO contract's executable selling bid.
3. Predicting the contract's final settlement above or below its strike.

A useful BTC movement forecast does not automatically imply an attractive contract trade. Time remaining, current pricing, spreads, fees, execution delay, and settlement averaging affect the connection. In this project, the contract settlement models account for the final 60-second BRTI averaging window.

The working assessment from this discussion is that the recordings are sufficient for a modest exploratory test. Their short history and correlated observations leave reliable advance warning and profitability unresolved. Please evaluate that assessment independently.

## What the terminal adds

Main source: `btc15/bucko_chart.py`. Launcher: `run-bucko-chart.bat`.

The terminal displays:

- Coinbase 5-, 10-, and 15-second candles.
- Supply and demand zones derived from price swings, with touch counts and a weakening heuristic.
- Rejection wicks and three-candle fair-value gaps.
- Directional alignment across 15 seconds, 1 minute, 3 minutes, and 15 minutes.
- Rolling aggressive buy and sell dollar flow over 15, 30, and 60 seconds.
- A chop filter, recent range, directional efficiency, and room to the next opposing zone.
- Rule-based A/B/C signal grades and contract context, including strike distance and an averaging-aware fair-value estimate.

These zones are calculated from price history. They are not direct observations of all resting liquidity. Repeated touches weakening a zone is a strategy heuristic, not an established label of liquidity exhaustion.

Timing matters. Swing pivots are confirmed by a subsequent candle. The A/B/C grading logic uses the next candle's continuation. Historical markers therefore have confirmation times later than some of the price action they describe. A model intended to warn earlier would need features available before those confirmations, or would have to wait until the confirmations actually existed.

## Existing inputs and related models

Much of the terminal's underlying data already overlaps with experimental model inputs. The potentially new contribution is the representation of evolving pressure, its interaction with price response and nearby structure, and a different prediction target.

| Component | Existing behavior | Relevant files |
| --- | --- | --- |
| Main minute settlement model | Completed minute candles, distance to target, returns, volatility, multiple timeframes, and cross-venue context | `btc15/features.py`, `btc15/model.py` |
| Fast challenger | Settlement-probability correction using 10/30/60-second returns and signed trade flow, trade counts, book imbalance, microprice, spread, cross-venue agreement, and BRTI context | `btc15/lead_features.py`, `btc15/lead_learning.py` |
| INDEX+QUEUE | Averaging-aware BRTI settlement baseline with learned corrections from trade flow, price changes, depth, microprice, and batched queue-flow imbalance | `btc15/index_queue.py`, `INDEX_QUEUE.md` |
| Contract direction models | Separate 2- and 3-minute contract-bid direction forecasts using quote history and BTC/index/flow context | `btc15/contract_direction.py`, `RESALE_MODEL.md` |
| Resale enrichment experiment | Matched comparison of price-only models against added BRTI, volatility, depth, microprice, and 10/30/60-second trade pressure | `btc15/resale_enrichment.py` |

Please assess the incremental value of a dedicated pressure model relative to these existing inputs and objectives.

## Recorded data available

The following counts come from read-only SQL queries, not estimates based on database file size.

| Dataset | Observed quantity and coverage |
| --- | --- |
| Individual Coinbase executed trades | About **13.43 million** records, beginning November 25 at approximately 3:06 AM Pacific |
| Coinbase microstructure summaries | About **709,000** snapshots; median interval approximately **1.03 seconds** |
| Fresh summaries with valid 60-second trade coverage | About **706,000** snapshots, representing approximately **202 hours** of qualifying adjacent observations |
| Fresh summaries with trade coverage and valid 10/30/60-second queue-flow coverage | About **285,000** snapshots, representing approximately **80 hours** of qualifying adjacent observations |
| Queue-flow history | First qualifying observations around **November 29 at 9:54 PM Pacific** |
| BRTI samples | About **707,000** raw records; availability timestamps must be checked before historical use |
| Additional exchange quotes | Roughly **146,000 each** for Bitstamp, Bitfinex, and Kraken |
| Prediction-contract quotes | About **97,000** records across **770 distinct contracts** |

The history extends through approximately December 4 at 12:32 AM Pacific. It spans roughly nine elapsed days, with a shorter queue era. There were **75 gaps longer than five seconds** in the microstructure stream; the largest was approximately **9.86 hours**.

The coverage audit counted adjacent qualifying snapshots separated by no more than five seconds. It checked reported coverage flags and basic source-time freshness. Its clock-skew allowance was the collector's existing range of two seconds ahead to five seconds behind receipt. Final modeling should apply explicit event-time and receipt-time rules and handle skew consistently.

These counts are not counts of independent pre-move episodes or final labeled training examples. They do not certify matched future prices, executable contract depth, or fills. Dense neighboring snapshots and overlapping rolling windows describe many of the same market events.

### Storage and timing

`data/research.sqlite3` contains:

- `trades`: `venue`, `trade_id`, `event_at`, `received_at`, `price`, `size`, `taker_side`.
- `samples`: `source`, `sample_id`, `event_at`, `available_at`, JSON `payload`.

For `source='coinbase_micro'`, the payload includes midpoint, spread, top-ten-level dollar depth and imbalance, microprice offset, best bid/ask size, 10/30/60-second trade counts, signed trade imbalance, price returns, coverage flags, and newer batched BBO queue-flow statistics. Individual trade records allow dollar pressure to be reconstructed from price times size.

`data/lead.sqlite3` contains timestamped contract quotes, fast prediction receipts, quote pairings, and official outcomes. `data/history.sqlite3` contains longer minute-candle and market metadata history. Historical candles cannot recreate missing order-book states.

Historical BRTI recovery preserves actual receipt time. An observation received after a hypothetical decision cannot become an input merely because its event timestamp is earlier.

### Recording resolution

The Coinbase collector maintains an order book in memory, processes public 50-millisecond L2 batches, and persists summaries approximately once per second. It stores individual executed trades, but does not persist every raw L2 update or a complete history of individual orders and cancellations in these research tables.

Queue-flow statistics describe net changes between batches. Intermediate events are hidden, and a shrinking queue cannot always be attributed to a specific cancellation or execution. This supports investigating pressure over tens of seconds; it does not provide a complete event-level dataset for millisecond trading research.

Sources: `btc15/microstructure.py`, `btc15/order_flow.py`, `btc15/research_store.py`.

## Evidence from earlier experiments

**Contract movement prediction has shown some historical skill, with overconfidence.** The saved 2- and 3-minute direction models scored approximately **60.15% and 60.75%** direction accuracy across 78 historical test contracts. Predictions scored at least 80% were correct only **67.74% and 74.05%**, respectively. These correlated historical results do not establish reliable 80% probabilities or profitability.

Source: `RESALE_MODEL.md`, with the run under `artifacts/contract_direction_runs/20261202T052413Z/`.

**Adding BTC/index/flow inputs has already produced mixed results.** The resale enrichment comparison used 12,090 matched rows, including 73 historical test markets. Its validation process retained the unchanged-bid control. Some enriched historical test slices were positive, with material sensitivity to missing exits and execution assumptions. Describe this as inconclusive evidence of incremental value rather than universally negative results.

Source: `artifacts/resale_enrichment_runs/20261202T041559218214Z/report.json`.

**The tested Bucko breakout trading rules lost money after modeled costs.** The December 3 findings report losses of roughly **$213-$298** across scenarios using 147 simulated trades over nine UTC days. Those results concern a particular breakout/continuation strategy and exit policy. They are not a direct test of a dedicated model trained to recognize pressure before movement begins.

Source: `PROFITABILITY_FINDINGS_2026-12-03.md`, `btc15/bucko_backtest.py`.

The dates above have been examined in earlier research. A new historical split on those dates would remain development evidence. Newly recorded days would be needed for a genuinely prospective test.

## Hypotheses for an exploratory pressure model

The proposed question is: **Do changes in observed pressure contain useful information about a subsequent meaningful move, beyond recent price movement alone?**

Possible inputs, subject to selection and testing, include:

- Increasing signed trade pressure and its persistence across recent observations.
- Queue-flow changes relative to displayed depth.
- Pressure increasing while price remains relatively stable.
- The price response to comparable buying or selling pressure, including possible absorption.
- Spread and depth changes accompanying pressure.
- Agreement or disagreement across exchanges, with feed latency accounted for.
- Distance to already confirmed zones and recent directional efficiency.

For example, strong buying accompanied by repeated replenishment of sell liquidity could have a different implication from strong buying accompanied by shrinking sell liquidity. That is a hypothesis to evaluate, not a deterministic trading rule or an observation of hidden participants' intentions.

A possible initial output is the probability of an upward move, downward move, or no meaningful move within one fixed horizon. A candidate horizon is 30 or 60 seconds, using 30-120 seconds of preceding context. Neither the horizon nor the movement threshold has been selected. Please recommend an explicit target and distinguish predicting movement onset from predicting continuation of a move already underway.

The initial discussion favored a regularized, low-complexity model and a small feature set. Please assess whether that is appropriate for the effective sample size.

## What would make the test informative

A useful comparison would evaluate price/momentum alone, added trade/depth pressure, and added queue-flow dynamics on identical eligible examples and periods. Queue availability changes the cohort, so any incremental queue comparison needs a control on that same shorter history.

Features must precede the decision. Future observations can define labels, but cannot enter normalization, features, zone confirmation, or sample selection. Include quiet periods, false pressure signals, and reversals. Training only on windows preceding successful moves would distort the task.

Use chronological evaluation with enough separation for both feature lookbacks and future labels. Group overlapping observations when scoring uncertainty and count distinct move episodes. Report false alarms, calibration, useful warning time, and performance relative to momentum. Lowering a confidence threshold or updating more frequently is not evidence of added predictive information.

If there is a repeatable BTC signal, a separate analysis would test contract-bid responses using quotes available after the forecast, execution delay, spreads, fees, and observed coverage. Public displayed quotes alone do not establish fills or available size.

## Questions for Claude

1. Is this a useful separate learning problem, given the existing fast, queue, and contract-direction models? What would the proposed model learn that they do not already test?
2. Does approximately 202 hours of trade/depth history and 80 hours of queue history support a meaningful first test? Which horizon and model complexity are defensible?
3. What precise target best distinguishes pressure before a move from ordinary momentum or confirmation after the move starts?
4. Which small set of recorded features is most promising, and which terminal indicators appear redundant or delayed?
5. What chronological comparison, baselines, episode definitions, and fresh-data requirements would make a positive result credible?
6. Which failure modes are most likely: insufficient independent events, aggregation, timestamp problems, overfitting, rapidly fading information, or a weak link to contract prices?
7. Would you proceed, simplify the idea, or postpone it? If the current data are insufficient, identify the specific missing field or coverage that would change your judgment.

Please give a candid recommendation with a minimal experiment outline and clear criteria for deciding whether further work is worthwhile. Keep this response advisory; no implementation or live changes are requested.

Optional background: [Cont, Kukanov, and Stoikov on order-book events and price impact](https://arxiv.org/abs/1011.6402) and [Gould and Bonart on queue imbalance and the next price change](https://arxiv.org/abs/1512.03492). These studies motivate questions about pressure; their equity datasets and horizons do not establish an advantage for this BTC application.
