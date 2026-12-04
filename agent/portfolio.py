"""Portfolio state I/O and metrics."""
from __future__ import annotations

import csv
import json
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from pathlib import Path

STATE_DIR = Path(__file__).resolve().parent.parent / "state"
PORTFOLIO_PATH = STATE_DIR / "portfolio.json"
HISTORY_PATH = STATE_DIR / "history.csv"


@dataclass
class Position:
    ticker: str
    shares: float
    cost_basis: float  # per-share avg
    thesis: str
    conviction: str


def load() -> dict:
    if not PORTFOLIO_PATH.exists():
        return {
            "starting_capital": None,
            "cash": None,
            "positions": {},
            "inception_date": None,
            "last_run": None,
        }
    with PORTFOLIO_PATH.open() as f:
        return json.load(f)


def save(state: dict) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state["last_run"] = datetime.now(timezone.utc).isoformat()
    with PORTFOLIO_PATH.open("w") as f:
        json.dump(state, f, indent=2)


def mark_to_market(state: dict, prices: dict[str, float]) -> dict:
    """Return a snapshot dict with current values, P&L, etc.

    A position with no price today is marked at its stored last_price and
    flagged stale. It is never dropped: dropping it is how v1 silently lost
    its BITF value when the ticker was renamed.
    """
    positions = []
    holdings_value = 0.0
    stale = []
    for ticker, pos in state["positions"].items():
        px = prices.get(ticker)
        if px is None:
            px = pos.get("last_price") or pos.get("cost_basis")
            stale.append(ticker)
        else:
            pos["last_price"] = px
        mv = pos["shares"] * px
        cost = pos["shares"] * pos["cost_basis"]
        pnl = mv - cost
        pnl_pct = (pnl / cost * 100) if cost > 0 else 0.0
        positions.append({
            "ticker": ticker,
            "shares": pos["shares"],
            "cost_basis": pos["cost_basis"],
            "price": px,
            "market_value": mv,
            "pnl_usd": pnl,
            "pnl_pct": pnl_pct,
            "weight_pct": 0.0,  # filled below
            "sector": pos.get("sector", ""),
            "thesis": pos.get("thesis", ""),
            "stale": ticker in stale,
        })
        holdings_value += mv
    total_value = holdings_value + state["cash"]
    for p in positions:
        p["weight_pct"] = (p["market_value"] / total_value * 100) if total_value else 0.0
    starting = state["starting_capital"]
    total_pnl = total_value - starting if starting else 0.0
    total_pnl_pct = (total_pnl / starting * 100) if starting else 0.0
    return {
        "as_of": datetime.now(timezone.utc).isoformat(),
        "positions": sorted(positions, key=lambda x: -x["market_value"]),
        "cash": state["cash"],
        "holdings_value": holdings_value,
        "total_value": total_value,
        "starting_capital": starting,
        "total_pnl_usd": total_pnl,
        "total_pnl_pct": total_pnl_pct,
        "realized_pnl": state.get("realized_pnl", 0.0),
        "dividends_usd": state.get("dividends_usd", 0.0),
        "stale_prices": stale,
    }


# Schema contract: columns are APPEND-ONLY. In v2 the "bl_run" column means
# "trades executed today" (1/0); the name is kept so app.js keeps parsing.
# daily.py reads index 1 and
# docs/app.js destructures indices 0-10 positionally; extra trailing columns
# are ignored by both, but inserting or reordering breaks them.
HISTORY_HEADER = [
    "date_utc", "total_value", "cash", "holdings_value", "pnl_usd", "pnl_pct",
    "var_95_usd", "cvar_95_usd", "sim_sharpe", "p_ruin", "bl_run",
    "bench_value", "data_status",
]


def append_history(
    snapshot: dict,
    mc_report: dict | None = None,
    bl_run: bool = False,
    bench_value: float | None = None,
    data_status: str = "",
) -> None:
    """Append one row to state/history.csv. New columns are filled when
    available; legacy rows just have empty cells in the new columns.

    Migrates an older (shorter) header to the current header in place
    if needed, without rewriting existing data rows.
    """
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    if HISTORY_PATH.exists():
        existing = HISTORY_PATH.read_text().splitlines()
        if existing and existing[0].split(",") != HISTORY_HEADER:
            existing[0] = ",".join(HISTORY_HEADER)
            HISTORY_PATH.write_text("\n".join(existing) + "\n")
    else:
        with HISTORY_PATH.open("w", newline="") as f:
            csv.writer(f).writerow(HISTORY_HEADER)

    var_v = f"{mc_report['var_1d_usd']:.2f}" if mc_report else ""
    cvar_v = f"{mc_report['cvar_1d_usd']:.2f}" if mc_report else ""
    sharpe_v = f"{mc_report['sim_sharpe']:.3f}" if mc_report else ""
    pruin_v = f"{mc_report['p_ruin']:.4f}" if mc_report else ""
    bl_v = "1" if bl_run else "0"
    bench_v = f"{bench_value:.2f}" if bench_value is not None else ""

    with HISTORY_PATH.open("a", newline="") as f:
        csv.writer(f).writerow([
            snapshot["as_of"][:10],
            f"{snapshot['total_value']:.2f}",
            f"{snapshot['cash']:.2f}",
            f"{snapshot['holdings_value']:.2f}",
            f"{snapshot['total_pnl_usd']:.2f}",
            f"{snapshot['total_pnl_pct']:.2f}",
            var_v, cvar_v, sharpe_v, pruin_v, bl_v,
            bench_v, data_status,
        ])
