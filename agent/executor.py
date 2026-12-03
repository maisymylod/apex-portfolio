"""Paper executor: turns target weights into fills against a state dict.

State shape (same as state/portfolio.json):
    {"cash": float, "realized_pnl": float,
     "positions": {ticker: {"shares", "cost_basis", "thesis", "sector",
                            "bought_at", "last_price"}}}

Rules:
  * A held name is traded when its weight drifts more than BAND from target,
    or when its target is zero (full exit). A name not yet held is bought
    whenever its target is above zero.
  * Trades smaller than MIN_TRADE_USD are skipped (except full exits).
  * Sells run before buys; buys are scaled down if cash would go negative.
  * Every fill pays COST_BPS of notional, deducted from cash.
  * Cost basis is average cost; sells book realized P&L.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone

BAND = 0.02
MIN_TRADE_USD = 5.0
COST_BPS = 5.0
SHARE_DECIMALS = 6
CASH_DUST = 1e-3  # sub-cent float residue is treated as zero


def _floor_shares(x: float) -> float:
    """Round DOWN so a buy can never spend more cash than it was sized for."""
    q = 10 ** SHARE_DECIMALS
    return math.floor(x * q) / q


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def book_value(state: dict, prices: dict[str, float]) -> float:
    hv = 0.0
    for t, pos in state["positions"].items():
        px = prices.get(t, pos.get("last_price"))
        if px is not None:
            hv += pos["shares"] * px
    return hv + state["cash"]


def plan_trades(
    state: dict,
    prices: dict[str, float],
    targets: dict[str, float],
    band: float = BAND,
    min_trade: float = MIN_TRADE_USD,
) -> list[dict]:
    """Return a list of {ticker, side, shares, price, notional} without mutating state."""
    total = book_value(state, prices)
    if total <= 0:
        return []
    trades = []
    tickers = set(state["positions"]) | {t for t, w in targets.items() if w > 0}
    for t in sorted(tickers):
        px = prices.get(t)
        if px is None or px <= 0:
            continue  # never trade on a missing price
        held = state["positions"].get(t, {}).get("shares", 0.0)
        cur_w = held * px / total
        tgt_w = targets.get(t, 0.0)
        full_exit = tgt_w == 0 and held > 0
        new_entry = tgt_w > 0 and held == 0
        if not (full_exit or new_entry or abs(cur_w - tgt_w) > band):
            continue
        delta_usd = tgt_w * total - held * px
        if not full_exit and abs(delta_usd) < min_trade:
            continue
        shares = held if full_exit else round(abs(delta_usd) / px, SHARE_DECIMALS)
        if shares <= 0:
            continue
        side = "SELL" if delta_usd < 0 else "BUY"
        trades.append({"ticker": t, "side": side, "shares": shares,
                       "price": px, "notional": shares * px})
    # sells first so their cash funds the buys
    trades.sort(key=lambda x: (x["side"] != "SELL", x["ticker"]))
    return trades


def apply_trades(
    state: dict,
    trades: list[dict],
    cost_bps: float = COST_BPS,
    meta: dict[str, dict] | None = None,
    ts: str | None = None,
) -> list[dict]:
    """Mutate state with the trades. Returns the fills actually executed."""
    ts = ts or _now()
    meta = meta or {}
    fills = []
    if -CASH_DUST < state["cash"] < 0:
        state["cash"] = 0.0
    state.setdefault("realized_pnl", 0.0)
    buys = [t for t in trades if t["side"] == "BUY"]
    sells = [t for t in trades if t["side"] == "SELL"]

    for tr in sells:
        t, px = tr["ticker"], tr["price"]
        pos = state["positions"][t]
        sh = min(tr["shares"], pos["shares"])
        notional = sh * px
        cost = notional * cost_bps / 1e4
        realized = (px - pos["cost_basis"]) * sh - cost
        state["cash"] += notional - cost
        state["realized_pnl"] += realized
        pos["shares"] = round(pos["shares"] - sh, SHARE_DECIMALS)
        pos["last_price"] = px
        if pos["shares"] <= 1e-6:
            del state["positions"][t]
        fills.append({"ts": ts, "ticker": t, "side": "SELL", "shares": sh, "price": px,
                      "notional": notional, "cost": cost, "realized_pnl": realized})

    need = sum(b["notional"] * (1 + cost_bps / 1e4) for b in buys)
    scale = min(1.0, state["cash"] / need) if need > 0 else 1.0
    for tr in buys:
        t, px = tr["ticker"], tr["price"]
        sh = _floor_shares(tr["shares"] * scale)
        if sh <= 0:
            continue
        notional = sh * px
        cost = notional * cost_bps / 1e4
        if notional + cost > state["cash"] + 1e-9:
            sh = _floor_shares(state["cash"] / (px * (1 + cost_bps / 1e4)))
            notional, cost = sh * px, sh * px * cost_bps / 1e4
            if sh <= 0:
                continue
        state["cash"] -= notional + cost
        pos = state["positions"].get(t)
        if pos is None:
            m = meta.get(t, {})
            pos = state["positions"][t] = {
                "shares": 0.0, "cost_basis": px, "bought_at": ts,
                "thesis": m.get("thesis", ""), "sector": m.get("sector", ""),
            }
        new_sh = pos["shares"] + sh
        pos["cost_basis"] = (pos["cost_basis"] * pos["shares"] + px * sh) / new_sh
        pos["shares"] = round(new_sh, SHARE_DECIMALS)
        pos["last_price"] = px
        fills.append({"ts": ts, "ticker": t, "side": "BUY", "shares": sh, "price": px,
                      "notional": notional, "cost": cost, "realized_pnl": 0.0})
    if abs(state["cash"]) < CASH_DUST:
        state["cash"] = 0.0
    return fills


def rebalance(state: dict, prices: dict[str, float], targets: dict[str, float],
              meta: dict[str, dict] | None = None, ts: str | None = None, **kw) -> list[dict]:
    band = kw.pop("band", BAND)
    min_trade = kw.pop("min_trade", MIN_TRADE_USD)
    trades = plan_trades(state, prices, targets, band=band, min_trade=min_trade)
    return apply_trades(state, trades, meta=meta, ts=ts, **kw)
