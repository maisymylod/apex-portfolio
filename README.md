# apex-portfolio

A rules-based paper portfolio: a broad-market core plus an AI-infrastructure
satellite that has to earn its place every week. Starting capital
**$1,000**. No real broker. No real money.

This is **v2**, restarted at $1,000 in December 2026. v1 mirrored one 13F
filing, never traded after day one, and finished at -13.6% while SPY was
+0.2%. See the [v1 post-mortem](archive/v1/POSTMORTEM.md).

A GitHub Actions cron runs `python -m agent.daily` each weekday after the
close. Each run marks the book on the last completed daily bar, rebalances
on the first run of the week, computes realized and SPY-relative analytics,
writes a journal entry with every fill to `journal/`, and refreshes the
table below.

## Live P&L

<!-- LIVE_PNL_START -->
**As of 2027-01-01 (UTC)** — Day 22

| Total value | P&L | P&L % | Cash | Holdings |
|-------------|-----|-------|------|----------|
| $987.45 | $-12.55 (DOWN) | -1.26% | $23.08 | $964.37 |

### Top holdings

| Ticker | Weight | P&L % |
|--------|--------|-------|
| SGOV | 30.2% | -0.03% |
| SPY | 30.0% | -1.25% |
| QQQ | 20.3% | +0.51% |
| MSFT | 7.4% | -0.34% |
| AMZN | 6.7% | +2.21% |
| ANET | 1.7% | +17.28% |

<!-- LIVE_PNL_END -->

## Strategy

| Sleeve | Weight | Rule |
|---|---|---|
| Core | 50% | 30% SPY + 20% QQQ, always |
| AI satellite | up to 45% | From 19 names (hyperscalers, semis, datacenter infra, power, one miner): the top 9 by 12-1 month momentum that are above their 200-day average. Inverse-volatility sizing, 10% cap per name, 20% per sector |
| T-bills | 5% + leftovers | SGOV. Unfilled satellite slots land here, never in idle cash. Its yield arrives as monthly dividends, which are credited to cash |

Brakes:
- SPY below its 200-day average halves the satellite.
- If the book is more than 12% below its peak, the satellite is capped at 25%.

Execution: weekly. A trade fires only when a weight drifts more than 2pp from
target, a name enters, or a name exits. Minimum trade $5, cost 5bp per fill,
sells before buys, fractional shares. No trading on a day with degraded price
data.

All rules live in `agent/strategy.py`. Fills are produced by `agent/executor.py`.

## Backtest (run before launch)

`python scripts/backtest.py` runs the production strategy and executor code
on daily closes. Parameters were picked from a small grid (6-1 vs 12-1
momentum, top 5/7/9, 100 vs 200-day trend) on **2023 to 2024 only**, then
checked on data the choice never saw.

**Out of sample, 2025-01-02 to 2026-12-03**

| Strategy | Total | CAGR | Vol | Sharpe | Max DD | Beta | Down capt. | Turnover/yr | End $ |
|---|---|---|---|---|---|---|---|---|---|
| v2 core + satellite | +46.3% | +22.0% | 22.6% | 1.00 | -22.6% | 1.00 | 1.21 | 4.9x | $1,462 |
| v1 13F book (buy & hold) | +132.7% | +55.5% | 54.6% | 1.08 | -45.6% | 1.93 | 2.27 | 0.0x | $2,326 |
| Core only (SPY/QQQ) | +29.3% | +14.4% | 18.6% | 0.82 | -19.2% | 1.04 | 1.07 | 0.0x | $1,292 |
| SPY | +28.8% | +14.1% | 17.6% | 0.84 | -18.8% | 1.00 | 1.00 | 0.0x | $1,287 |

**v1's live window, 2026-05-20 to 2026-12-03**

| Strategy | Total | CAGR | Vol | Sharpe | Max DD | Beta | Down capt. | Turnover/yr | End $ |
|---|---|---|---|---|---|---|---|---|---|
| v2 core + satellite | -6.5% | -11.7% | 24.6% | -0.39 | -16.5% | 1.23 | 1.47 | 4.4x | $934 |
| v1 13F book (buy & hold) | -12.5% | -21.7% | 35.4% | -0.52 | -26.8% | 1.65 | 1.95 | 0.0x | $875 |
| Core only (SPY/QQQ) | -1.8% | -3.3% | 19.1% | -0.08 | -13.9% | 1.14 | 1.18 | 0.0x | $981 |
| SPY | +0.1% | +0.2% | 16.5% | 0.09 | -11.5% | 1.00 | 1.00 | 0.0x | $1,001 |

How to read these honestly:
- **The v1 row in 2025-26 is inflated by lookahead.** Its weights come from a
  13F filed in May 2026, so in a 2025 backtest it already holds the stocks
  that had just run up. Its live window is the fair test, and there v2 loses
  about half as much with a much smaller drawdown.
- **v2 did not beat SPY in v1's live window.** The AI trade has been the drag
  since May, and any tilt toward it cost money. v2 limits the damage but
  doesn't make that period positive.
- **The universe was picked in 2026 with hindsight**, so absolute backtest
  returns are flattered. Treat the relative comparisons as the signal.

## Layout

```
agent/
  strategy.py    v2 rules: universe, signals, target weights (pure, no network)
  executor.py    paper fills: bands, costs, avg-cost basis, realized P&L,
                 dividends credited to cash and splits applied on ex-dates
  prices.py      yfinance wrapper: completed bars only, ticker-rename aliases
  portfolio.py   state I/O, mark-to-market (missing prices carry forward)
  risk.py        concentration flags + informational Monte Carlo
  analytics.py   realized + benchmark analytics, attribution, stress, data quality
  daily.py       entrypoint for the cron
  tests/         no-network tests
quant/           covariance, Monte Carlo, Black-Litterman, BSM, Kelly helpers
scripts/
  backtest.py    walk-forward backtest that gates launches
state/
  portfolio.json positions, cash, targets, analytics blocks
  history.csv    daily snapshot (equity curve, MC risk, benchmark, traded flag)
  trades.csv     every fill
journal/         YYYY-MM-DD.md, one per run
archive/v1/      v1 state, journals, planner and post-mortem
docs/            GitHub Pages dashboard
```

## Running locally

```bash
pip install -r requirements.txt
python -m pytest quant/tests agent/tests
python scripts/backtest.py          # caches prices to scripts/.bt_prices.csv
python -m agent.daily
```

## Not investment advice

This is a personal experiment with paper money. Backtests are not
predictions.
