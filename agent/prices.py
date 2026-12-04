"""yfinance wrapper.

Only COMPLETED daily bars are used: if a run fires while the US market is
still open (GitHub cron is often hours late), today's partial bar is
dropped so trades and marks use yesterday's close.

TICKER_ALIASES maps a symbol we hold to the symbol Yahoo now lists it
under (renames and redomiciles), so a rename never silently zeroes a
position the way BITF -> KEEL did in v1.
"""
from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pandas as pd
import yfinance as yf

TICKER_ALIASES = {
    "BITF": "KEEL",  # Bitfarms -> Keel Infrastructure, 2026-06
}
NY = ZoneInfo("America/New_York")
SESSION_CLOSE = time(16, 15)  # small buffer after the 16:00 ET close


def _yahoo(t: str) -> str:
    return TICKER_ALIASES.get(t, t)


def _completed(series: pd.Series, now: datetime | None = None) -> pd.Series:
    """Drop today's bar if the NY session has not closed yet."""
    if series.empty:
        return series
    now_ny = (now or datetime.now(timezone.utc)).astimezone(NY)
    last = pd.Timestamp(series.index[-1])
    last_date = last.tz_convert(NY).date() if last.tzinfo else last.date()
    if last_date == now_ny.date() and now_ny.time() < SESSION_CLOSE:
        return series.iloc[:-1]
    return series


def latest_closes(history: pd.DataFrame) -> dict[str, float]:
    """Last completed close per column of a fetch_history frame."""
    out = {}
    if history is None or history.empty:
        return out
    for t in history.columns:
        s = history[t].dropna()
        if not s.empty:
            out[t] = float(s.iloc[-1])
    return out


def fetch_close_prices(tickers: list[str]) -> dict[str, float]:
    """Return latest available close price per ticker.

    Uses the last 5 trading days and grabs the most recent close. Works
    whether the market is currently open or closed. Falls back to a
    serial per-ticker fetch for any ticker the batch download missed.
    """
    out: dict[str, float] = {}
    end = datetime.now(timezone.utc) + timedelta(days=1)
    start = end - timedelta(days=8)
    data = yf.download(
        tickers=" ".join(_yahoo(t) for t in tickers),
        start=start.strftime("%Y-%m-%d"),
        end=end.strftime("%Y-%m-%d"),
        progress=False,
        auto_adjust=True,
        group_by="ticker",
        threads=False,
    )
    for t in tickers:
        try:
            raw = data[_yahoo(t)]["Close"] if len(tickers) > 1 else data["Close"]
            series = _completed(raw.dropna())
            out[t] = float(series.iloc[-1])
        except Exception:
            pass
    missing = [t for t in tickers if t not in out]
    for t in missing:
        try:
            df = yf.Ticker(_yahoo(t)).history(period="7d", auto_adjust=True)
            series = _completed(df["Close"].dropna()) if not df.empty else df
            if len(series):
                out[t] = float(series.iloc[-1])
        except Exception as e:
            print(f"[prices] failed to fetch {t}: {e}")
    return out


def fetch_history(tickers: list[str], days: int = 90) -> pd.DataFrame:
    """Return a DataFrame of daily adjusted-close prices for the last `days` calendar days.

    Columns are tickers, index is trading date. Missing tickers are dropped.
    Used by quant/stats.py to estimate the rolling covariance matrix.
    """
    end = datetime.now(timezone.utc) + timedelta(days=1)
    start = end - timedelta(days=int(days * 1.6) + 10)  # buffer for weekends/holidays
    data = yf.download(
        tickers=" ".join(_yahoo(t) for t in tickers),
        start=start.strftime("%Y-%m-%d"),
        end=end.strftime("%Y-%m-%d"),
        progress=False,
        auto_adjust=True,
        group_by="ticker",
        threads=False,
    )
    frames = {}
    for t in tickers:
        try:
            if len(tickers) > 1:
                series = _completed(data[_yahoo(t)]["Close"].dropna())
            else:
                series = _completed(data["Close"].dropna())
            if len(series) >= 2:
                frames[t] = series
        except Exception:
            pass
    if not frames:
        return pd.DataFrame()
    df = pd.concat(frames, axis=1).sort_index().ffill().dropna(how="all")
    return df.tail(days)


def fetch_actions(tickers: list[str]) -> tuple[dict[str, list[dict]], list[str]]:
    """Recent dividends and splits per ticker, keyed by ex-date.

    Marks use raw closes, which drop by the dividend on the ex-date, so the
    cash has to be credited separately or the book never earns yield (SGOV
    pays its T-bill yield this way). Splits change the share count.

    Returns ({ticker: [{"date", "type", "value"}]}, failed_tickers).
    """
    out: dict[str, list[dict]] = {}
    failed: list[str] = []
    for t in tickers:
        try:
            acts = yf.Ticker(_yahoo(t)).actions
        except Exception as e:
            print(f"[prices] failed to fetch actions for {t}: {e}")
            failed.append(t)
            continue
        events = []
        if acts is not None and not acts.empty:
            for ts, row in acts.tail(30).iterrows():
                d = pd.Timestamp(ts)
                d = (d.tz_convert(NY) if d.tzinfo else d).date().isoformat()
                div = float(row.get("Dividends", 0) or 0)
                split = float(row.get("Stock Splits", 0) or 0)
                if div > 0:
                    events.append({"date": d, "type": "dividend", "value": div})
                if split > 0 and split != 1:
                    events.append({"date": d, "type": "split", "value": split})
        out[t] = events
    return out, failed
