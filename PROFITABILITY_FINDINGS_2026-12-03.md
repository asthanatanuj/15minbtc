# BTC15 Profitability Investigation & Strategy Report

**Date:** December 3, 2026 (Pacific Time)
**Source research snapshot:** `5a79492`
**Scripts & Tests:** [btc15/terminal_backtest.py](file:///C:/Users/prate/Desktop/15minbtc/btc15/terminal_backtest.py), [btc15/profitability_audit_2026_12_03.py](file:///C:/Users/prate/Desktop/15minbtc/btc15/profitability_audit_2026_12_03.py), [tests/test_terminal_backtest.py](file:///C:/Users/prate/Desktop/15minbtc/tests/test_terminal_backtest.py), [tests/test_profitability_audit.py](file:///C:/Users/prate/Desktop/15minbtc/tests/test_profitability_audit.py)
**Scope:** Strictly offline, read-only (`?mode=ro`) evaluation against recorded Coinbase trades/BRTI/microstructure (`data/research.sqlite3`), Kalshi quotes/outcomes (`data/lead.sqlite3`, `data/history.sqlite3`), legacy paper ledger (`data/paper.sqlite3`), and the running settlement trial (`data/uncertainty_trials.sqlite3`). Protected files (`config.json`, `artifacts/uncertainty_trial.json`, `artifacts/uncertainty/model.json`, `artifacts/index_queue/model.json`) and live collectors were not modified.

---

## 1. Executive Summary

1. **Every short-horizon scalping and early/mid-window strategy tested lost money net of costs:**
   - **terminal 10s breakout scalping (`+8¢..+15¢` resting limit exits, 147 trades, 9 UTC days):** Lost **`-$212.98` to `-$298.21`** across all venues (`65.3%–73.5%` win rate; unfilled limits settled mostly at `$0` for `-$9.80` average loss vs. `+$0.78–+$2.86` average win).
   - **Coinbase microstructure impulse scalping (`flow_imbalance`, `book_imbalance_10`, `return_10s_bps`, 221 trades):** Lost **`-$335.46` to `-$383.66`** even with a 2-second delay and `$0` maker limit exits.
   - **Static `$0`-fee maker passive bidding (`prob - margin`):** Positive in the first chronological half (`H1`) but collapsed in `H2` (`-$52.13` to `-$218.46`) from adverse selection on stale resting quotes.
   - **Legacy 270-trade paper ledger (`data/paper.sqlite3`):** Lost **`-$939.26`** (`-$608.37` gross before `$330.89` fees), concentrated in `>= 80¢` entries (`-$963.64` across 233 trades vs. `+$24.38` across 37 entries `< 80¢`).
   - **Live `uncertainty-2026-11-30-v1` trial (`data/uncertainty_trials.sqlite3`):** `baseline` is **`-$223.30`** combined across `d5/d15/d30`; newer models (`index_queue`, `uncertainty`, `gaussian_index`) have small sample sizes (`2–9` trades each) and range from `-$13.22` to `+$3.87`.
   - **Early/mid-contract `average_moments` entries (`> 90s` before close):** Negative in every 30-second window from `75s` to `240s` before close (`-$15.50` to `-$56.62`).

2. **One genuine structural profit mechanism exists in the data — Late-Window BRTI Averaging (`[30, 90]s` before close, held to official settlement):**
   - **Mechanism:** `KXBTC15M` settles on the 60-second simple average of CF Benchmarks BRTI (`h = 60s`), not spot-at-close. In the final `[30, 90]s` before close, `average_moments` ([btc15/settlement_research.py](file:///C:/Users/prate/Desktop/15minbtc/btc15/settlement_research.py)) captures both the pre-window variance collapse (`tau - 2h/3` instead of `tau`) and the partially locked-in `observed_integral` inside the final 60 seconds (`tau^3 / (3h^2)`).
   - **Controlled A/B Proof (`[30, 90]s`, Kalshi Direct, 5s delay):** Replacing `average_moments` with naive spot-at-close variance (`sigma^2 * tau`) drops performance from **`+$103.13` (`87.7%` win rate, `p = 0.0054`, `H1 = +$67.74`, `H2 = +$35.39`)** down to **`+$11.59` (`-$17.55` ex-largest-winner, `69.2%` win rate, `p = 0.5005`)** — and at 2s delay `naive_spot` is **`-$7.21`** (`H1 = -$3.11`, `H2 = -$4.10`).
   - **With post-delay no-deterioration recheck (`rc >= 0.03` after 5s fill delay, `sd=1.028` from `artifacts/uncertainty/model.json`):**
     - **Polymarket US API (70% rebate promo):** `20` trades (`8` UTC days), `18W / 2L` (**`90.0%`** vs. `70.65%` avg ask, `p = 0.0404`), **`+$62.45`** (`+$48.42` ex-largest-winner), max drawdown `$14.82`, **`H1 = +$31.67`**, **`H2 = +$30.78`**.
     - **Kalshi Direct (`0.07` taker, 1-leg settlement):** `19` trades (`8` UTC days), `17W / 2L` (**`89.5%`** vs. `70.84%` avg ask, `p = 0.0541`), **`+$51.12`** (`+$37.94` ex-largest-winner), max drawdown `$14.00`, **`H1 = +$22.87`**, **`H2 = +$28.25`**.

3. **Important Honesty Caveat (Not Yet Ready for Unattended Funded Capital):**
   - Public polled quotes (`lead.quotes`) do **not** confirm executable order-book depth/size in the final 30–90 seconds.
   - The strict recheck subset (`19–24` trades over 8 days, ~2.5–3 trades/day) is still a modest sample and `[30, 90]s` was identified from this 8-day dataset, so it must pass a **fresh prospective live order-book test** before funded deployment.

---

## 2. Why Earlier Approaches Failed

| Strategy / Dataset | Sample & Span | Win Rate | Net P&L | Ex-Largest Winner | Failure Mode |
| --- | --- | ---: | ---: | ---: | --- |
| Legacy Paper Ledger (`paper_orders`) | 270 trades (`>=80¢`: 233) | 82.6% | `-$939.26` | — | Pays `86.2¢` avg on `>=80¢` entries that win only `81.1%` of contracts (`-$608.37` gross, `$330.89` fees). |
| Terminal 10s Breakout Scalp (`kalshi_direct`, `+12¢`) | 147 trades, 9 UTC days | 69.4% | `-$237.01` | `-$243.06` | `+12¢` limit fills win `+$2.00` avg; 30.6% unfilled scalps settle mostly at `$0` (`-$9.80` avg). |
| Terminal 10s Breakout Scalp (`polymarket_us_api_promo`, `+12¢`) | 147 trades, 9 UTC days | 69.4% | `-$212.98` | `-$219.65` | Even 70%-rebated entry + `$0` maker exit cannot overcome sub-minute mean reversion. |
| Terminal 10s Breakout Scalp (`robinhood_gold`, `+12¢`) | 147 trades, 9 UTC days | 69.4% | `-$285.63` | `-$290.02` | Double taker fees (`2¢/leg`) destroy thin scalp margins. |
| Coinbase Micro Impulse Scalp (`kalshi_direct`, `+8¢`, `2s` delay) | 221 trades, 4 UTC days | 73.3% | `-$335.46` | `-$349.79` | Public Kalshi quotes reprice faster than 2s, or impulse reverses before `+8¢` bid fills. |
| Static Maker Bid (`p >= 0.80`, `margin=4¢`, `60-600s`) | 406 trades, 8 UTC days | 80.5% | `+$44.99` | `+$41.87` | Fails chronological stability: `H1 = +$97.12`, **`H2 = -$52.13`** (adverse selection). |
| Live Trial `baseline` (`d5_5` / `d15_5` / `d30_5`) | 43 / 34 / 23 trades | 53.5% / 47.1% / 56.5% | `-$223.30` total | — | 1-minute candle model cannot beat market pricing (`PROFITABILITY_REVIEW.md`). |

---

## 3. Standalone Time-Remaining Profile (`average_moments`, 5s Delay, Kalshi Direct)

Evaluating `brti_avg` (`sd=1.000`, `confidence >= 80%`, `net_edge >= 3¢`, `ask < 90¢`, `spread <= 5¢`, `5s` fill delay, `$10` budget, `682` eligible finalized markets split chronologically at `split_close_time = 1795944600` into `H1` and `H2`):

| Window (sec to close) | Trades | Win Rate | Avg Ask | Binomial p | Net P&L | Ex-Max Win | Max DD | H1 Net (n) | H2 Net (n) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `[15, 45]` | 22 | 81.8% | `0.686` | `0.1322` | `+$20.62` | `+$7.44` | `$14.97` | `+$29.90` (15) | `-$9.28` (7) |
| `[30, 60]` | 29 | 86.2% | `0.735` | `0.0847` | `+$30.82` | `+$17.64` | `$20.61` | `+$30.04` (17) | `+$0.78` (12) |
| **`[45, 75]`** | 40 | 87.5% | `0.721` | `0.0173` | **`+$60.44`** | **`+$42.40`** | `$19.70` | **`+$38.91`** (20) | **`+$21.53`** (20) |
| **`[60, 90]`** | 45 | 88.9% | `0.753` | `0.0199` | **`+$76.13`** | **`+$58.09`** | `$15.16` | **`+$44.99`** (26) | **`+$31.14`** (19) |
| `[75, 105]` | 43 | 69.8% | `0.769` | `0.8976` | `-$54.17` | `-$61.69` | `$78.63` | `-$26.30` (22) | `-$27.87` (21) |
| `[90, 120]` | 46 | 69.6% | `0.780` | `0.9365` | `-$56.62` | `-$69.80` | `$73.88` | `-$17.28` (21) | `-$39.34` (25) |
| `[120, 150]` | 52 | 78.8% | `0.818` | `0.7737` | `-$25.27` | `-$31.40` | `$44.83` | `+$1.72` (25) | `-$26.99` (27) |
| `[150, 180]` | 61 | 80.3% | `0.828` | `0.7586` | `-$25.30` | `-$29.84` | `$42.97` | `-$27.91` (36) | `+$2.61` (25) |
| `[180, 240]` | 98 | 81.6% | `0.820` | `0.6007` | `-$15.50` | `-$20.80` | `$51.18` | `-$18.62` (52) | `+$3.12` (46) |

**Takeaway:** Edge exists **only inside the final 90 seconds** (`[30, 90]s`), peaking across `[45, 90]s` right before and at the start of the 60-second BRTI settlement averaging window. Beyond 90 seconds (`> 90s`), Kalshi pricing matches or beats the Gaussian model after fees.

---

## 4. Controlled A/B Proof & Execution Realism (`[30, 90]s`)

### 4.1 `brti_avg` (`average_moments`) vs. `naive_spot` (Kalshi Direct)

| Model & Rule (`[30, 90]s`) | Delay | Recheck | Trades | Win Rate | Avg Ask | Binomial p | Net P&L | Ex-Max | Max DD | H1 Net (n) | H2 Net (n) |
| --- | ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `brti_avg` (`sd=1.000`) | 2s | None | 75 | 89.3% | `0.764` | `0.0037` | `+$121.41` | `+$103.37` | `$20.64` | `+$83.14` (44) | `+$38.27` (31) |
| `brti_avg` (`sd=1.000`) | 2s | `edge>=0.00` | 36 | 91.7% | `0.742` | `0.0083` | `+$82.00` | `+$68.82` | `$22.76` | `+$56.44` (19) | `+$25.56` (17) |
| `brti_avg` (`sd=1.000`) | 2s | `edge>=0.03` | 29 | 89.7% | `0.730` | `0.0272` | `+$65.53` | `+$52.35` | `$22.74` | `+$51.81` (16) | `+$13.72` (13) |
| `brti_avg` (`sd=1.000`) | 2s | `p>=0.80 & e>=0.03` | 21 | 95.2% | `0.788` | `0.0447` | `+$40.50` | `+$36.37` | `$9.24` | `+$11.57` (10) | `+$28.93` (11) |
| `brti_avg` (`sd=1.000`) | 5s | None | 65 | 87.7% | `0.738` | `0.0054` | `+$103.13` | `+$85.09` | `$20.25` | `+$67.74` (38) | `+$35.39` (27) |
| `brti_avg` (`sd=1.000`) | 5s | `edge>=0.00` | 27 | 92.6% | `0.726` | `0.0106` | `+$85.65` | `+$63.40` | `$14.00` | `+$56.07` (14) | `+$29.58` (13) |
| `brti_avg` (`sd=1.000`) | 5s | `edge>=0.03` | 20 | 90.0% | `0.719` | `0.0511` | `+$51.94` | `+$38.76` | `$14.00` | `+$23.69` (9) | `+$28.25` (11) |
| `brti_avg` (`sd=1.000`) | 5s | `p>=0.80 & e>=0.03` | 15 | 93.3% | `0.787` | `0.1399` | `+$26.44` | `+$22.31` | `$9.24` | `+$4.38` (7) | `+$22.06` (8) |
| `naive_spot` (`sd=1.000`) | 2s | None | 14 | 71.4% | `0.736` | `0.7007` | `-$7.21` | `-$16.37` | `$34.29` | `-$3.11` (9) | `-$4.10` (5) |
| `naive_spot` (`sd=1.000`) | 5s | None | 13 | 69.2% | `0.650` | `0.5005` | `+$11.59` | `-$17.55` | `$33.92` | `-$4.61` (8) | `+$16.20` (5) |

### 4.2 Cross-Venue Comparison (`[30, 90]s`, `5s` Delay, `sd=1.028` from `artifacts/uncertainty/model.json`)

| Venue | Recheck | Trades | UTC Days | Win Rate | Avg Ask | Binomial p | Net P&L | Ex-Max | Max DD | H1 Net (n) | H2 Net (n) |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `polymarket_us_api_promo` | None | 62 | 8 | 90.3% | `0.741` | `0.0013` | `+$122.24` | `+$108.21` | `$20.13` | `+$79.21` (34) | `+$43.03` (28) |
| `kalshi_direct` | None | 59 | 8 | 89.8% | `0.739` | `0.0022` | `+$110.09` | `+$92.05` | `$20.07` | `+$76.07` (33) | `+$34.02` (26) |
| `polymarket_us_api_base` | None | 59 | 8 | 89.8% | `0.739` | `0.0022` | `+$110.13` | `+$92.09` | `$20.05` | `+$76.07` (33) | `+$34.06` (26) |
| `robinhood_gold` | None | 57 | 8 | 89.5% | `0.736` | `0.0028` | `+$101.73` | `+$84.45` | `$20.40` | `+$72.87` (33) | `+$28.86` (24) |
| **`polymarket_us_api_promo`** | `edge>=0.03` | 20 | 8 | 90.0% | `0.707` | `0.0404` | **`+$62.45`** | **`+$48.42`** | `$14.82` | `+$31.67` (9) | `+$30.78` (11) |
| **`kalshi_direct`** | `edge>=0.03` | 19 | 8 | 89.5% | `0.708` | `0.0541` | **`+$51.12`** | **`+$37.94`** | `$14.00` | `+$22.87` (8) | `+$28.25` (11) |
| `polymarket_us_api_base` | `edge>=0.03` | 19 | 8 | 89.5% | `0.708` | `0.0541` | `+$51.15` | `+$37.97` | `$13.99` | `+$22.87` (8) | `+$28.28` (11) |
| `robinhood_gold` | `edge>=0.03` | 17 | 7 | 88.2% | `0.711` | `0.0915` | `+$40.17` | `+$27.06` | `$15.63` | `+$20.91` (7) | `+$19.26` (10) |

*(Note: Why is `polymarket_us_api_promo` only slightly ahead of `kalshi_direct` in the `None` row? Lower entry fee slightly lowers the `3¢` edge threshold, admitting 3 extra marginal trades in the `None` set; on identical trades under `edge>=0.03`, `polymarket_us_api_promo` saves ~`1.2¢/contract` vs. `kalshi_direct` and ~`1.5¢/contract` vs. `robinhood_gold`, producing `+$62.45` vs. `+$51.12` vs. `+$40.17`.)*

---

## 5. Recommended Path to Live Profitability

Do **not** deploy early/mid-contract scalping or Terminal breakout rules to live capital. Instead, follow a single-recipe prospective validation path around the **Final 30–90s BRTI Settlement-Average Strategy**:

1. **Let `uncertainty-2026-11-30-v1` finish cleanly** through its fixed evaluation end (December 7, 2026, 8:30 PM PT).
2. **Pre-register one concrete live-shadow candidate** (no further threshold tuning on these 682 historical markets):
   - **Window:** `30 <= close_time - t <= 90` seconds.
   - **Signal:** Causal `average_moments` with `sd_scale = 1.028` (from `artifacts/uncertainty/model.json`) + 5s BRTI `volatility_statistics` + `observed_integral` inside 60s.
   - **Entry Gate:** `confidence >= 0.80`, `ask < 0.90`, `spread <= 0.05`, `net_edge >= 0.03` against **1-leg taker fee** (`kalshi_direct` or `polymarket_us_api_promo`), held to **official settlement** (`$0` / `$1`, no early resale).
   - **No-Deterioration Check:** Re-evaluate `p_refresh - fill_ask - fee >= 0.03` at order submission (`t + 2..5s`) and verify executable top-of-book size (`ask_size >= qty`) via the venue's live order-book API.
3. **Collect 50+ prospective live-depth shadow trades** (recording exact `quote_at`, `ask_size`, intended order time, simulated/actual fill price, and official settlement).
4. **Promote to small live sizing (`$10`/contract budget)** only if prospective net P&L after actual fill prices/sizes remains positive across multiple UTC days and regimes without relying on a single winner.
