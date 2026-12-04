"""scripts/review_tripwire.evaluate. No network, no files."""
from __future__ import annotations

import importlib.util
from pathlib import Path

_spec = importlib.util.spec_from_file_location(
    "review_tripwire", Path(__file__).resolve().parents[2] / "scripts" / "review_tripwire.py")
tw = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(tw)


def _rows(*values):
    return [{"date_utc": f"2026-12-{i + 1:02d}", "total_value": f"{v:.2f}", "pnl_pct": f"{(v / 1000 - 1) * 100:.2f}"}
            for i, v in enumerate(values)]


def test_quiet_above_floor_and_near_peak():
    assert tw.evaluate(_rows(1000, 1010, 990), {}) is None
    assert tw.evaluate([], {}) is None


def test_single_close_below_floor_fires():
    title, body = tw.evaluate(_rows(1000, 949.99), {})
    assert "below $950" in title and "$949.99" in body


def test_drawdown_from_higher_peak_fires_above_floor():
    title, body = tw.evaluate(_rows(1000, 1200, 1075), {})
    assert "below its peak" in title and "10.4%" in body
    assert tw.evaluate(_rows(1000, 1200, 1085), {}) is None


def test_state_peak_counts_even_if_history_trimmed():
    assert tw.evaluate(_rows(1075), {"peak_value": 1200}) is not None
