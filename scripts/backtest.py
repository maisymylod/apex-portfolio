"""Walk-forward backtest for the v2 strategy.

Uses the exact production code paths (agent.strategy.target_weights and
agent.executor.rebalance) on daily closes from yfinance.

  python scripts/backtest.py            # grid on train window, report test + v1 window
  python scripts/backtest.py --refresh  # re-download prices

Caveat printed with the results: the satellite universe was picked in 2026
with hindsight (AI infrastructure names that exist today), so absolute
returns are flattered. The comparison that matters is against the v1 book,
which carries the same hindsight bias.
"""
from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from agent import executor, strategy  # noqa: E402

CACHE = ROOT / "scripts" / ".bt_prices.csv"
DATA_START = "2021-06-01"
TRAIN = ("2023-01-03", "2024-12-31")
TEST = ("2025-01-02", None)
V1_WINDOW = ("2026-05-20", None)

V1_WEIGHTS = {  # v1 seed weights (planner.TARGET_WEIGHTS), BITF -> KEEL, 16% idle cash
    "BE": .12, "CEG": .10, "MSFT": .10, "VST": .08, "GEV": .08, "GOOG": .08,
    "NVDA": .05, "META": .05, "CLSK": .04, "RIOT": .04, "TSM": .04, "AVGO": .03, "KEEL": .03,
}
CORE_ONLY = {"SPY": .60, "QQQ": .35, "SGOV": .05}

GRID = {
    "mom": [(126, 21), (252, 21)],
    "top_n": [5, 7, 9],
    "trend_sma": [100, 200],
}


def load_prices(refresh: bool) -> pd.DataFrame:
    if CACHE.exists() and not refresh:
        return pd.read_csv(CACHE, index_col=0, parse_dates=True)
    tickers = sorted(set(strategy.all_tickers()) | set(V1_WEIGHTS) | set(CORE_ONLY))
    raw = yf.download(" ".join(tickers), start=DATA_START, auto_adjust=True,
                      progress=False, group_by="ticker", threads=True)
    df = pd.concat({t: raw[t]["Close"] for t in tickers if t in raw.columns.levels[0]}, axis=1)
    df = df.sort_index().ffill(limit=5)
    df.index = pd.to_datetime(df.index).tz_localize(None)
    df.to_csv(CACHE)
    return df


def _week_key(d: pd.Timestamp) -> tuple[int, int]:
    iso = d.isocalendar()
    return iso[0], iso[1]


def simulate(prices: pd.DataFrame, start: str, end: str | None, *,
             params: strategy.Params | None = None, static: dict | None = None,
             buy_and_hold: bool = False) -> dict:
    """Run one strategy over [start, end]. Returns {"curve": Series, "turnover": float}."""
    days = prices.loc[start:end].index
    state = {"cash": 1000.0, "realized_pnl": 0.0, "positions": {}}
    peak, curve, traded, last_week = 1000.0, [], 0.0, None
    for d in days:
        row = prices.loc[d].dropna()
        px = {t: float(v) for t, v in row.items()}
        value = executor.book_value(state, px)
        peak = max(peak, value)
        wk = _week_key(d)
        first_day = last_week is None
        if wk != last_week and (not buy_and_hold or first_day):
            if static is not None:
                targets = {t: w for t, w in static.items() if t in px}
            else:
                hist = prices.loc[:d]
                targets = strategy.target_weights(hist, peak, value, params)["weights"]
            if buy_and_hold:
                fills = executor.rebalance(state, px, targets, band=0.0, min_trade=0.0)
            else:
                fills = executor.rebalance(state, px, targets)
            if not first_day:  # initial funding is not turnover
                traded += sum(f["notional"] for f in fills)
            value = executor.book_value(state, px)
        last_week = wk
        curve.append((d, value))
    s = pd.Series(dict(curve))
    return {"curve": s, "turnover": traded / s.mean() / (len(s) / 252) if len(s) else 0.0}


def metrics(curve: pd.Series, bench: pd.Series, turnover: float) -> dict:
    r = curve.pct_change().dropna()
    b = bench.reindex(curve.index).pct_change().dropna()
    r, b = r.align(b, join="inner")
    yrs = len(curve) / 252
    total = curve.iloc[-1] / curve.iloc[0] - 1
    cagr = (1 + total) ** (1 / yrs) - 1 if yrs > 0 else np.nan
    vol = r.std() * np.sqrt(252)
    sharpe = r.mean() / r.std() * np.sqrt(252) if r.std() > 0 else np.nan
    dd = (curve / curve.cummax() - 1).min()
    beta = np.cov(r, b)[0, 1] / b.var() if b.var() > 0 else np.nan
    down = b < 0
    down_cap = r[down].mean() / b[down].mean() if down.any() else np.nan
    return {"total": total, "cagr": cagr, "vol": vol, "sharpe": sharpe, "max_dd": dd,
            "beta": beta, "down_capture": down_cap, "turnover": turnover,
            "final": curve.iloc[-1]}


def fmt_table(rows: dict[str, dict]) -> str:
    head = "| Strategy | Total | CAGR | Vol | Sharpe | Max DD | Beta | Down capt. | Turnover/yr | End $ |"
    sep = "|" + "---|" * 10
    out = [head, sep]
    for name, m in rows.items():
        out.append(f"| {name} | {m['total']:+.1%} | {m['cagr']:+.1%} | {m['vol']:.1%} | "
                   f"{m['sharpe']:.2f} | {m['max_dd']:.1%} | {m['beta']:.2f} | "
                   f"{m['down_capture']:.2f} | {m['turnover']:.1f}x | ${m['final']:,.0f} |")
    return "\n".join(out)


def run_window(prices, start, end, params) -> dict[str, dict]:
    spy = prices["SPY"]
    out = {}
    for name, kw in [
        ("v2 core + satellite", {"params": params}),
        ("v1 13F book (buy & hold)", {"static": V1_WEIGHTS, "buy_and_hold": True}),
        ("Core only (SPY/QQQ)", {"static": CORE_ONLY}),
        ("SPY", {"static": {"SPY": 1.0}, "buy_and_hold": True}),
    ]:
        sim = simulate(prices, start, end, **kw)
        out[name] = metrics(sim["curve"], spy, sim["turnover"])
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--refresh", action="store_true")
    args = ap.parse_args()
    prices = load_prices(args.refresh)
    spy = prices["SPY"]

    print(f"Prices {prices.index[0].date()} to {prices.index[-1].date()}, {prices.shape[1]} tickers\n")
    print(f"## Grid search on train window {TRAIN[0]} to {TRAIN[1]}\n")
    print("| mom | top_n | trend | Sharpe | CAGR | Max DD |\n|---|---|---|---|---|---|")
    results = []
    for (lb, skip), n, sma in itertools.product(GRID["mom"], GRID["top_n"], GRID["trend_sma"]):
        p = strategy.Params(mom_lookback=lb, mom_skip=skip, top_n=n, trend_sma=sma)
        sim = simulate(prices, *TRAIN, params=p)
        m = metrics(sim["curve"], spy, sim["turnover"])
        results.append((m["sharpe"], p, m))
        print(f"| {lb}-{skip} | {n} | {sma} | {m['sharpe']:.2f} | {m['cagr']:+.1%} | {m['max_dd']:.1%} |")
    best = max(results, key=lambda x: x[0])[1]
    print(f"\nChosen on train: mom {best.mom_lookback}-{best.mom_skip}, top {best.top_n}, "
          f"trend {best.trend_sma}d\n")

    for label, (s, e) in [("Out-of-sample test", TEST), ("v1 live window", V1_WINDOW)]:
        rows = run_window(prices, s, e, best)
        print(f"## {label}: {s} to {e or prices.index[-1].date()}\n")
        print(fmt_table(rows) + "\n")
        v2, v1 = rows["v2 core + satellite"], rows["v1 13F book (buy & hold)"]
        if label.startswith("Out"):
            spy_m = rows["SPY"]
            gate = v2["sharpe"] > spy_m["sharpe"] and v2["max_dd"] > v1["max_dd"]
            print(f"GATE A (v2 Sharpe > SPY Sharpe and max DD better than v1): "
                  f"{'PASS' if gate else 'FAIL'}\n")
        else:
            gate = v2["total"] > v1["total"] and v2["max_dd"] > v1["max_dd"]
            print(f"GATE B (v2 beats v1 on return and max DD in v1's live window): "
                  f"{'PASS' if gate else 'FAIL'}\n")

    print("Caveat: the universe was chosen in 2026 with hindsight, so absolute numbers are "
          "flattered. v1 has the same bias, so the relative comparison is the useful one.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
