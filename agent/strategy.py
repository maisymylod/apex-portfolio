"""v2 strategy: broad-market core + momentum/trend AI-infrastructure satellite.

Pure functions, no network. Input is a DataFrame of daily adjusted closes
(index = date, columns = tickers) that includes the core ETFs, the cash
proxy, and the satellite universe. Output is a target weight per ticker
over the whole book (sums to 1.0; anything not deployed sits in CASH_PROXY).

Rules (see README "Strategy"):
  core       CORE_WEIGHTS, fixed.
  satellite  SATELLITE_WEIGHT split into TOP_N equal slots. Each slot is
             filled by one of the TOP_N highest 12-1 momentum names that is
             also above its TREND_SMA-day average with positive momentum.
             Unfilled slots go to CASH_PROXY. Filled slots are re-weighted
             by inverse VOL_WINDOW-day volatility, then capped per name and
             per sector (excess -> CASH_PROXY).
  regime     SPY below its REGIME_SMA-day average -> satellite halved.
  throttle   book more than DD_THROTTLE below its peak -> satellite capped
             at DD_SATELLITE_CAP.
  cash       CASH_WEIGHT + all leftovers in CASH_PROXY (T-bill ETF).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

CASH_PROXY = "SGOV"
CORE_WEIGHTS = {"SPY": 0.30, "QQQ": 0.20}
SATELLITE_WEIGHT = 0.45
CASH_WEIGHT = 0.05

# Parameters chosen by scripts/backtest.py on 2023-2024 data only
# (grid: 6-1 vs 12-1 momentum, top 5/7/9, 100 vs 200-day trend).

# ticker -> (sector, one-line thesis)
SATELLITE_UNIVERSE: dict[str, tuple[str, str]] = {
    "MSFT": ("hyperscaler", "Azure plus OpenAI exposure."),
    "GOOG": ("hyperscaler", "DeepMind plus in-house TPUs."),
    "META": ("hyperscaler", "Llama stack, ads fund the capex."),
    "AMZN": ("hyperscaler", "AWS plus Trainium silicon."),
    "NVDA": ("semi", "Compute core."),
    "AVGO": ("semi", "Custom AI silicon and networking."),
    "TSM":  ("semi", "Foundry chokepoint."),
    "AMD":  ("semi", "Second-source GPUs."),
    "MU":   ("semi", "HBM memory."),
    "ANET": ("infra", "Datacenter networking."),
    "VRT":  ("infra", "Datacenter power and cooling."),
    "ETN":  ("infra", "Electrical gear for the buildout."),
    "CEG":  ("power", "Nuclear baseload."),
    "VST":  ("power", "Gas plus nuclear, datacenter PPAs."),
    "GEV":  ("power", "Gas turbines and grid."),
    "BE":   ("power", "On-site fuel cells."),
    "NRG":  ("power", "Merchant generation."),
    "TLN":  ("power", "Nuclear colocation."),
    "IREN": ("miners", "Miner pivoting to AI cloud."),
}

TOP_N = 9
MOM_LOOKBACK = 252   # ~12 months
MOM_SKIP = 21        # skip the most recent month (short-term reversal)
TREND_SMA = 200
REGIME_SMA = 200
VOL_WINDOW = 60
NAME_CAP = 0.10
SECTOR_CAP = 0.20
DD_THROTTLE = 0.12
DD_SATELLITE_CAP = 0.25


@dataclass
class Params:
    top_n: int = TOP_N
    mom_lookback: int = MOM_LOOKBACK
    mom_skip: int = MOM_SKIP
    trend_sma: int = TREND_SMA
    regime_sma: int = REGIME_SMA
    vol_window: int = VOL_WINDOW
    satellite_weight: float = SATELLITE_WEIGHT
    name_cap: float = NAME_CAP
    sector_cap: float = SECTOR_CAP
    dd_throttle: float = DD_THROTTLE
    dd_satellite_cap: float = DD_SATELLITE_CAP
    core_weights: dict = field(default_factory=lambda: dict(CORE_WEIGHTS))


def all_tickers() -> list[str]:
    return list(CORE_WEIGHTS) + list(SATELLITE_UNIVERSE) + [CASH_PROXY]


def sector_of(ticker: str) -> str:
    if ticker in SATELLITE_UNIVERSE:
        return SATELLITE_UNIVERSE[ticker][0]
    if ticker in CORE_WEIGHTS:
        return "core"
    if ticker == CASH_PROXY:
        return "cash"
    return "other"


def thesis_of(ticker: str) -> str:
    if ticker in SATELLITE_UNIVERSE:
        return SATELLITE_UNIVERSE[ticker][1]
    if ticker in CORE_WEIGHTS:
        return "Broad-market core."
    if ticker == CASH_PROXY:
        return "T-bill ETF. Cash that earns yield."
    return ""


def signals(prices: pd.DataFrame, p: Params) -> pd.DataFrame:
    """Per-satellite-ticker momentum, trend flag and annualized vol as of the last row."""
    rows = []
    for t in SATELLITE_UNIVERSE:
        if t not in prices.columns:
            continue
        s = prices[t].dropna()
        if len(s) < max(p.mom_lookback, p.trend_sma, p.vol_window) + 1:
            continue
        mom = s.iloc[-1 - p.mom_skip] / s.iloc[-1 - p.mom_lookback] - 1.0
        sma = s.iloc[-p.trend_sma:].mean()
        r = np.log(s / s.shift(1)).dropna().iloc[-p.vol_window:]
        vol = float(r.std() * np.sqrt(252))
        rows.append({
            "ticker": t, "momentum": float(mom), "price": float(s.iloc[-1]),
            "sma": float(sma), "above_trend": bool(s.iloc[-1] > sma),
            "vol": vol if vol > 0 else np.nan,
        })
    df = pd.DataFrame(rows)
    if df.empty:
        return pd.DataFrame(columns=["momentum", "price", "sma", "above_trend", "vol"])
    return df.set_index("ticker").sort_values("momentum", ascending=False)


def regime_risk_on(prices: pd.DataFrame, p: Params) -> bool:
    if "SPY" not in prices.columns:
        return True
    s = prices["SPY"].dropna()
    if len(s) < p.regime_sma:
        return True
    return bool(s.iloc[-1] > s.iloc[-p.regime_sma:].mean())


def _cap(weights: dict[str, float], p: Params) -> dict[str, float]:
    """Clip per-name then per-sector; clipped weight is dropped (goes to cash)."""
    w = {t: min(v, p.name_cap) for t, v in weights.items()}
    by_sector: dict[str, list[str]] = {}
    for t in w:
        by_sector.setdefault(sector_of(t), []).append(t)
    for names in by_sector.values():
        tot = sum(w[t] for t in names)
        if tot > p.sector_cap:
            scale = p.sector_cap / tot
            for t in names:
                w[t] *= scale
    return w


def target_weights(
    prices: pd.DataFrame,
    peak_value: float | None = None,
    current_value: float | None = None,
    params: Params | None = None,
) -> dict:
    """Return {"weights", "selected", "satellite_budget", "risk_on", "throttled", "signals"}."""
    p = params or Params()
    sig = signals(prices, p)
    risk_on = regime_risk_on(prices, p)

    budget = p.satellite_weight if risk_on else p.satellite_weight / 2
    throttled = False
    if peak_value and current_value and current_value < peak_value * (1 - p.dd_throttle):
        throttled = True
        budget = min(budget, p.dd_satellite_cap)

    top = sig.head(p.top_n)
    eligible = top[(top["above_trend"]) & (top["momentum"] > 0) & top["vol"].notna()]
    selected = list(eligible.index)

    sat: dict[str, float] = {}
    if selected:
        deployed = budget * len(selected) / p.top_n
        inv = 1.0 / eligible["vol"]
        inv = inv / inv.sum()
        sat = _cap({t: float(inv[t] * deployed) for t in selected}, p)

    weights = {t: w for t, w in p.core_weights.items() if t in prices.columns}
    weights.update(sat)
    weights[CASH_PROXY] = max(0.0, 1.0 - sum(weights.values()))

    return {
        "weights": weights,
        "selected": selected,
        "satellite_budget": budget,
        "risk_on": risk_on,
        "throttled": throttled,
        "signals": sig,
    }
