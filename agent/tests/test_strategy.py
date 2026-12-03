"""strategy.target_weights on synthetic prices. No network."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from agent import strategy


def _frame(trends: dict[str, float], n: int = 480, vol: float = 0.01, seed: int = 1) -> pd.DataFrame:
    """Each ticker drifts at its own daily rate. Unlisted tickers are flat-ish."""
    rng = np.random.default_rng(seed)
    idx = pd.date_range("2025-01-01", periods=n, freq="D")
    cols = strategy.all_tickers()
    out = {}
    for t in cols:
        mu = trends.get(t, 0.0)
        out[t] = 100 * np.exp(np.cumsum(rng.normal(mu, vol, n)))
    return pd.DataFrame(out, index=idx)


UP = 0.003
DOWN = -0.003


def test_weights_sum_to_one_and_core_fixed():
    px = _frame({t: UP for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    out = strategy.target_weights(px)
    w = out["weights"]
    assert sum(w.values()) == pytest.approx(1.0)
    assert w["SPY"] == pytest.approx(0.30)
    assert w["QQQ"] == pytest.approx(0.20)
    assert all(v >= 0 for v in w.values())
    assert len(out["selected"]) == strategy.TOP_N


def test_name_and_sector_caps_respected():
    px = _frame({t: UP for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    w = strategy.target_weights(px)["weights"]
    sectors: dict[str, float] = {}
    for t, v in w.items():
        if t in strategy.SATELLITE_UNIVERSE:
            assert v <= strategy.NAME_CAP + 1e-9
            s = strategy.sector_of(t)
            sectors[s] = sectors.get(s, 0.0) + v
    assert all(v <= strategy.SECTOR_CAP + 1e-9 for v in sectors.values())


def test_downtrending_names_go_to_tbills():
    px = _frame({t: DOWN for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    out = strategy.target_weights(px)
    assert out["selected"] == []
    w = out["weights"]
    assert not any(t in strategy.SATELLITE_UNIVERSE for t in w)
    assert w[strategy.CASH_PROXY] == pytest.approx(0.50)


def test_partial_selection_leaves_unfilled_slots_in_tbills():
    ups = list(strategy.SATELLITE_UNIVERSE)[:3]
    px = _frame({t: (UP if t in ups else DOWN) for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    out = strategy.target_weights(px)
    assert set(out["selected"]) == set(ups)
    sat = sum(v for t, v in out["weights"].items() if t in strategy.SATELLITE_UNIVERSE)
    assert sat <= strategy.SATELLITE_WEIGHT * 3 / strategy.TOP_N + 1e-9


def test_regime_switch_halves_satellite():
    on = _frame({t: UP for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    off = on.copy()
    # SPY crashes in the last month: below its 200d average
    off["SPY"] = on["SPY"].copy()
    off.iloc[-20:, off.columns.get_loc("SPY")] = on["SPY"].iloc[-200:].mean() * 0.8
    a = strategy.target_weights(on)
    b = strategy.target_weights(off)
    assert a["risk_on"] and not b["risk_on"]
    assert b["satellite_budget"] == pytest.approx(a["satellite_budget"] / 2)


def test_drawdown_throttle_caps_satellite():
    px = _frame({t: UP for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    out = strategy.target_weights(px, peak_value=1000, current_value=850)
    assert out["throttled"]
    assert out["satellite_budget"] == pytest.approx(strategy.DD_SATELLITE_CAP)
    calm = strategy.target_weights(px, peak_value=1000, current_value=950)
    assert not calm["throttled"]


def test_short_history_names_are_skipped():
    px = _frame({t: UP for t in strategy.SATELLITE_UNIVERSE} | {"SPY": UP})
    px.loc[px.index[:-100], "TLN"] = np.nan  # recent IPO
    out = strategy.target_weights(px)
    assert "TLN" not in out["signals"].index
