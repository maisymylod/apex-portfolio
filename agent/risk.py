"""Risk checks for the v2 book.

Static concentration checks (name and sector caps, matching the strategy's
own caps) plus an informational Monte-Carlo pass (quant.mc). MC flags are
reported in the journal but never block trades: the strategy's regime
switch and drawdown throttle are the risk controls that act.
"""
from __future__ import annotations

import traceback

import pandas as pd

from quant import mc, stats as qstats

from . import strategy

# MC veto thresholds (sized for a $1k book per the master prompt)
VAR_LIMIT_USD = 80.0          # 1-day 95% VaR cap = 8% of $1k
CVAR_LIMIT_USD = 120.0        # 1-day 95% CVaR cap
MEDIAN_MAXDD_LIMIT = -0.25    # median simulated max drawdown floor (negative)
P_RUIN_LIMIT = 0.15           # 15% probability of breaching ruin threshold
RUIN_THRESHOLD_FRAC = 0.70    # ruin = drop below 70% of current value

MC_N_PATHS = 10_000
MC_HORIZON = 252

# sector buckets come from the strategy universe (also used by attribution/stress)
SECTOR_MAP = {t: strategy.sector_of(t) for t in strategy.all_tickers()}
SATELLITE_SECTORS = {s for s, _ in strategy.SATELLITE_UNIVERSE.values()}


def risk_report(snapshot: dict) -> dict:
    positions = snapshot["positions"]
    largest = max(positions, key=lambda p: p["weight_pct"]) if positions else None
    sector_weight: dict[str, float] = {}
    for p in positions:
        s = SECTOR_MAP.get(p["ticker"], "other")
        sector_weight[s] = sector_weight.get(s, 0.0) + p["weight_pct"]
    flags = []
    # Caps apply to satellite names only; SPY/QQQ/SGOV are diversified funds.
    name_cap = strategy.NAME_CAP * 100 + 2  # + the executor's drift band
    sector_cap = strategy.SECTOR_CAP * 100 + 2
    for p in positions:
        if SECTOR_MAP.get(p["ticker"]) in SATELLITE_SECTORS and p["weight_pct"] > name_cap:
            flags.append(f"concentration: {p['ticker']} {p['weight_pct']:.1f}% > {name_cap:.0f}%")
    for s, w in sector_weight.items():
        if s in SATELLITE_SECTORS and w > sector_cap:
            flags.append(f"sector concentration: {s} {w:.1f}% > {sector_cap:.0f}%")
    return {
        "largest_position": largest,
        "sector_weights": sector_weight,
        "flags": flags,
        "status": "RED" if flags else "GREEN",
    }


def mc_risk_report(
    snapshot: dict,
    history: pd.DataFrame,
    mu_bl: dict[str, float] | None = None,
    seed: int | None = 20260520,
) -> dict | None:
    """Run a MC simulation on the current portfolio.

    Drift μ comes from BL posterior if supplied, otherwise from rolling
    historical means. Σ is the 60-day rolling annualized covariance.
    Returns a dict of metrics + flag list + veto bool, or None on failure.
    """
    try:
        positions = snapshot["positions"]
        if not positions or history is None or history.empty:
            return None
        tickers = [p["ticker"] for p in positions if p["ticker"] in history.columns]
        if len(tickers) < 2:
            return None
        prices_p = history[tickers]
        cov = qstats.rolling_cov(prices_p, window=60)
        if mu_bl:
            mu = pd.Series({t: mu_bl.get(t, 0.0) for t in tickers})
        else:
            mu = qstats.historical_drift(prices_p, window=60)
        total_value = snapshot["total_value"]
        mv_by = {p["ticker"]: p["market_value"] for p in positions}
        gross_holdings = sum(mv_by.get(t, 0.0) for t in tickers)
        if gross_holdings <= 0:
            return None
        weights = pd.Series({t: mv_by.get(t, 0.0) / gross_holdings for t in tickers})
        metrics = mc.evaluate(
            weights, mu, cov, starting_value=gross_holdings,
            n_paths=MC_N_PATHS, horizon_days=MC_HORIZON, seed=seed,
            ruin_threshold=RUIN_THRESHOLD_FRAC * total_value,
        )
        flags = []
        if metrics["var_1d_usd"] > VAR_LIMIT_USD:
            flags.append(f"MC VaR 95%: ${metrics['var_1d_usd']:.2f} > ${VAR_LIMIT_USD:.0f}")
        if metrics["cvar_1d_usd"] > CVAR_LIMIT_USD:
            flags.append(f"MC CVaR 95%: ${metrics['cvar_1d_usd']:.2f} > ${CVAR_LIMIT_USD:.0f}")
        if metrics["median_max_drawdown"] < MEDIAN_MAXDD_LIMIT:
            flags.append(
                f"Median MaxDD: {metrics['median_max_drawdown']*100:.1f}% "
                f"< {MEDIAN_MAXDD_LIMIT*100:.0f}%"
            )
        if metrics["p_ruin"] > P_RUIN_LIMIT:
            flags.append(
                f"P(ruin < ${metrics['ruin_threshold_usd']:.0f}): "
                f"{metrics['p_ruin']*100:.1f}% > {P_RUIN_LIMIT*100:.0f}%"
            )
        return {
            **metrics,
            "veto": bool(flags),
            "veto_flags": flags,
            "drift_source": "bl" if mu_bl else "historical",
        }
    except Exception:
        traceback.print_exc()
        print("[risk] MC pass failed, continuing without MC report")
        return None
