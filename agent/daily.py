"""Daily entrypoint for the v2 core + AI-satellite paper book.

Each run:
  1. fetches ~14 months of daily closes for the strategy universe plus any
     held names (one yfinance call; last COMPLETED bar only),
  2. marks the book to market (missing prices carry the last known price),
  3. on the first run of each ISO week (or when the book is empty) computes
     strategy.target_weights and executes the trades via executor.rebalance,
     unless data quality is degraded,
  4. writes analytics, the journal, history.csv, trades.csv and the README.

No real broker. No real money. Paper only.
"""
from __future__ import annotations

import csv
import sys
import traceback
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from . import analytics, executor, portfolio, prices, risk, strategy

HISTORY_DAYS = 420           # 252d momentum + 21d skip + 200d SMA all fit in ~14 months
RISK_FREE_RATE = 0.045
STARTING_CAPITAL_USD = 1000.0

ROOT = Path(__file__).resolve().parent.parent
JOURNAL_DIR = ROOT / "journal"
README = ROOT / "README.md"
TRADES_PATH = portfolio.STATE_DIR / "trades.csv"
TRADES_HEADER = ["ts", "ticker", "side", "shares", "price", "notional", "cost", "realized_pnl"]


def new_state() -> dict:
    today = datetime.now(timezone.utc).date().isoformat()
    return {
        "version": 2,
        "starting_capital": STARTING_CAPITAL_USD,
        "cash": STARTING_CAPITAL_USD,
        "realized_pnl": 0.0,
        "positions": {},
        "inception_date": today,
        "peak_value": STARTING_CAPITAL_USD,
        "last_rebalance": None,
        "last_run": None,
    }


def _week(d: str) -> str:
    y, w, _ = date.fromisoformat(d).isocalendar()
    return f"{y}-W{w:02d}"


def is_rebalance_day(state: dict, today: str) -> bool:
    if not state["positions"]:
        return True
    last = state.get("last_rebalance")
    return last is None or _week(last) != _week(today)


def _latest_bar(history: pd.DataFrame | None) -> str | None:
    """Date of the latest completed bar in the price history, or None."""
    if history is None or history.empty:
        return None
    return pd.Timestamp(history.index[-1]).date().isoformat()


def _meta() -> dict[str, dict]:
    return {t: {"thesis": strategy.thesis_of(t), "sector": strategy.sector_of(t)}
            for t in strategy.all_tickers()}


def append_trades(fills: list[dict]) -> None:
    if not fills:
        return
    new = not TRADES_PATH.exists()
    TRADES_PATH.parent.mkdir(parents=True, exist_ok=True)
    with TRADES_PATH.open("a", newline="") as f:
        w = csv.writer(f)
        if new:
            w.writerow(TRADES_HEADER)
        for fl in fills:
            w.writerow([fl["ts"], fl["ticker"], fl["side"], f"{fl['shares']:.6f}",
                        f"{fl['price']:.4f}", f"{fl['notional']:.2f}", f"{fl['cost']:.4f}",
                        f"{fl['realized_pnl']:.2f}"])


def compute_strategy_block(state: dict, history: pd.DataFrame, value: float) -> dict | None:
    """Target weights + diagnostics from strategy.target_weights. Fail-soft."""
    try:
        if history is None or history.empty:
            return None
        out = strategy.target_weights(history, state.get("peak_value"), value)
        sig = out["signals"]
        return {
            "targets": out["weights"],
            "selected": out["selected"],
            "risk_on": out["risk_on"],
            "throttled": out["throttled"],
            "satellite_budget": out["satellite_budget"],
            "signals": [
                {"ticker": t, "momentum": r["momentum"], "above_trend": r["above_trend"],
                 "vol": r["vol"] if pd.notna(r["vol"]) else None}
                for t, r in sig.iterrows()
            ],
            "history": history,
        }
    except Exception:
        traceback.print_exc()
        print("[strategy] target computation failed, no trades today")
        return None


def _history_window_days(state: dict) -> int:
    """Price-history window: wide enough to always cover inception so the
    benchmark curve backfills from day 1 off the same single yfinance call."""
    try:
        inception = state.get("inception_date")
        if not inception:
            return HISTORY_DAYS
        age = (datetime.now(timezone.utc).date() - date.fromisoformat(inception)).days
        return max(HISTORY_DAYS, age + 10)
    except Exception:
        return HISTORY_DAYS


def _port_curve_with_today(snapshot: dict) -> list[tuple[str, float]]:
    """Recorded equity curve plus today's (not yet appended) snapshot point.

    A same-date rerun replaces the recorded point rather than duplicating it.
    """
    today = (snapshot["as_of"][:10], snapshot["total_value"])
    curve = [c for c in analytics.load_equity_curve(portfolio.HISTORY_PATH) if c[0] != today[0]]
    return curve + [today]


def compute_realized_block(state: dict, snapshot: dict) -> dict | None:
    """REALIZED performance from the recorded equity curve (not simulated)."""
    try:
        return analytics.realized_metrics(
            _port_curve_with_today(snapshot),
            state["starting_capital"],
            rf_annual=RISK_FREE_RATE,
        )
    except Exception:
        traceback.print_exc()
        print("[realized] realized-metrics block failed, continuing")
        return None


def compute_benchmark_block(state: dict, snapshot: dict, history, days: int) -> dict | None:
    """Benchmark curve (backfilled from inception) + benchmark-relative stats.

    SPY already rides along in the strategy history fetch; ^GSPC is fetched only
    if SPY is missing, so the happy path adds zero network calls.
    """
    try:
        inception = state.get("inception_date")
        if not inception:
            return None
        series = None
        source = None
        if history is not None and not history.empty and "SPY" in history.columns:
            s = history["SPY"].dropna()
            if not s.empty:
                series, source = s, "SPY (adjusted close)"
        if series is None:
            fb = prices.fetch_history(["^GSPC"], days=days)
            if not fb.empty and "^GSPC" in fb.columns:
                series, source = fb["^GSPC"].dropna(), "^GSPC (price)"
        if series is None or series.empty:
            print("[benchmark] no benchmark series available, skipping")
            return None
        curve = analytics.benchmark_curve(series, inception, state["starting_capital"])
        if not curve:
            print("[benchmark] benchmark curve empty after inception filter, skipping")
            return None
        metrics = analytics.benchmark_metrics(
            _port_curve_with_today(snapshot), curve,
            state["starting_capital"], rf_annual=RISK_FREE_RATE,
        )
        return {"source": source, "asof": snapshot["as_of"], "curve": curve, **metrics}
    except Exception:
        traceback.print_exc()
        print("[benchmark] benchmark block failed, continuing")
        return None


def compute_risk_decomp_block(snapshot: dict, quant: dict | None) -> dict | None:
    """Parametric per-position risk decomposition off the 60-day covariance.

    Same sleeve weighting as mc_risk_report (MV / gross holdings over names
    present in the history frame). Closed-form, deterministic, fail-soft.
    """
    try:
        if not quant or quant.get("history") is None:
            return None
        import pandas as pd

        from quant import stats as qstats

        history = quant["history"]
        positions = snapshot["positions"]
        tickers = [p["ticker"] for p in positions if p["ticker"] in history.columns]
        excluded = sorted(p["ticker"] for p in positions if p["ticker"] not in history.columns)
        if len(tickers) < 2:
            return None
        cov = qstats.rolling_cov(history[tickers], window=60)
        mv = {p["ticker"]: p["market_value"] for p in positions}
        sleeve = sum(mv[t] for t in tickers)
        if sleeve <= 0:
            return None
        weights = pd.Series({t: mv[t] / sleeve for t in tickers})
        out = analytics.risk_decomposition(weights, cov, sleeve)
        out["excluded"] = excluded
        out["sleeve_value_usd"] = sleeve
        out["asof"] = snapshot["as_of"]
        return out
    except Exception:
        traceback.print_exc()
        print("[risk-decomp] risk decomposition failed, continuing")
        return None


def compute_stress_block(snapshot: dict) -> dict | None:
    """Deterministic thesis-linked scenario shocks on the current book."""
    try:
        rows = analytics.stress_tests(
            snapshot["positions"], snapshot["cash"], snapshot["total_value"],
            risk.SECTOR_MAP,
        )
        if not rows:
            return None
        return {"scenarios": rows, "asof": snapshot["as_of"]}
    except Exception:
        traceback.print_exc()
        print("[stress] stress-test block failed, continuing")
        return None


def compute_attribution_block(state: dict, snapshot: dict, history, benchmark: dict | None) -> dict | None:
    """Per-position/sector contribution-to-return + explicit cash drag.

    Daily figures use prior closes from the already-fetched history frame
    and the prior recorded history row; cumulative figures need only cost
    basis. Fail-soft like every other analytics block.
    """
    try:
        import pandas as pd

        today_s = snapshot["as_of"][:10]
        rows = analytics.load_history_rows(portfolio.HISTORY_PATH)
        prior_rows = [r for r in rows if r.get("date_utc") and r["date_utc"] < today_s]
        prior_row = prior_rows[-1] if prior_rows else None
        prior_total = None
        if prior_row:
            try:
                prior_total = float(prior_row["total_value"])
            except (KeyError, TypeError, ValueError):
                prior_total = None

        prior_closes = None
        if history is not None and not history.empty:
            past = history[history.index < pd.Timestamp(today_s)]
            if not past.empty:
                last = past.iloc[-1]
                prior_closes = {
                    t: float(last[t]) for t in history.columns if pd.notna(last[t])
                }

        result = analytics.attribution(
            snapshot["positions"], state["starting_capital"],
            prior_closes=prior_closes, prior_total=prior_total,
            sector_map=risk.SECTOR_MAP,
        )
        result["cash_drag"] = analytics.cash_drag_metrics(snapshot, prior_row)

        # Names excluded from the mark (no price) hit the book total but can't
        # be attributed — name them and quantify the unattributed residual.
        marked = {p["ticker"] for p in snapshot["positions"]}
        result["excluded_from_mark"] = sorted(t for t in state["positions"] if t not in marked)
        day_vals = [r["day_contribution_pct"] for r in result["positions"]]
        attributed = (
            sum(v for v in day_vals if v is not None)
            if any(v is not None for v in day_vals) else None
        )
        result["day_attributed_pct"] = attributed
        book_day = result["cash_drag"]["book_day_return_pct"]
        result["day_residual_pct"] = (
            book_day - attributed
            if book_day is not None and attributed is not None else None
        )

        if benchmark:
            result["cash_drag"]["bench_cum_return_pct"] = benchmark["bench_cum_return_pct"]
            curve = benchmark.get("curve") or []
            if len(curve) >= 2 and curve[-2]["value"] > 0:
                result["cash_drag"]["bench_day_return_pct"] = (
                    (curve[-1]["value"] / curve[-2]["value"] - 1.0) * 100
                )
        result["asof"] = snapshot["as_of"]
        return result
    except Exception:
        traceback.print_exc()
        print("[attribution] attribution block failed, continuing")
        return None


def compute_data_quality_block(state: dict, px: dict, history, snapshot: dict) -> dict | None:
    """Flag missing/stale price data instead of letting it pass silently."""
    try:
        as_of = date.fromisoformat(snapshot["as_of"][:10])
        return analytics.data_quality_report(
            list(state["positions"].keys()), px, history, as_of,
        )
    except Exception:
        traceback.print_exc()
        print("[data-quality] check failed, continuing")
        return None


def _fmt(v: float | None, pattern: str = "{:+.2f}%", na: str = "n/a") -> str:
    return pattern.format(v) if v is not None else na


def write_journal(
    snapshot: dict,
    risk_rep: dict,
    strat: dict | None = None,
    fills: list[dict] | None = None,
    trade_note: str = "",
    mc_report: dict | None = None,
    realized: dict | None = None,
    benchmark: dict | None = None,
    attribution: dict | None = None,
    risk_decomp: dict | None = None,
    stress: dict | None = None,
    data_quality: dict | None = None,
) -> Path:
    JOURNAL_DIR.mkdir(parents=True, exist_ok=True)
    date = snapshot["as_of"][:10]
    path = JOURNAL_DIR / f"{date}.md"
    lines = [
        f"# Journal: {date}",
        "",
        f"**Total value:** ${snapshot['total_value']:.2f}  ",
        f"**P&L since inception:** ${snapshot['total_pnl_usd']:+.2f} ({snapshot['total_pnl_pct']:+.2f}%)  ",
        f"**Cash:** ${snapshot['cash']:.2f}  ",
        f"**Risk status:** {risk_rep['status']}  ",
        f"**Data quality:** {data_quality['status'] if data_quality else 'unknown'}",
        "",
    ]
    if data_quality and data_quality["issues"]:
        lines.append("## Data quality flags")
        for issue in data_quality["issues"]:
            lines.append(f"- {issue}")
        lines.append("")
    if risk_rep["flags"]:
        lines.append("## Risk flags")
        for f in risk_rep["flags"]:
            lines.append(f"- {f}")
        lines.append("")

    lines.append("## Trades today")
    if fills:
        lines.append("")
        lines.append("| Side | Ticker | Shares | Price | Notional | Cost | Realized |")
        lines.append("|------|--------|--------|-------|----------|------|----------|")
        for fl in fills:
            lines.append(
                f"| {fl['side']} | {fl['ticker']} | {fl['shares']:.4f} | ${fl['price']:.2f} | "
                f"${fl['notional']:.2f} | ${fl['cost']:.3f} | ${fl['realized_pnl']:+.2f} |"
            )
    else:
        lines.append(f"- None. {trade_note}".rstrip())
    lines.append("")

    if strat:
        lines.append("## Strategy")
        lines.append(
            f"- Regime: {'risk-on (SPY above 200d)' if strat['risk_on'] else 'RISK-OFF (SPY below 200d), satellite halved'}"
        )
        if strat["throttled"]:
            lines.append("- Drawdown throttle ACTIVE: satellite capped")
        lines.append(f"- Satellite budget: {strat['satellite_budget']*100:.0f}%")
        lines.append(f"- Selected: {', '.join(strat['selected']) or 'none'}")
        lines.append("")
        lines.append("### Target vs actual")
        lines.append("| Ticker | Sector | Target % | Actual % | Δ |")
        lines.append("|--------|--------|----------|----------|---|")
        cur_by = {p["ticker"]: p["weight_pct"] for p in snapshot["positions"]}
        names = sorted(set(strat["targets"]) | set(cur_by),
                       key=lambda t: -strat["targets"].get(t, 0.0))
        for t in names:
            tgt = strat["targets"].get(t, 0.0) * 100
            cur = cur_by.get(t, 0.0)
            lines.append(f"| {t} | {strategy.sector_of(t)} | {tgt:.1f}% | {cur:.1f}% | {cur - tgt:+.1f}pp |")
        lines.append("")
        lines.append("### Satellite signals (12-1 momentum rank)")
        lines.append("| Ticker | Momentum | Above 200d | Vol (ann) |")
        lines.append("|--------|----------|------------|-----------|")
        for s in strat["signals"]:
            lines.append(
                f"| {s['ticker']} | {s['momentum']*100:+.1f}% | {'yes' if s['above_trend'] else 'no'} | "
                f"{_fmt(s['vol'] * 100 if s['vol'] is not None else None, '{:.0f}%')} |"
            )
        lines.append("")

    lines.append("## Positions")
    lines.append("")
    lines.append("| Ticker | Shares | Cost | Price | MV | P&L | Weight | Sector |")
    lines.append("|--------|--------|------|-------|-----|-----|--------|--------|")
    for p in snapshot["positions"]:
        stale = " (stale)" if p.get("stale") else ""
        lines.append(
            f"| {p['ticker']} | {p['shares']:.4f} | ${p['cost_basis']:.2f} | ${p['price']:.2f}{stale} | "
            f"${p['market_value']:.2f} | ${p['pnl_usd']:+.2f} ({p['pnl_pct']:+.2f}%) | "
            f"{p['weight_pct']:.1f}% | {strategy.sector_of(p['ticker'])} |"
        )
    lines.append("")
    lines.append("## Sector exposure")
    for s, w in sorted(risk_rep["sector_weights"].items(), key=lambda x: -x[1]):
        lines.append(f"- {s}: {w:.1f}%")
    lines.append("")

    if realized:
        lines.append("## Realized performance")
        lines.append(
            f"_From the recorded equity curve ({realized['n_obs']} runs) — REALIZED, not "
            f"simulated. Annualized return and Calmar appear after "
            f"{analytics.MIN_OBS_ANNUALIZE} runs._"
        )
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("|--------|-------|")
        lines.append(f"| Cumulative return | {_fmt(realized['cum_return_pct'])} |")
        lines.append(f"| Annualized return | {_fmt(realized['ann_return_pct'])} |")
        lines.append(f"| Realized vol (ann) | {_fmt(realized['vol_ann_pct'], '{:.2f}%')} |")
        lines.append(f"| Realized Sharpe | {_fmt(realized['sharpe'], '{:.2f}')} |")
        lines.append(f"| Sortino | {_fmt(realized['sortino'], '{:.2f}')} |")
        lines.append(f"| Calmar | {_fmt(realized['calmar'], '{:.2f}')} |")
        lines.append(f"| Current drawdown | {_fmt(realized['current_drawdown_pct'])} |")
        lines.append(f"| Max drawdown | {_fmt(realized['max_drawdown_pct'])} |")
        if realized.get("trailing"):
            t = realized["trailing"]
            lines.append(f"| Trailing {t['window_runs']}-run return | {_fmt(t['return_pct'])} |")
        lines.append("")

    if benchmark:
        lines.append(f"## Benchmark comparison — {benchmark['source']}")
        lines.append(
            f"_Backfilled from inception. {benchmark['n_obs']} aligned daily returns; "
            f"beta/alpha/TE/IR/capture need {analytics.MIN_OBS_BETA}+._"
        )
        lines.append("")
        lines.append("| Metric | Value |")
        lines.append("|--------|-------|")
        lines.append(f"| Portfolio cum return | {_fmt(benchmark['port_cum_return_pct'])} |")
        lines.append(f"| Benchmark cum return | {_fmt(benchmark['bench_cum_return_pct'])} |")
        lines.append(f"| Active return (cum) | {_fmt(benchmark['active_return_cum_pct'])} |")
        lines.append(f"| Active return (1d) | {_fmt(benchmark['active_return_1d_pct'])} |")
        lines.append(f"| Beta | {_fmt(benchmark['beta'], '{:.2f}')} |")
        lines.append(f"| Alpha (CAPM, ann) | {_fmt(benchmark['alpha_ann_pct'])} |")
        lines.append(f"| Tracking error (ann) | {_fmt(benchmark['tracking_error_ann_pct'], '{:.2f}%')} |")
        lines.append(f"| Information ratio | {_fmt(benchmark['info_ratio'], '{:.2f}')} |")
        lines.append(f"| Up capture | {_fmt(benchmark['up_capture'], '{:.2f}')} |")
        lines.append(f"| Down capture | {_fmt(benchmark['down_capture'], '{:.2f}')} |")
        lines.append("")

    if attribution:
        lines.append("## Attribution")
        lines.append(
            "_Contribution to book return (pp = percentage points). Cumulative sums to "
            "total P&L %; cash contributes zero. 1d figures need prior closes + a prior "
            "recorded row._"
        )
        lines.append("")
        lines.append("| Ticker | Sector | 1d P&L | 1d contrib | Cum P&L | Cum contrib |")
        lines.append("|--------|--------|--------|------------|---------|-------------|")
        for r in attribution["positions"]:
            lines.append(
                f"| {r['ticker']} | {r['sector']} | {_fmt(r['day_pnl_usd'], '${:+.2f}')} | "
                f"{_fmt(r['day_contribution_pct'], '{:+.2f}pp')} | "
                f"{_fmt(r['cum_pnl_usd'], '${:+.2f}')} | "
                f"{_fmt(r['cum_contribution_pct'], '{:+.2f}pp')} |"
            )
        lines.append("")
        lines.append("### Sectors")
        lines.append("| Sector | Weight | 1d contrib | Cum contrib |")
        lines.append("|--------|--------|------------|-------------|")
        for s in attribution["sectors"]:
            lines.append(
                f"| {s['sector']} | {s['weight_pct']:.1f}% | "
                f"{_fmt(s['day_contribution_pct'], '{:+.2f}pp')} | "
                f"{_fmt(s['cum_contribution_pct'], '{:+.2f}pp')} |"
            )
        if attribution.get("day_attributed_pct") is not None:
            lines.append("")
            lines.append(
                f"_1d attributed: {attribution['day_attributed_pct']:+.2f}pp of a "
                f"{_fmt(attribution['cash_drag'].get('book_day_return_pct'))} book move; "
                f"residual {_fmt(attribution['day_residual_pct'], '{:+.2f}pp')} "
                f"(excluded marks, adjustment/timing)._"
            )
        if attribution.get("excluded_from_mark"):
            lines.append("")
            lines.append(
                f"_EXCLUDED from mark (no price — P&L hits the book total but cannot be "
                f"attributed): {', '.join(attribution['excluded_from_mark'])}._"
            )
        cd = attribution.get("cash_drag")
        if cd:
            lines.append("")
            lines.append("### Cash drag")
            lines.append(
                f"_Book holds {_fmt(cd['cash_weight_pct'], '{:.1f}%')} idle cash "
                f"(${cd['cash_usd']:.2f}). Sleeve = invested positions only; "
                f"drag = book minus sleeve._"
            )
            lines.append("")
            lines.append("| Return | 1d | Cumulative |")
            lines.append("|--------|----|------------|")
            lines.append(
                f"| Invested sleeve | {_fmt(cd['sleeve_day_return_pct'])} | "
                f"{_fmt(cd['sleeve_cum_return_pct'])} |"
            )
            lines.append(
                f"| Total book | {_fmt(cd['book_day_return_pct'])} | "
                f"{_fmt(cd['book_cum_return_pct'])} |"
            )
            lines.append(
                f"| Benchmark | {_fmt(cd.get('bench_day_return_pct'))} | "
                f"{_fmt(cd.get('bench_cum_return_pct'))} |"
            )
            lines.append(
                f"| Cash drag | {_fmt(cd['day_drag_pct'], '{:+.2f}pp')} | "
                f"{_fmt(cd['cum_drag_pct'], '{:+.2f}pp')} |"
            )
        lines.append("")

    if mc_report:
        lines.append("")
        lines.append("## Quant risk snapshot (Monte Carlo — SIMULATED)")
        lines.append(
            f"_{mc_report['n_paths']:,} paths × {mc_report['horizon_days']}d, "
            f"drift={mc_report['drift_source']}. Informational only, never blocks trades. Forward-looking simulation, "
            f"distinct from the realized metrics above._"
        )
        lines.append("")
        lines.append("| Metric | Value | Flag |")
        lines.append("|--------|-------|------|")

        def _flag(cond: bool) -> str:
            return "FLAG" if cond else "OK"

        from .risk import (
            VAR_LIMIT_USD,
            CVAR_LIMIT_USD,
            MEDIAN_MAXDD_LIMIT,
            P_RUIN_LIMIT,
        )
        lines.append(f"| VaR 95% (1d) | ${mc_report['var_1d_usd']:.2f} | "
                     f"{_flag(mc_report['var_1d_usd'] > VAR_LIMIT_USD)} |")
        lines.append(f"| CVaR 95% (1d) | ${mc_report['cvar_1d_usd']:.2f} | "
                     f"{_flag(mc_report['cvar_1d_usd'] > CVAR_LIMIT_USD)} |")
        lines.append(f"| Median MaxDD | {mc_report['median_max_drawdown']*100:.1f}% | "
                     f"{_flag(mc_report['median_max_drawdown'] < MEDIAN_MAXDD_LIMIT)} |")
        lines.append(f"| Sim Sharpe (ann) | {mc_report['sim_sharpe']:.2f} | --- |")
        lines.append(f"| Sim return (ann) | {mc_report['sim_return_ann']*100:+.1f}% | --- |")
        lines.append(f"| Sim vol (ann) | {mc_report['sim_vol_ann']*100:.1f}% | --- |")
        lines.append(
            f"| P(ruin < ${mc_report['ruin_threshold_usd']:.0f}) | "
            f"{mc_report['p_ruin']*100:.2f}% | "
            f"{_flag(mc_report['p_ruin'] > P_RUIN_LIMIT)} |"
        )

    if risk_decomp and risk_decomp.get("positions"):
        lines.append("")
        lines.append("## Risk decomposition (parametric, invested sleeve)")
        lines.append(
            f"_Gaussian 1d 95% VaR on the ${risk_decomp['sleeve_value_usd']:.2f} sleeve "
            f"(closed-form complement to the simulated MC VaR above). Sleeve vol "
            f"{risk_decomp['portfolio_vol_ann_pct']:.1f}% ann; diversification ratio "
            f"{_fmt(risk_decomp['diversification_ratio'], '{:.2f}')}; HHI "
            f"{_fmt(risk_decomp['hhi'], '{:.3f}')} → effective names "
            f"{_fmt(risk_decomp['effective_names'], '{:.1f}')}._"
        )
        if risk_decomp.get("excluded"):
            lines.append(
                f"_Excluded (no price history): {', '.join(risk_decomp['excluded'])}._"
            )
        lines.append("")
        lines.append("| Ticker | Weight | Vol (ann) | Component VaR (1d) | Risk contrib | Marginal VaR /+1pp |")
        lines.append("|--------|--------|-----------|--------------------|--------------|--------------------|")
        for r in risk_decomp["positions"]:
            lines.append(
                f"| {r['ticker']} | {r['weight_pct']:.1f}% | {r['vol_ann_pct']:.1f}% | "
                f"${r['component_var_1d_usd']:.2f} | {r['risk_contribution_pct']:.1f}% | "
                f"${r['marginal_var_1d_usd_per_pp']:+.2f} |"
            )
        lines.append(
            f"| **Total** | | | **${risk_decomp['var_1d_usd']:.2f}** | 100.0% | |"
        )

    if stress:
        lines.append("")
        lines.append("## Stress tests (deterministic thesis scenarios)")
        lines.append(
            "_Instant shocks on current positions; cash unshocked; SPY column is the "
            "scenario's assumed benchmark move. Active = book minus SPY, in pp._"
        )
        lines.append("")
        lines.append("| Scenario | Book Δ | Book Δ% | SPY Δ% | Active |")
        lines.append("|----------|--------|---------|--------|--------|")
        for sc in stress["scenarios"]:
            lines.append(
                f"| {sc['name']} | ${sc['book_impact_usd']:+.2f} | "
                f"{sc['book_return_pct']:+.2f}% | {sc['bench_return_pct']:+.2f}% | "
                f"{sc['active_pct']:+.2f}pp |"
            )
        lines.append("")
        for sc in stress["scenarios"]:
            lines.append(f"- **{sc['name']}** — {sc['description']}")

    path.write_text("\n".join(lines) + "\n")
    return path


def update_readme(snapshot: dict, history_count: int) -> None:
    if not README.exists():
        return
    text = README.read_text()
    marker_start = "<!-- LIVE_PNL_START -->"
    marker_end = "<!-- LIVE_PNL_END -->"
    if marker_start not in text or marker_end not in text:
        return
    pnl = snapshot["total_pnl_usd"]
    pnl_pct = snapshot["total_pnl_pct"]
    arrow = "UP" if pnl >= 0 else "DOWN"
    block_lines = [
        marker_start,
        f"**As of {snapshot['as_of'][:10]} (UTC)** — Day {history_count}",
        "",
        f"| Total value | P&L | P&L % | Cash | Holdings |",
        f"|-------------|-----|-------|------|----------|",
        f"| ${snapshot['total_value']:.2f} | ${pnl:+.2f} ({arrow}) | {pnl_pct:+.2f}% | ${snapshot['cash']:.2f} | ${snapshot['holdings_value']:.2f} |",
        "",
        "### Top holdings",
        "",
        "| Ticker | Weight | P&L % |",
        "|--------|--------|-------|",
    ]
    for p in snapshot["positions"][:6]:
        block_lines.append(f"| {p['ticker']} | {p['weight_pct']:.1f}% | {p['pnl_pct']:+.2f}% |")
    block_lines.append("")
    block_lines.append(marker_end)
    block = "\n".join(block_lines)
    pre = text.split(marker_start)[0]
    post = text.split(marker_end)[1]
    README.write_text(pre + block + post)


def main() -> int:
    state = portfolio.load()
    if not state.get("starting_capital"):
        print("[daily] new v2 book: $1,000 cash")
        state = new_state()

    held = list(state["positions"].keys())
    universe = sorted(set(strategy.all_tickers()) | set(held))
    try:
        history = prices.fetch_history(universe, days=max(HISTORY_DAYS, _history_window_days(state)))
    except Exception:
        traceback.print_exc()
        print("[daily] price history fetch failed; marking from latest closes only")
        history = pd.DataFrame()
    px = prices.latest_closes(history)
    missing_held = [t for t in held if t not in px]
    if missing_held:
        px.update(prices.fetch_close_prices(missing_held))
    if not px:
        print("[daily] no prices fetched, aborting")
        return 1

    # Dividends and splits before marking: raw closes drop on the ex-date,
    # so without this the book loses every dividend (and a split looks
    # like a crash).
    bar = _latest_bar(history)
    action_rows: list[dict] = []
    actions_ok = True
    if bar and state["positions"]:
        after = state.get("last_bar") or state.get("inception_date") or bar
        try:
            acts, failed = prices.fetch_actions(held)
        except Exception:
            traceback.print_exc()
            acts, failed = {}, held
        actions_ok = not failed
        action_rows = executor.apply_corporate_actions(state, acts, after, bar)
        append_trades(action_rows)

    snapshot = portfolio.mark_to_market(state, px)
    data_quality = compute_data_quality_block(state, px, history, snapshot)
    strat = compute_strategy_block(state, history, snapshot["total_value"])

    today = snapshot["as_of"][:10]
    fills: list[dict] = []
    trade_note = ""
    if not is_rebalance_day(state, today):
        trade_note = f"Holding; next rebalance on the first run of the week (last {state.get('last_rebalance')})."
    elif strat is None:
        trade_note = "Strategy targets unavailable (price history failed)."
    elif data_quality and data_quality.get("status") == "degraded" and state["positions"]:
        trade_note = "Skipped: data quality degraded, trading on bad prices is worse than waiting."
    else:
        fills = executor.rebalance(state, px, strat["targets"], meta=_meta())
        state["last_rebalance"] = today
        state["target_weights"] = strat["targets"]
        trade_note = "Rebalance day, everything already within the 2pp band."
        append_trades(fills)
        snapshot = portfolio.mark_to_market(state, px)
    if bar and actions_ok:
        # positions now on the book were held at this bar's close
        state["last_bar"] = bar
    if strat:
        state["target_weights"] = state.get("target_weights") or strat["targets"]
        state["strategy"] = {k: strat[k] for k in ("selected", "risk_on", "throttled", "satellite_budget")}
        state["strategy"]["signals"] = strat["signals"]
    state["peak_value"] = max(state.get("peak_value") or 0.0, snapshot["total_value"])

    risk_rep = risk.risk_report(snapshot)
    mc_report = risk.mc_risk_report(snapshot, history) if history is not None and not history.empty else None
    if mc_report:
        state["mc_report"] = {k: v for k, v in mc_report.items() if k != "veto_flags"}
        state["mc_report"]["flags"] = mc_report["veto_flags"]

    hist_days = _history_window_days(state)
    quant_like = {"history": history} if history is not None and not history.empty else None
    realized = compute_realized_block(state, snapshot)
    benchmark = compute_benchmark_block(state, snapshot, history, hist_days)
    attribution = compute_attribution_block(state, snapshot, history, benchmark)
    risk_decomp = compute_risk_decomp_block(snapshot, quant_like)
    stress = compute_stress_block(snapshot)
    for key, val in [("realized", realized), ("benchmark", benchmark), ("attribution", attribution),
                     ("risk_decomposition", risk_decomp), ("stress_tests", stress),
                     ("data_quality", data_quality)]:
        if val:
            state[key] = val

    bench_today = None
    if benchmark:
        past = [p for p in benchmark["curve"] if p["date"] <= today]
        if past:
            bench_today = past[-1]["value"]

    portfolio.append_history(
        snapshot, mc_report=mc_report, bl_run=bool(fills),
        bench_value=bench_today,
        data_status=data_quality["status"] if data_quality else "",
    )
    portfolio.save(state)

    write_journal(
        snapshot, risk_rep, strat=strat, fills=action_rows + fills, trade_note=trade_note,
        mc_report=mc_report, realized=realized, benchmark=benchmark,
        attribution=attribution, risk_decomp=risk_decomp, stress=stress,
        data_quality=data_quality,
    )

    history_rows = portfolio.HISTORY_PATH.read_text().strip().splitlines() if portfolio.HISTORY_PATH.exists() else []
    update_readme(snapshot, max(0, len(history_rows) - 1))

    print(f"[daily] total ${snapshot['total_value']:.2f}, "
          f"P&L ${snapshot['total_pnl_usd']:+.2f} ({snapshot['total_pnl_pct']:+.2f}%), "
          f"{len(fills)} trades, {len(action_rows)} dividends/splits")
    return 0


if __name__ == "__main__":
    sys.exit(main())
