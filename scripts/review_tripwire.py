"""Strategy-review tripwire.

Standing instruction from the owner: if the book ever closes below
REVIEW_FLOOR_USD, the strategy gets reimagined. This script runs after the
daily agent. When the latest total is below the floor it prints the body of
a GitHub issue to stdout (and exits 0); otherwise it prints nothing.

The workflow turns that output into a `strategy-review` issue (only if none
is open), and a scheduled agent picks the issue up and does the research.
See STRATEGY_REVIEW.md for what that agent must do.
"""
from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REVIEW_FLOOR_USD = 950.0


def main() -> int:
    hist = ROOT / "state" / "history.csv"
    port = ROOT / "state" / "portfolio.json"
    if not hist.exists():
        return 0
    rows = list(csv.DictReader(hist.open()))
    if not rows:
        return 0
    last = rows[-1]
    total = float(last["total_value"])
    if total >= REVIEW_FLOOR_USD:
        return 0
    state = json.loads(port.read_text()) if port.exists() else {}
    bench = state.get("benchmark") or {}
    strat = state.get("strategy") or {}
    spy = bench.get('bench_cum_return_pct')
    spy_s = f"{spy:+.2f}%" if spy is not None else "n/a"
    peak = max(float(r["total_value"]) for r in rows)
    print(f"""The v2 book closed at **${total:,.2f}** on {last['date_utc']}, below the ${REVIEW_FLOOR_USD:,.0f} review floor.

Standing instruction: if the book drops below ${REVIEW_FLOOR_USD:,.0f}, reimagine the strategy.

| | |
|---|---|
| Total value | ${total:,.2f} |
| Peak | ${peak:,.2f} |
| Book return | {float(last['pnl_pct']):+.2f}% |
| SPY return, same window | {spy_s} |
| Regime | {'risk-on' if strat.get('risk_on', True) else 'RISK-OFF'} |
| Drawdown throttle | {'active' if strat.get('throttled') else 'off'} |
| Satellite selected | {', '.join(strat.get('selected') or []) or 'none'} |

The review agent follows STRATEGY_REVIEW.md: diagnose, backtest alternatives, open a PR. Nothing merges without the owner's go.
""")
    return 0


if __name__ == "__main__":
    sys.exit(main())
