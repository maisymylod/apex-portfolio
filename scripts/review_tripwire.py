"""Strategy-review tripwire.

Standing instruction from the owner: if the book ever closes below
REVIEW_FLOOR_USD, the strategy gets reimagined. A fixed dollar floor stops
meaning much once the book has grown (from a $1,200 peak, $960 is a 20%
loss and still above $950), so a fall of REVIEW_DRAWDOWN from the peak
trips it too.

Runs after the daily agent. When either trigger hits, it prints an issue
title on the first line and the body after it (exit 0); otherwise it
prints nothing. The workflow turns that into a `strategy-review` issue
(only if none is open), and a review agent picks it up. See
STRATEGY_REVIEW.md for what that agent must do.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVIEW_FLOOR_USD = 950.0
REVIEW_DRAWDOWN = 0.10  # below the strategy's own 12% throttle, so review comes first


def evaluate(rows: list[dict], state: dict) -> tuple[str, str] | None:
    """(title, body) when a trigger hits, else None."""
    if not rows:
        return None
    last = rows[-1]
    total = float(last["total_value"])
    peak = max([float(r["total_value"]) for r in rows] + [float(state.get("peak_value") or 0)])
    dd = 1 - total / peak if peak > 0 else 0.0
    below_floor = total < REVIEW_FLOOR_USD
    deep_dd = dd >= REVIEW_DRAWDOWN
    if not (below_floor or deep_dd):
        return None
    if below_floor:
        title = f"Strategy review: book closed below ${REVIEW_FLOOR_USD:,.0f}"
        why = f"below the ${REVIEW_FLOOR_USD:,.0f} review floor"
    else:
        title = f"Strategy review: book {dd:.0%} below its peak"
        why = f"{dd:.1%} below its ${peak:,.2f} peak (review at {REVIEW_DRAWDOWN:.0%})"
    bench = state.get("benchmark") or {}
    strat = state.get("strategy") or {}
    spy = bench.get("bench_cum_return_pct")
    spy_s = f"{spy:+.2f}%" if spy is not None else "n/a"
    body = f"""The v2 book closed at **${total:,.2f}** on {last['date_utc']}, {why}.

Standing instruction: if the book drops below ${REVIEW_FLOOR_USD:,.0f}, reimagine the strategy. A {REVIEW_DRAWDOWN:.0%} fall from the peak counts too.

| | |
|---|---|
| Total value | ${total:,.2f} |
| Peak | ${peak:,.2f} |
| Drawdown from peak | {dd:.1%} |
| Book return | {float(last['pnl_pct']):+.2f}% |
| SPY return, same window | {spy_s} |
| Regime | {'risk-on' if strat.get('risk_on', True) else 'RISK-OFF'} |
| Drawdown throttle | {'active' if strat.get('throttled') else 'off'} |
| Satellite selected | {', '.join(strat.get('selected') or []) or 'none'} |

The review agent follows STRATEGY_REVIEW.md: diagnose, backtest alternatives, open a PR. Nothing merges without the owner's go.
"""
    return title, body


def main() -> int:
    hist = ROOT / "state" / "history.csv"
    port = ROOT / "state" / "portfolio.json"
    if not hist.exists():
        return 0
    rows = list(csv.DictReader(hist.open()))
    state = json.loads(port.read_text()) if port.exists() else {}
    out = evaluate(rows, state)
    if out:
        print(out[0])
        print(out[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
