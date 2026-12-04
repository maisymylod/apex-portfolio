"""executor: paper fills, bands, costs, realized P&L. No network."""
from __future__ import annotations

import pytest

from agent import executor, portfolio


def _state(cash=1000.0, positions=None):
    return {"cash": cash, "realized_pnl": 0.0, "positions": positions or {}}


def test_initial_buy_deploys_targets_and_pays_costs():
    st = _state()
    px = {"SPY": 500.0, "SGOV": 100.0}
    fills = executor.rebalance(st, px, {"SPY": 0.6, "SGOV": 0.4})
    assert {f["ticker"] for f in fills} == {"SPY", "SGOV"}
    assert st["positions"]["SPY"]["shares"] == pytest.approx(600 / 500, rel=1e-3)  # scaled for costs
    cost = sum(f["cost"] for f in fills)
    assert cost == pytest.approx(1000 * executor.COST_BPS / 1e4, rel=1e-3)
    assert st["cash"] >= 0
    assert executor.book_value(st, px) == pytest.approx(1000 - cost, abs=0.01)


def test_band_suppresses_small_drift():
    st = _state(cash=0.0, positions={
        "SPY": {"shares": 1.2, "cost_basis": 500.0},
        "SGOV": {"shares": 4.0, "cost_basis": 100.0},
    })
    px = {"SPY": 505.0, "SGOV": 100.0}  # SPY ~60.2% vs 60% target
    assert executor.plan_trades(st, px, {"SPY": 0.6, "SGOV": 0.4}) == []


def test_full_exit_and_sells_fund_buys():
    st = _state(cash=0.0, positions={"NVDA": {"shares": 2.0, "cost_basis": 100.0}})
    px = {"NVDA": 150.0, "SGOV": 100.0}
    fills = executor.rebalance(st, px, {"SGOV": 1.0})
    assert fills[0]["side"] == "SELL" and fills[0]["ticker"] == "NVDA"
    assert "NVDA" not in st["positions"]
    # realized = 2 x (150 - 100) minus sell cost
    assert st["realized_pnl"] == pytest.approx(100 - 300 * executor.COST_BPS / 1e4)
    assert st["cash"] >= 0
    assert st["positions"]["SGOV"]["shares"] > 2.9


def test_cash_never_negative_when_targets_overshoot():
    st = _state(cash=100.0)
    px = {"A": 10.0, "B": 10.0}
    executor.rebalance(st, px, {"A": 0.7, "B": 0.7})  # 140% of book
    assert st["cash"] >= 0


def test_partial_sell_books_realized_and_keeps_avg_cost():
    st = _state(cash=0.0, positions={"A": {"shares": 10.0, "cost_basis": 10.0}})
    px = {"A": 20.0}
    fills = executor.rebalance(st, px, {"A": 0.5}, band=0.0, min_trade=0.0)
    assert fills[0]["side"] == "SELL"
    assert st["positions"]["A"]["shares"] == pytest.approx(5.0)
    assert st["positions"]["A"]["cost_basis"] == 10.0
    assert st["realized_pnl"] == pytest.approx(50 - 100 * executor.COST_BPS / 1e4)


def test_missing_price_is_never_traded():
    st = _state(cash=0.0, positions={"KEEL": {"shares": 7.0, "cost_basis": 4.0, "last_price": 2.0}})
    trades = executor.plan_trades(st, {"SGOV": 100.0}, {"SGOV": 1.0})
    assert all(t["ticker"] != "KEEL" for t in trades)


def test_mark_to_market_carries_forward_missing_price():
    """Regression for v1's BITF->KEEL rename: a missing price must not zero a position."""
    st = {"starting_capital": 1000.0, "cash": 100.0, "positions": {
        "SPY": {"shares": 1.0, "cost_basis": 500.0},
        "BITF": {"shares": 10.0, "cost_basis": 4.0, "last_price": 6.0},
    }}
    snap = portfolio.mark_to_market(st, {"SPY": 510.0})
    assert snap["total_value"] == pytest.approx(100 + 510 + 60)
    assert snap["stale_prices"] == ["BITF"]
    bitf = next(p for p in snap["positions"] if p["ticker"] == "BITF")
    assert bitf["stale"] and bitf["market_value"] == pytest.approx(60.0)
    assert st["positions"]["SPY"]["last_price"] == 510.0


def test_completed_bar_drops_todays_partial_session():
    from datetime import datetime, timezone

    import pandas as pd

    from agent import prices

    s = pd.Series([1.0, 2.0], index=pd.to_datetime(["2026-12-02", "2026-12-03"]))
    midday = datetime(2026, 12, 3, 16, 20, tzinfo=timezone.utc)   # 11:20 ET
    evening = datetime(2026, 12, 3, 21, 30, tzinfo=timezone.utc)  # 16:30 ET
    assert prices._completed(s, now=midday).iloc[-1] == 1.0
    assert prices._completed(s, now=evening).iloc[-1] == 2.0
    assert prices._yahoo("BITF") == "KEEL"


def test_buys_never_leave_negative_cash_dust():
    """Regression: 6dp share rounding left cash at -$0.00007 on the first live run."""
    st = _state()
    px = {"SPY": 738.86, "QQQ": 666.26, "SGOV": 100.42, "AMD": 457.75, "ANET": 198.88, "BE": 225.79}
    tg = {"SPY": .30, "QQQ": .20, "SGOV": .35, "ANET": .0635, "AMD": .0485, "BE": .038}
    executor.rebalance(st, px, tg)
    assert st["cash"] >= 0.0


def test_existing_negative_dust_is_healed():
    st = _state(cash=-7.45e-05, positions={"SPY": {"shares": 1.0, "cost_basis": 500.0}})
    executor.apply_trades(st, [])
    assert st["cash"] == 0.0


def _held_book():
    return {"cash": 10.0, "positions": {
        "SGOV": {"shares": 3.0, "cost_basis": 100.0, "last_price": 100.4},
        "NVDA": {"shares": 0.5, "cost_basis": 1000.0, "last_price": 1200.0},
    }}


def test_dividend_credits_cash_once():
    st = _held_book()
    acts = {"SGOV": [{"date": "2026-12-01", "type": "dividend", "value": 0.33}]}
    rows = executor.apply_corporate_actions(st, acts, after="2026-11-30", through="2026-12-01")
    assert st["cash"] == pytest.approx(10.0 + 0.99)
    assert st["dividends_usd"] == pytest.approx(0.99)
    assert [r["side"] for r in rows] == ["DIV"]
    again = executor.apply_corporate_actions(st, acts, after="2026-11-30", through="2026-12-01")
    assert again == [] and st["cash"] == pytest.approx(10.99)


def test_events_outside_window_or_unheld_are_ignored():
    st = _held_book()
    acts = {
        "SGOV": [{"date": "2026-11-30", "type": "dividend", "value": 0.33},   # on `after`: not entitled
                 {"date": "2026-12-05", "type": "dividend", "value": 0.33}],  # future
        "SPY": [{"date": "2026-12-01", "type": "dividend", "value": 1.9}],    # not held
    }
    rows = executor.apply_corporate_actions(st, acts, after="2026-11-30", through="2026-12-01")
    assert rows == [] and st["cash"] == 10.0


def test_split_scales_shares_basis_and_last_price():
    st = _held_book()
    acts = {"NVDA": [{"date": "2026-12-01", "type": "split", "value": 10.0},
                     {"date": "2026-12-01", "type": "dividend", "value": 0.01}]}
    rows = executor.apply_corporate_actions(st, acts, after="2026-11-30", through="2026-12-01")
    pos = st["positions"]["NVDA"]
    assert pos["shares"] == pytest.approx(5.0)
    assert pos["cost_basis"] == pytest.approx(100.0)
    assert pos["last_price"] == pytest.approx(120.0)
    assert [r["side"] for r in rows] == ["SPLIT", "DIV"]
    assert st["cash"] == pytest.approx(10.0 + 5.0 * 0.01)  # dividend on post-split shares
