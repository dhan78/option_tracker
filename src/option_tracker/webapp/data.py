"""Data layer for the Highcharts dashboard.

Reuses the existing :class:`Ticker` and :class:`Nasdaq_Leap` classes from
``pc_utils`` for network access and Black-Scholes IV math, but returns plain
JSON-serialisable dictionaries instead of Plotly figures so the plotting can be
done client-side with Highcharts.

Only the two dashboards requested are reproduced:

* Option chain (PUT/CALL open-interest, volume, price and IV per expiry).
* LEAP options (long-dated call theta curves with click-through drill-downs).

Replay history, per-contract option history and the target-closing-price model
are intentionally omitted.
"""

from __future__ import annotations

import math
import re
import sqlite3
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd

from option_tracker.utils.pc_utils import (
    Ticker,
    Nasdaq_Leap,
    db,
    get_risk_free_rate,
    get_headers,
    http_get,
    et_now,
    trading_days_to_expiry,
    is_regular_session,
    MIN_TENOR_DAYS,
)


# Default ticker + validator. The symbol is threaded through every request so that
# separate browser tabs (e.g. TSLA and SPCX) stay fully independent server-side.
DEFAULT_TICKER = "TSLA"

# Long-lived so its threads keep their pooled HTTP sessions between refreshes.
_prefetch_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix="nasdaq-prefetch")


def _norm_ticker(t):
    """Uppercase + validate a ticker symbol; fall back to the default if invalid."""
    if not t:
        return DEFAULT_TICKER
    t = str(t).strip().upper()
    return t if re.fullmatch(r"[A-Z]{1,6}", t) else DEFAULT_TICKER


# Per-ticker Ticker instances, payload caches and spot caches (lazy, keyed by symbol).
_ticker_lock = threading.Lock()
_tickers = {}

_cache_lock = threading.Lock()  # guards _build_locks only
_build_locks = {}  # ticker -> Lock: one rebuild per ticker at a time, tickers rebuild in parallel
_caches = {}  # ticker -> {"ts", "payload"}

# Tickers requested this run, so the background recorder knows what to keep filling.
_seen_tickers = {DEFAULT_TICKER}


def get_tracked_tickers():
    return list(_seen_tickers)


# Per-ticker in-memory pin history (survives page refreshes; ~1h gap = new session).
_pin_lock = threading.Lock()
_pin_hist = {}  # ticker -> list of snapshots


def record_pin(gex, atm_iv=None, ticker=DEFAULT_TICKER):
    """Append a pin snapshot (spot/flip/walls/total GEX/ATM IV) to the ticker's buffer."""
    if not gex:
        return
    ticker = _norm_ticker(ticker)
    # ET-wall-clock pinned to UTC, matching the spot chart's Nasdaq timestamp convention.
    now = et_now().replace(tzinfo=timezone.utc).timestamp() * 1000.0
    with _pin_lock:
        hist = _pin_hist.setdefault(ticker, [])
        if hist:
            gap = now - hist[-1]["t"]
            if gap < 3000:
                return  # dedupe rapid re-polls
            if gap > 3_600_000:
                hist.clear()  # >1h idle => new trading session
        hist.append({
            "t": now,
            "spot": _to_float(gex.get("spot")),
            "flip": _to_float(gex.get("flip")),
            "put_wall": _to_float(gex.get("put_wall")),
            "call_wall": _to_float(gex.get("call_wall")),
            "total_mm": _to_float(gex.get("total_mm")),
            "atm_iv": _to_float(atm_iv),
        })
        if len(hist) > 2500:
            del hist[0]


def get_pin_history(ticker=DEFAULT_TICKER):
    with _pin_lock:
        return list(_pin_hist.get(_norm_ticker(ticker), []))


# ── Daily ATM-IV persistence (SQLite) ────────────────────────────────────────
# Tracks each session's IV high/low/close so we can rank today's vol against
# history and know what IV was realistically sellable (the daily peak that later
# got crushed) before writing a covered call.
_iv_db_lock = threading.Lock()


def _iv_db_conn():
    conn = sqlite3.connect(db.DB_PATH, timeout=5)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(iv_daily)").fetchall()]
    # Migrate the original single-ticker table (PK=date, no ticker column) in place.
    if cols and "ticker" not in cols:
        conn.execute("ALTER TABLE iv_daily RENAME TO iv_daily_legacy")
        cols = []
    if not cols:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS iv_daily (
                ticker     TEXT,
                date       TEXT,
                iv_open    REAL,
                iv_high    REAL,
                iv_low     REAL,
                iv_close   REAL,
                iv_high_tm TEXT,
                updated_tm TEXT,
                PRIMARY KEY (ticker, date)
            )"""
        )
        try:
            if conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='iv_daily_legacy'").fetchone():
                conn.execute(
                    "INSERT OR IGNORE INTO iv_daily(ticker,date,iv_open,iv_high,iv_low,iv_close,iv_high_tm,updated_tm)"
                    " SELECT 'TSLA',date,iv_open,iv_high,iv_low,iv_close,iv_high_tm,updated_tm FROM iv_daily_legacy"
                )
                conn.execute("DROP TABLE iv_daily_legacy")
                conn.commit()
        except Exception:
            traceback.print_exc()
    have = {r[1] for r in conn.execute("PRAGMA table_info(iv_daily)").fetchall()}
    for col, typ in (("cm30_close", "REAL"), ("cm7_close", "REAL"), ("earn30", "INTEGER"),
                     ("dte1_iv", "REAL"), ("dte1_expiry", "TEXT"), ("dte1_weekend", "INTEGER")):
        if col not in have:
            conn.execute(f"ALTER TABLE iv_daily ADD COLUMN {col} {typ}")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS iv_intraday (
            ticker  TEXT,
            date    TEXT,
            bucket  TEXT,
            dte1_iv REAL,
            PRIMARY KEY (ticker, date, bucket)
        )"""
    )
    return conn


_intraday_pruned = {}  # ticker -> date last pruned
_INTRADAY_KEEP_DAYS = 120


def _bucket(dt, minutes=5):
    return f"{dt.hour:02d}:{dt.minute // minutes * minutes:02d}"


def record_iv_daily(atm_iv, market_status=None, ticker=DEFAULT_TICKER, cm30=None, cm7=None, earn30=None, dte1=None):
    """Upsert today's ATM-IV OHLC row plus constant-maturity / 1DTE closes. Only captures during market hours."""
    if atm_iv is None:
        return
    if market_status is not None and not is_regular_session(market_status):
        return  # skip pre/post-market and weekends so peaks reflect live sessions
    iv = _to_float(atm_iv)
    if iv is None or iv <= 0:
        return
    ticker = _norm_ticker(ticker)
    now = et_now()
    d, tm = now.strftime("%Y-%m-%d"), now.strftime("%H:%M:%S")
    with _iv_db_lock:
        conn = _iv_db_conn()
        try:
            cur = conn.cursor()
            row = cur.execute(
                "SELECT iv_high, iv_low, iv_high_tm FROM iv_daily WHERE ticker=? AND date=?", (ticker, d)
            ).fetchone()
            if row is None:
                cur.execute(
                    "INSERT INTO iv_daily(ticker,date,iv_open,iv_high,iv_low,iv_close,iv_high_tm,updated_tm)"
                    " VALUES(?,?,?,?,?,?,?,?)",
                    (ticker, d, iv, iv, iv, iv, tm, tm),
                )
            else:
                hi, lo, hi_tm = row
                new_hi, new_hi_tm = (iv, tm) if hi is None or iv > hi else (hi, hi_tm)
                new_lo = iv if lo is None or iv < lo else lo
                cur.execute(
                    "UPDATE iv_daily SET iv_high=?, iv_low=?, iv_close=?, iv_high_tm=?, updated_tm=? WHERE ticker=? AND date=?",
                    (new_hi, new_lo, iv, new_hi_tm, tm, ticker, d),
                )
            # Last in-session sample wins, so the stored value is the ~4pm close.
            cur.execute(
                "UPDATE iv_daily SET cm30_close=COALESCE(?, cm30_close), cm7_close=COALESCE(?, cm7_close),"
                " earn30=COALESCE(?, earn30) WHERE ticker=? AND date=?",
                (_to_float(cm30), _to_float(cm7), None if earn30 is None else int(bool(earn30)), ticker, d),
            )
            d1 = _to_float((dte1 or {}).get("iv"))
            if d1 is not None and d1 > 0:
                cur.execute(
                    "UPDATE iv_daily SET dte1_iv=?, dte1_expiry=?, dte1_weekend=? WHERE ticker=? AND date=?",
                    (d1, dte1.get("expiry"), int(bool(dte1.get("weekend"))), ticker, d),
                )
                cur.execute(
                    "INSERT OR REPLACE INTO iv_intraday(ticker,date,bucket,dte1_iv) VALUES(?,?,?,?)",
                    (ticker, d, _bucket(now), d1),
                )
            if _intraday_pruned.get(ticker) != d:
                cutoff = (now - pd.Timedelta(days=_INTRADAY_KEEP_DAYS)).strftime("%Y-%m-%d")
                cur.execute("DELETE FROM iv_intraday WHERE ticker=? AND date<?", (ticker, cutoff))
                _intraday_pruned[ticker] = d
            conn.commit()
        except Exception:
            traceback.print_exc()
        finally:
            conn.close()


def _percentile(sorted_vals, p):
    if not sorted_vals:
        return None
    i = min(len(sorted_vals) - 1, max(0, int(round(p * (len(sorted_vals) - 1)))))
    return sorted_vals[i]


def get_iv_stats(current_iv=None, ticker=DEFAULT_TICKER, lookback_days=252, cm30=None, cm7=None):
    """IV percentile on constant-maturity IV, legacy front-expiry rank/peaks, and an RV-percentile proxy."""
    ticker = _norm_ticker(ticker)
    today = et_now().strftime("%Y-%m-%d")
    with _iv_db_lock:
        conn = _iv_db_conn()
        try:
            rows = conn.execute(
                "SELECT date, iv_high, iv_low, iv_close FROM iv_daily WHERE ticker=? ORDER BY date DESC LIMIT ?",
                (ticker, lookback_days),
            ).fetchall()
            cm_rows = conn.execute(
                "SELECT cm30_close, cm7_close, earn30 FROM iv_daily WHERE ticker=? AND date<? ORDER BY date DESC LIMIT ?",
                (ticker, today, lookback_days),
            ).fetchall()
        except Exception:
            traceback.print_exc()
            rows, cm_rows = [], []
        finally:
            conn.close()
    stats = {"days": len(rows)}
    stats.update(_cm_percentiles(cm30, cm7, cm_rows))
    stats["earn30_today"] = _earnings_within(ticker, 30)
    stats["earn7_today"] = _earnings_within(ticker, 7)
    stats["rv"] = get_rv_stats(ticker)
    if not rows:
        return stats
    highs = sorted(r[1] for r in rows if r[1] is not None)
    allvals = [v for r in rows for v in (r[1], r[2], r[3]) if v is not None]
    lo52, hi52 = (min(allvals), max(allvals)) if allvals else (None, None)
    stats.update({
        "iv52_low": lo52,
        "iv52_high": hi52,
        "peak_median": _percentile(highs, 0.5),
        "peak_p25": _percentile(highs, 0.25),
        "peak_p75": _percentile(highs, 0.75),
        "today_date": rows[0][0],
        "today_high": rows[0][1],
    })
    if current_iv is not None and lo52 is not None and hi52 is not None and hi52 > lo52:
        stats["iv_rank"] = round((_to_float(current_iv) - lo52) / (hi52 - lo52) * 100.0, 0)
    return stats


# Percentiles need a real distribution; below this many prior closes we show n/a + the RV proxy.
IV_PCT_MIN_DAYS = 60


def _pct_rank(cur, hist):
    """Share of history strictly below cur, ties counted half (0-100)."""
    if cur is None or not hist:
        return None
    below = sum(1 for h in hist if h < cur)
    ties = sum(1 for h in hist if h == cur)
    return round((below + 0.5 * ties) / len(hist) * 100.0, 1)


def _cm_percentiles(cm30, cm7, cm_rows):
    h30 = [r[0] for r in cm_rows if r[0] is not None]
    h7 = [r[1] for r in cm_rows if r[1] is not None]
    cm30, cm7 = _to_float(cm30), _to_float(cm7)
    out = {"cm30": cm30, "cm7": cm7, "cm30_days": len(h30), "cm7_days": len(h7), "ivp_min_days": IV_PCT_MIN_DAYS,
           "earn30_days": sum(1 for r in cm_rows if r[0] is not None and r[2])}
    out["ivp30"] = _pct_rank(cm30, h30) if len(h30) >= IV_PCT_MIN_DAYS else None
    out["ivp7"] = _pct_rank(cm7, h7) if len(h7) >= IV_PCT_MIN_DAYS else None
    if h30 and cm30 is not None:
        lo, hi = min(h30 + [cm30]), max(h30 + [cm30])
        out["cm30_low"], out["cm30_high"] = lo, hi
        out["ivr30"] = round((cm30 - lo) / (hi - lo) * 100.0, 1) if hi > lo and len(h30) >= IV_PCT_MIN_DAYS else None
    return out


def _constant_maturity_iv(expiries, target_days, min_days=1.5):
    """ATM IV (%) at a fixed calendar maturity: linear interpolation of total variance between bracketing expiries.

    Expiries closer than ``min_days`` are skipped; their ATM IV collapses or spikes into settlement.
    """
    now = et_now()
    pts = []
    for e in expiries or []:
        iv = _to_float((e.get("atm") or {}).get("avg_iv"))
        if not iv or iv <= 0:
            continue
        try:
            close = pd.to_datetime(e["expiry"], format="%b-%d-%Y").replace(hour=16)
        except (KeyError, ValueError, TypeError):
            continue
        days = (close - now).total_seconds() / 86400.0
        if days >= min_days:
            pts.append((days, iv / 100.0))
    if not pts:
        return None
    pts.sort()
    lo = [p for p in pts if p[0] <= target_days]
    hi = [p for p in pts if p[0] >= target_days]
    if not lo or not hi:
        sig = (hi[0] if not lo else lo[-1])[1]  # flat-extrapolate beyond the listed range
        return round(sig * 100.0, 2)
    (d1, s1), (d2, s2) = lo[-1], hi[0]
    if d2 == d1:
        return round(s1 * 100.0, 2)
    w = (target_days - d1) / (d2 - d1)
    var = (s1 * s1 * d1 * (1 - w) + s2 * s2 * d2 * w) / target_days
    return round(math.sqrt(var) * 100.0, 2)


FRONT_IV_ROLL_HOUR = 12  # a same-day expiry's ATM IV turns to noise into the close


def front_atm_iv(expiries, now=None):
    """Front-expiry ATM IV (%): today's expiry until noon ET, then the next expiry."""
    now = now or et_now()
    today = now.strftime("%b-%d-%Y")
    for e in expiries or []:
        if e.get("expiry") == today and now.hour >= FRONT_IV_ROLL_HOUR:
            continue
        return {"expiry": e.get("expiry"), "iv": _to_float((e.get("atm") or {}).get("avg_iv"))}
    return None


def _dte1_iv(expiries):
    """ATM IV of the expiry settling on the next trading day; None on days without one (e.g. M/W/F weeklies)."""
    today = et_now().date()
    for e in expiries or []:
        iv = _to_float((e.get("atm") or {}).get("avg_iv"))
        try:
            exp_d = pd.to_datetime(e["expiry"], format="%b-%d-%Y").date()
        except (KeyError, ValueError, TypeError):
            continue
        if iv and iv > 0 and np.busday_count(today, exp_d) == 1:
            # Friday->Monday style: the price carries non-trading days that the trading-day tenor ignores.
            return {"expiry": e["expiry"], "iv": iv, "weekend": (exp_d - today).days > 1}
    return None


# 1DTE IV Rank: short lookbacks, same-weekday and same-time-of-day comparisons.
DTE1_MIN_OBS = 5
DTE1_INTRADAY_WINDOW_MIN = 30


def _range_rank(cur, hist):
    """Classic IV Rank of cur within hist (current included, so 0 = new low, 100 = new high)."""
    if cur is None or len(hist) < DTE1_MIN_OBS:
        return None, None, None
    lo, hi = min(hist + [cur]), max(hist + [cur])
    return (round((cur - lo) / (hi - lo) * 100.0, 1) if hi > lo else 50.0), lo, hi


def get_dte1_stats(ticker=DEFAULT_TICKER, current=None, lookback=30):
    ticker = _norm_ticker(ticker)
    now = et_now()
    today = now.date()
    start = str(np.busday_offset(today, -int(lookback), roll="backward"))
    iv = _to_float((current or {}).get("iv"))
    w0 = now - pd.Timedelta(minutes=DTE1_INTRADAY_WINDOW_MIN)
    w1 = now + pd.Timedelta(minutes=DTE1_INTRADAY_WINDOW_MIN)
    lo_b, hi_b = (_bucket(w0), _bucket(w1)) if w0.date() == w1.date() == today else ("00:00", "23:59")
    with _iv_db_lock:
        conn = _iv_db_conn()
        try:
            closes = conn.execute(
                "SELECT date, dte1_iv FROM iv_daily WHERE ticker=? AND date>=? AND date<? AND dte1_iv IS NOT NULL",
                (ticker, start, today.isoformat()),
            ).fetchall()
            intraday = [r[0] for r in conn.execute(
                "SELECT dte1_iv FROM iv_intraday WHERE ticker=? AND date>=? AND date<? AND bucket BETWEEN ? AND ?",
                (ticker, start, today.isoformat(), lo_b, hi_b),
            ).fetchall()]
        except Exception:
            traceback.print_exc()
            closes, intraday = [], []
        finally:
            conn.close()
    wd = today.weekday()
    all_vals = [v for _, v in closes]
    dow_vals = [v for dt, v in closes if datetime.strptime(dt, "%Y-%m-%d").weekday() == wd]
    r_all, lo_all, hi_all = _range_rank(iv, all_vals)
    r_dow, lo_dow, hi_dow = _range_rank(iv, dow_vals)
    r_in, lo_in, hi_in = _range_rank(iv, intraday)
    return {
        "lookback": int(lookback), "min_obs": DTE1_MIN_OBS, "weekday": today.strftime("%a"),
        "iv": iv, "expiry": (current or {}).get("expiry"), "weekend": bool((current or {}).get("weekend")),
        "rank": r_all, "n": len(all_vals), "low": lo_all, "high": hi_all,
        "rank_dow": r_dow, "n_dow": len(dow_vals), "low_dow": lo_dow, "high_dow": hi_dow,
        "rank_intraday": r_in, "n_intraday": len(intraday), "low_intraday": lo_in, "high_intraday": hi_in,
        "intraday_window": f"{lo_b}\u2013{hi_b}",
    }


def _earnings_within(ticker, days):
    """True when the next report (incl. an unconfirmed window) falls within ``days`` calendar days."""
    try:
        n = (get_cached_earnings(ticker) or {}).get("next")
    except Exception:
        return None
    if not n:
        return False
    today = et_now().date()
    horizon = (today + pd.Timedelta(days=days)).strftime("%Y-%m-%d")
    return n["event_day_earliest"] <= horizon and n["event_day_latest"] >= today.strftime("%Y-%m-%d")


# Realized-vol percentile from daily closes: a stand-in until enough IV history accrues.
_RV_TTL = 12 * 3600
_rv_lock = threading.Lock()
_rv_caches = {}  # ticker -> {"ts", "stats", "series", "ewma_series"}
EWMA_LAMBDA = 0.94  # RiskMetrics daily decay: ~11-day half-life, no cliff when a shock leaves a fixed window


def get_rv_stats(ticker=DEFAULT_TICKER, window=20, lookback=252):
    ticker = _norm_ticker(ticker)
    with _rv_lock:
        c = _rv_caches.get(ticker)
        if c is not None and time.time() - c["ts"] < _RV_TTL:
            return c["stats"]
        stats, series, ewma_series = None, None, None
        try:
            start = (et_now() - pd.Timedelta(days=int((lookback + window) * 1.6))).strftime("%Y-%m-%d")
            url = (f"https://api.nasdaq.com/api/quote/{ticker}/historical?assetclass=stocks"
                   f"&fromdate={start}&limit=9999&todate={et_now():%Y-%m-%d}")
            resp = http_get(url, headers=get_headers(), timeout=20)
            resp.raise_for_status()
            rows = (((resp.json().get("data") or {}).get("tradesTable") or {}).get("rows")) or []
            closes = pd.Series({
                pd.to_datetime(r.get("date"), format="%m/%d/%Y").strftime("%Y-%m-%d"):
                    _to_float(str(r.get("close", "")).replace("$", "").replace(",", ""))
                for r in reversed(rows) if r.get("date")
            }).dropna()
            rets = np.log(closes).diff()
            rv = (rets.rolling(window).std() * math.sqrt(252) * 100.0).dropna()
            ewma = (np.sqrt(rets.dropna().pow(2).ewm(alpha=1 - EWMA_LAMBDA, adjust=False).mean()) * math.sqrt(252) * 100.0)
            if len(rv) > window:
                cur, hist = float(rv.iloc[-1]), rv.iloc[-(lookback + 1):-1].tolist()
                stats = {"rv20": round(cur, 1), "rv_pct": _pct_rank(cur, hist), "days": len(hist),
                         "rv_q": [round(float(v), 1) for v in np.percentile(hist, [0, 25, 50, 75, 100])],
                         "ewma": round(float(ewma.iloc[-1]), 1), "ewma_lambda": EWMA_LAMBDA}
                series = {k: round(float(v), 1) for k, v in rv.tail(lookback).items()}
                ewma_series = {k: round(float(v), 1) for k, v in ewma.tail(lookback).items()}
        except Exception:
            traceback.print_exc()
        if stats is None and c is not None:
            return c["stats"]
        _rv_caches[ticker] = {"ts": time.time(), "stats": stats, "series": series, "ewma_series": ewma_series}
        return stats


def get_iv_rv_history(ticker=DEFAULT_TICKER, days=252):
    """Prior-day 30d constant-maturity IV vs RV pairs (20d and EWMA) for the IV/RV sparkline."""
    ticker = _norm_ticker(ticker)
    get_rv_stats(ticker)
    with _rv_lock:
        cache = _rv_caches.get(ticker) or {}
        rv = dict(cache.get("series") or {})
        ew = dict(cache.get("ewma_series") or {})
    today = et_now().strftime("%Y-%m-%d")
    with _iv_db_lock:
        conn = _iv_db_conn()
        try:
            rows = conn.execute(
                "SELECT date, cm30_close FROM iv_daily WHERE ticker=? AND date<? AND cm30_close IS NOT NULL "
                "ORDER BY date DESC LIMIT ?", (ticker, today, days),
            ).fetchall()
        except Exception:
            traceback.print_exc()
            rows = []
        finally:
            conn.close()
    out = []
    for day, iv in reversed(rows):
        r = rv.get(day)
        if not r or iv is None:
            continue
        y, mo, dd = (int(x) for x in day.split("-"))
        t = datetime(y, mo, dd, 16, 0, tzinfo=timezone.utc).timestamp() * 1000.0  # 4pm ET as UTC ms
        out.append({"t": t, "iv": round(iv, 1), "rv": r, "ewma": ew.get(day), "ratio": round(iv / r, 3)})
    return out


def get_iv_daily_history(ticker=DEFAULT_TICKER, days=60):
    """Prior-day ATM-IV closes/highs/lows (excludes today) to seed the IV chart after a restart."""
    ticker = _norm_ticker(ticker)
    today = et_now().strftime("%Y-%m-%d")
    with _iv_db_lock:
        conn = _iv_db_conn()
        try:
            rows = conn.execute(
                "SELECT date, iv_high, iv_low, iv_close FROM iv_daily WHERE ticker=? AND date<? ORDER BY date DESC LIMIT ?",
                (ticker, today, days),
            ).fetchall()
        except Exception:
            traceback.print_exc()
            rows = []
        finally:
            conn.close()
    out = []
    for d, hi, lo, cl in reversed(rows):  # chronological order for plotting
        try:
            y, mo, dd = (int(x) for x in d.split("-"))
            # 4pm ET encoded as UTC ms, matching the intraday chart's timestamp convention.
            t = datetime(y, mo, dd, 16, 0, tzinfo=timezone.utc).timestamp() * 1000.0
        except Exception:
            continue
        out.append({"t": t, "high": _to_float(hi), "low": _to_float(lo), "close": _to_float(cl)})
    return out


# Reuse Black-Scholes IV across cycles while spot barely moves (recompute anchor).
IV_PRICE_THRESHOLD = 0.50
_iv_states = {}  # ticker -> {"price", "date", "strike_hash", "by_expiry"}


def get_cached_option_chain(ticker=DEFAULT_TICKER, max_age_seconds=14):
    """Return a recent option-chain payload for a ticker, rebuilt at most once per window.

    The build is serialised under the lock so concurrent callers share one fetch.
    """
    ticker = _norm_ticker(ticker)
    _seen_tickers.add(ticker)
    with _cache_lock:
        lock = _build_locks.setdefault(ticker, threading.Lock())
    now = time.time()
    with lock:
        entry = _caches.get(ticker)
        if entry is not None and entry["payload"] is not None and now - entry["ts"] < max_age_seconds:
            return entry["payload"]
        try:
            payload = build_option_chain_payload(ticker)
        except Exception:
            # After-hours / throttled Nasdaq: keep serving the last good snapshot
            # instead of blanking the dashboard. Only surface the error cold.
            if entry is not None and entry["payload"] is not None:
                traceback.print_exc()
                return entry["payload"]
            raise
        _caches[ticker] = {"payload": payload, "ts": time.time()}
        return payload


def _get_ticker(symbol=DEFAULT_TICKER):
    symbol = _norm_ticker(symbol)
    with _ticker_lock:
        tk = _tickers.get(symbol)
        if tk is None:
            tk = Ticker(symbol)
            _tickers[symbol] = tk
        return tk


def _to_float(value):
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def _series(values):
    return [_to_float(v) for v in values]


def _expiry_label(key):
    """Normalise a groupby key (tuple/Timestamp/str) to ``%b-%d-%Y``."""
    if isinstance(key, tuple):
        key = key[0]
    if isinstance(key, str):
        return key
    return pd.to_datetime(key).strftime("%b-%d-%Y")


def _merge_daily_volume(df, ticker=DEFAULT_TICKER):
    """Attach start-of-day volume so daily volume = current - open snapshot.

    Uses the ticker's first snapshot today (``<ticker>_nasdaq``); falls back to
    total volume when there is none yet.
    """
    try:
        table = db.snapshot_table(_norm_ticker(ticker))
        today = et_now().strftime("%Y-%m-%d")
        df_vol = db.query_sql_data(
            f"with st_tm as (select min(load_tm) as tm from {table} "
            f"where load_dt = '{today}') "
            f"select * from st_tm, {table} "
            f"where load_dt = '{today}' and load_tm = st_tm.tm"
        )
        num = lambda s: pd.to_numeric(s.astype(str).str.replace(",", "", regex=False), errors="coerce")
        df_vol["p_Volume_1"] = num(df_vol["p_Volume"]).fillna(0)
        df_vol["c_Volume_1"] = num(df_vol["c_Volume"]).fillna(0)
        df_vol["strike"] = num(df_vol["strike"])
        df = df.merge(
            df_vol[["expiryDate", "strike", "p_Volume_1", "c_Volume_1"]],
            on=["expiryDate", "strike"],
            how="left",
        )
        df["c_Volume_1"] = df["c_Volume"] - df["c_Volume_1"]
        df["p_Volume_1"] = df["p_Volume"] - df["p_Volume_1"]
    except Exception:
        pass
    if "c_Volume_1" not in df.columns:
        df["c_Volume_1"] = df["c_Volume"]
        df["p_Volume_1"] = df["p_Volume"]
    return df


def _ncdf(x):
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _bs_call_delta(S, K, T, sigma, r):
    """Black-Scholes call delta N(d1); put delta = this - 1."""
    if S <= 0 or K <= 0 or sigma <= 0 or T <= 0:
        return 1.0 if S > K else 0.0
    vs = sigma * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sigma * sigma) * T) / vs
    return _ncdf(d1)


def _prob_touch(S, H, T, sigma, r):
    """Risk-neutral probability spot trades through barrier H before T (GBM, reflection principle)."""
    if S <= 0 or H <= 0 or sigma <= 0 or T <= 0:
        return None
    vs = sigma * math.sqrt(T)
    nu = r - 0.5 * sigma * sigma
    x = math.log(S / H)
    p = _ncdf((x + nu * T) / vs) if H > S else _ncdf((-x - nu * T) / vs)
    p += (H / S) ** (2 * nu / (sigma * sigma)) * (_ncdf((x - nu * T) / vs) if H > S else _ncdf((-x + nu * T) / vs))
    return min(max(p, 0.0), 1.0)


def _bs_gamma_vec(S, K, T, sigma):
    """Vectorised Black-Scholes gamma (per share; same for calls and puts): S broadcasts against the per-leg arrays; legs with sigma <= 0 give 0."""
    ok = (sigma > 0) & (K > 0) & (T > 0)
    sig = np.where(ok, sigma, 1.0)
    k = np.where(ok, K, 1.0)
    vs = sig * np.sqrt(T)
    d1 = (np.log(S / k) + 0.5 * sig * sig * T) / vs
    return np.where(ok, np.exp(-0.5 * d1 * d1) / (math.sqrt(2 * math.pi) * S * vs), 0.0)


def _num_col(g, name):
    """Column as float64 with NaN for missing / non-numeric / infinite values."""
    if name not in g.columns:
        return np.full(len(g), np.nan)
    a = np.array(pd.to_numeric(g[name], errors="coerce"), dtype=float)
    a[~np.isfinite(a)] = np.nan
    return a


def _expiry_walls(g, spot, bus_days):
    """Per-expiry gamma walls: strikes of max (+) and min (-) net GEX for one expiry."""
    if not spot or spot <= 0 or not bus_days or bus_days <= 0:
        return None, None
    T = bus_days / 252.0
    K = _num_col(g, "strike")
    keep = K > 0
    if not keep.any():
        return None, None
    K = K[keep]
    civ = np.nan_to_num(_num_col(g, "c_IV")[keep])
    piv = np.nan_to_num(_num_col(g, "p_IV")[keep])
    coi = np.nan_to_num(_num_col(g, "c_Openinterest")[keep])
    poi = np.nan_to_num(_num_col(g, "p_Openinterest")[keep])
    gg = _bs_gamma_vec(spot, K, T, civ) * coi - _bs_gamma_vec(spot, K, T, piv) * poi
    by = {}
    for k, v in zip(K.tolist(), gg.tolist()):
        by[k] = by.get(k, 0.0) + v
    return max(by, key=by.get), min(by, key=by.get)


def _wheel_candidates(g, expirydt, spot, prev_spot, lower_2sigma, upper_2sigma):
    """Premium-selling candidates for one expiry: OTM cash-secured puts and covered calls.

    Uses the bid (what a seller actually collects) and each strike's IV to derive
    Black-Scholes delta, probability of expiring OTM, and annualized return on capital.
    Only the sellable delta band (0.01-0.45) is kept.
    """
    rows = []
    if spot is None or spot <= 0:
        return rows
    try:
        expiry_close = pd.to_datetime(expirydt, format="%b-%d-%Y").replace(hour=16)
    except (ValueError, TypeError):
        return rows
    cal_days = max((expiry_close - et_now()).total_seconds() / 86400.0, 0.01)
    T = max(cal_days / 365.0, 1e-6)
    r = get_risk_free_rate(cal_days)
    dte = int(round(cal_days))

    def _annual(prem, cap, days):
        return round(prem / cap * (365.0 / days) * 100.0, 1) if (prem and prem > 0 and cap and days > 0) else None

    cols = [c for c in ("strike", "c_IV", "p_IV", "c_Bid", "p_Bid", "c_Ask", "p_Ask",
                        "c_Last", "p_Last", "c_Change", "p_Change") if c in g.columns]
    for row in g[cols].to_dict("records"):
        K = _to_float(row.get("strike"))
        if K is None or K <= 0:
            continue
        put = K < spot  # OTM put -> CSP;  OTM call -> CC
        iv = _to_float(row.get("p_IV" if put else "c_IV"))
        bid = _to_float(row.get("p_Bid" if put else "c_Bid"))
        if not iv or iv <= 0 or not bid or bid <= 0:
            continue
        vs = iv * math.sqrt(T)
        d1 = (math.log(spot / K) + (r + 0.5 * iv * iv) * T) / vs
        delta = _ncdf(d1) - 1.0 if put else _ncdf(d1)
        adelta = abs(delta)
        if adelta < 0.01 or adelta > 0.45:
            continue
        # Today's mark and yesterday's close, kept in the payload (mark not plotted).
        ask = _to_float(row.get("p_Ask" if put else "c_Ask"))
        last = _to_float(row.get("p_Last" if put else "c_Last"))
        change = _to_float(row.get("p_Change" if put else "c_Change"))
        mark = (bid + ask) / 2.0 if (ask and ask > 0) else last
        prev = (last - change) if (last is not None and change is not None) else None
        prev_cal = cal_days + 1.0  # one more calendar day to expiry yesterday
        cap_today = K if put else spot
        cap_prev = K if put else (prev_spot if (prev_spot and prev_spot > 0) else spot)
        pot = _prob_touch(spot, K, T, iv, r)
        nd1 = math.exp(-0.5 * d1 * d1) / math.sqrt(2 * math.pi)
        d2 = d1 - vs
        carry = r * K * math.exp(-r * T) * (_ncdf(-d2) if put else -_ncdf(d2))
        theta_day = (-spot * nd1 * iv / (2 * math.sqrt(T)) + carry) / 365.0  # per share, long-option sign
        rows.append({
            "side": "CSP" if put else "CC", "expiry": expirydt, "strike": K, "dte": dte,
            "delta": round(adelta, 3), "pop": round((1 - adelta) * 100, 1),
            "pot": round(pot * 100, 1) if pot is not None else None,
            "gamma": round(nd1 / (spot * vs), 4),
            "theta": round(-theta_day * 100, 2),  # $/day per contract earned by the seller
            "vega": round(spot * nd1 * math.sqrt(T), 2),  # $ per contract per 1 IV point
            "bid": round(bid, 2),
            "ann_roc": _annual(bid, cap_today, cal_days),
            "ann_roc_mark": _annual(mark, cap_today, cal_days),
            "ann_roc_prev": _annual(prev, cap_prev, prev_cal),
            "breakeven": round((K - bid) if put else (K + bid), 2),
            "cushion": round(((spot - K) if put else (K - spot)) / spot * 100, 1),
            "beyond_move": bool((lower_2sigma is not None and K < lower_2sigma) if put
                                else (upper_2sigma is not None and K > upper_2sigma)),
        })
    return rows


def _compute_gex(expiries, spot, blend_k=0.0):
    """Aggregate dealer gamma exposure (GEX) across expiries.

    Convention: dealers long calls / short puts, so call gamma adds and put
    gamma subtracts. Per-strike value is dollar gamma per 1% spot move
    (Γ·OI·100·S²·0.01). Returns the profile plus gamma-flip and wall levels.

    blend_k > 0 nowcasts positioning by using adjusted OI = OI + k·today's-volume,
    dragging the walls/flip toward where today's flow concentrated.
    """
    if not spot or spot <= 0:
        return None
    # Flatten to (strike, tenor, call_iv, call_oi, put_iv, put_oi) legs.
    legs = []
    for e in expiries:
        bd = e.get("bus_days")
        if not bd or bd <= 0:
            continue
        T = bd / 252.0
        strikes, c_oi, p_oi = e.get("strikes") or [], e.get("c_oi") or [], e.get("p_oi") or []
        c_iv, p_iv = e.get("c_iv") or [], e.get("p_iv") or []
        c_vol, p_vol = e.get("c_vol") or [], e.get("p_vol") or []
        for i, K in enumerate(strikes):
            if K is None:
                continue
            civ = c_iv[i] / 100.0 if i < len(c_iv) and c_iv[i] else None
            piv = p_iv[i] / 100.0 if i < len(p_iv) and p_iv[i] else None
            coi = c_oi[i] if i < len(c_oi) and c_oi[i] else 0
            poi = p_oi[i] if i < len(p_oi) and p_oi[i] else 0
            if blend_k:
                coi += blend_k * (c_vol[i] if i < len(c_vol) and c_vol[i] else 0)
                poi += blend_k * (p_vol[i] if i < len(p_vol) and p_vol[i] else 0)
            if (civ is None and piv is None) or (coi == 0 and poi == 0):
                continue
            legs.append((K, T, civ, coi, piv, poi))
    if not legs:
        return None

    MULT = 100 * 0.01  # contract multiplier × 1% move
    Ks, Ts, civs, cois, pivs, pois = (np.array([(x or 0.0) for x in col], dtype=float) for col in zip(*legs))

    def leg_gamma(S):
        """Per-leg net dealer gamma at spot(s) S; S may be a column vector for the whole curve."""
        return _bs_gamma_vec(S, Ks, Ts, civs) * cois - _bs_gamma_vec(S, Ks, Ts, pivs) * pois

    def total_at(S):
        return float(leg_gamma(S).sum()) * S * S * MULT

    # Per-strike net GEX at the current spot, summed across expiries.
    s2 = spot * spot
    by_strike = {}
    for K, g in zip(Ks.tolist(), leg_gamma(spot).tolist()):
        by_strike[K] = by_strike.get(K, 0.0) + g * s2 * MULT
    strikes_sorted = sorted(by_strike)

    # Total GEX vs hypothetical spot: build the curve and every zero-crossing.
    lo, hi, n = spot * 0.80, spot * 1.18, 96
    grid = [lo + (hi - lo) * i / (n - 1) for i in range(n)]
    S_col = np.array(grid)[:, None]
    totals = (leg_gamma(S_col).sum(axis=1) * (S_col[:, 0] ** 2) * MULT / 1e6).tolist()
    curve, flips = [], []
    prev_s = prev_v = None
    for S, v in zip(grid, totals):
        curve.append([_to_float(S), _to_float(v)])
        if prev_v is not None:
            if v == 0:
                flips.append(S)
            elif prev_v * v < 0:
                flips.append(prev_s + (S - prev_s) * (-prev_v) / (v - prev_v))
        prev_s, prev_v = S, v
    flip = min(flips, key=lambda f: abs(f - spot)) if flips else None

    total_spot = total_at(spot)
    call_wall = max(strikes_sorted, key=lambda k: by_strike[k]) if strikes_sorted else None
    put_wall = min(strikes_sorted, key=lambda k: by_strike[k]) if strikes_sorted else None
    return {
        "spot": _to_float(spot),
        "flip": _to_float(flip),
        "flips": [_to_float(f) for f in flips],
        "call_wall": _to_float(call_wall),
        "put_wall": _to_float(put_wall),
        "regime": "long" if total_spot >= 0 else "short",
        "total_mm": _to_float(total_spot / 1e6),
        "strikes": [_to_float(k) for k in strikes_sorted],
        "net_mm": [_to_float(by_strike[k] / 1e6) for k in strikes_sorted],
        "curve": curve,
    }


def _compute_charm(expiries, spot, blend_k=0.0):
    """Charm-driven dealer hedge flow between now and today's 4pm close.

    Charm = delta decay: with spot and IV held fixed, option deltas drift as time
    passes, forcing dealers to re-hedge. Convention matches GEX (dealers long
    calls / short puts). Positive flow = dealers must BUY into the close (upward
    pin drift); negative = must SELL (downward). Reported in $mm.

    blend_k > 0 uses adjusted OI = OI + k·today's-volume (positioning nowcast).
    """
    if not spot or spot <= 0:
        return None
    now = et_now()
    close = now.replace(hour=16, minute=0, second=0, microsecond=0)
    hours = (close - now).total_seconds() / 3600.0
    if hours <= 0.01:
        return None  # after the close: no remaining intraday decay
    dt_year = (hours / 24.0) / 365.0

    by_strike = {}
    for e in expiries:
        try:
            ec = pd.to_datetime(e["expiry"], format="%b-%d-%Y").replace(hour=16)
        except (KeyError, ValueError, TypeError):
            continue
        cal_days = (ec - now).total_seconds() / 86400.0
        if cal_days <= 0:
            continue
        T0 = cal_days / 365.0
        T1 = max(T0 - dt_year, 1e-9)
        r = get_risk_free_rate(cal_days)
        strikes = e.get("strikes") or []
        c_oi, p_oi = e.get("c_oi") or [], e.get("p_oi") or []
        c_iv, p_iv = e.get("c_iv") or [], e.get("p_iv") or []
        c_vol, p_vol = e.get("c_vol") or [], e.get("p_vol") or []
        for i, K in enumerate(strikes):
            if K is None:
                continue
            coi = c_oi[i] if i < len(c_oi) and c_oi[i] else 0
            poi = p_oi[i] if i < len(p_oi) and p_oi[i] else 0
            if blend_k:
                coi += blend_k * (c_vol[i] if i < len(c_vol) and c_vol[i] else 0)
                poi += blend_k * (p_vol[i] if i < len(p_vol) and p_vol[i] else 0)
            civ = c_iv[i] / 100.0 if i < len(c_iv) and c_iv[i] else None
            piv = p_iv[i] / 100.0 if i < len(p_iv) and p_iv[i] else None
            if coi == 0 and poi == 0:
                continue

            def dealer_delta(T):
                d = 0.0
                if civ:
                    d += _bs_call_delta(spot, K, T, civ, r) * coi          # long calls
                if piv:
                    d += -(_bs_call_delta(spot, K, T, piv, r) - 1.0) * poi  # short puts
                return d

            change = dealer_delta(T1) - dealer_delta(T0)  # per-share delta drift
            hedge = -change * 100.0                        # shares dealers trade to stay neutral
            by_strike[K] = by_strike.get(K, 0.0) + hedge * spot  # dollar flow

    if not by_strike:
        return None
    strikes_sorted = sorted(by_strike)
    total = sum(by_strike.values())
    return {
        "hours_to_close": round(hours, 2),
        "flow_mm": _to_float(total / 1e6),
        "direction": "up" if total >= 0 else "down",
        "strikes": [_to_float(k) for k in strikes_sorted],
        "flow_by_strike_mm": [_to_float(by_strike[k] / 1e6) for k in strikes_sorted],
    }


def build_option_chain_payload(ticker=DEFAULT_TICKER):
    """Return the option-chain dashboard data for every tracked expiry."""
    _ticker = _get_ticker(ticker)
    _iv_state = _iv_states.setdefault(
        _ticker.ticker, {"price": None, "date": None, "strike_hash": None, "by_expiry": {}}
    )
    # Spot quote and option chain are independent requests: fetch them concurrently.
    price_job = _prefetch_pool.submit(_ticker.get_lastSalePrice)
    df = _ticker.oic_api_call(before_process=price_job.result)
    price_job.result()
    last_price = _ticker.lastSalePrice
    if df is None or df.empty:
        raise RuntimeError("No option-chain data returned from Nasdaq.")

    numeric_cols = df.filter(regex="c_|p_|strike").columns
    df[numeric_cols] = df[numeric_cols].apply(pd.to_numeric, errors="coerce")
    df = _merge_daily_volume(df, _ticker.ticker)

    # IV is the expensive part; reuse it while spot stays within threshold.
    strike_hash = _ticker._compute_strike_hash(df)
    iv_valid = (
        bool(_iv_state["by_expiry"])
        and _iv_state["price"] is not None
        and abs(last_price - _iv_state["price"]) < IV_PRICE_THRESHOLD
        and _iv_state["date"] == _ticker._get_et_date()
        and _iv_state["strike_hash"] == strike_hash
    )
    fresh_iv = {}

    expiries = []
    wheel_rows = []
    for key, grp in df.sort_values(by=["expirygroup"]).groupby(["expirygroup"]):
        expirydt = _expiry_label(key)
        g = grp.sort_values(by="strike").copy()

        cached = _iv_state["by_expiry"].get(expirydt) if iv_valid else None
        if cached is not None:
            g = g.merge(cached, on="strike", how="left")
        else:
            g = _ticker.add_implied_volatility_columns(expirydt, g)
        iv_cols = [c for c in ("strike", "c_IV", "p_IV", "c_IV_%", "p_IV_%") if c in g.columns]
        if len(iv_cols) > 1:
            fresh_iv[expirydt] = g[iv_cols].copy()

        g["c_1"] = g["c_Last"] - g["c_Change"]
        g["p_1"] = g["p_Last"] - g["p_Change"]

        atm = None
        upper_2sigma = lower_2sigma = bus_days = move = prob = None
        # Tenor that doesn't depend on IV: same-day expiries often have no solvable ATM IV late in the day.
        tenor_bd = trading_days_to_expiry(pd.to_datetime(expirydt, format="%b-%d-%Y").date())
        if "c_IV_%" in g.columns and g["c_IV_%"].notna().any():
            atm_idx = (g["strike"] - last_price).abs().idxmin()
            atm_strike = _to_float(g.loc[atm_idx, "strike"])
            call_iv = _to_float(g.loc[atm_idx, "c_IV_%"])
            put_iv = _to_float(g.loc[atm_idx, "p_IV_%"])
            avg_iv = None
            if call_iv is not None and put_iv is not None:
                avg_iv = (call_iv + put_iv) / 2
            atm = {
                "strike": atm_strike,
                "call_iv": call_iv,
                "put_iv": put_iv,
                "avg_iv": avg_iv,
                "call_price": _to_float(g.loc[atm_idx, "c_Last"]),
                "put_price": _to_float(g.loc[atm_idx, "p_Last"]),
            }

            if avg_iv is not None:
                # One total volatility (σ√T) on the trading-day tenor drives BOTH the
                # 2σ move and the probability, so 3σ stays consistent with 2σ.
                # Must match the IV solver's tenor (pc_utils): IV×√T then equals the price-implied move.
                expiry_close = pd.to_datetime(expirydt, format="%b-%d-%Y").replace(hour=16)
                bus_days = max(tenor_bd, MIN_TENOR_DAYS)
                cal_days = max((expiry_close - et_now()).total_seconds() / 86400.0, 0.01)
                sigma_dec = avg_iv / 100.0
                T = bus_days / 252.0
                sig = sigma_dec * np.sqrt(T)  # total vol to expiry
                move = last_price * sig * 2
                upper_2sigma = last_price + move
                lower_2sigma = last_price - move

                # Probability of expiring: lognormal ±3σ using the same total vol.
                r_prob = get_risk_free_rate(cal_days)
                drift = (r_prob - 0.5 * sigma_dec ** 2) * T  # risk-neutral, q=0 (TSLA)
                z = 3.0
                p_tail = 0.5 * (1 - math.erf(z / np.sqrt(2)))
                prob = {
                    "sigma": z,
                    "lower": _to_float(last_price * np.exp(drift - z * sig)),
                    "upper": _to_float(last_price * np.exp(drift + z * sig)),
                    "p_below": round(p_tail * 100, 2),
                    "p_between": round((1 - 2 * p_tail) * 100, 2),
                    "p_above": round(p_tail * 100, 2),
                    "cal_days": _to_float(cal_days),
                    "rate": _to_float(r_prob),
                    "drift": _to_float(drift),
                }

        _ew_cw, _ew_pw = _expiry_walls(g, last_price, bus_days) if bus_days else (None, None)
        expiries.append({
            "expiry": expirydt,
            "strikes": _series(g["strike"].values),
            "c_oi": _series(g["c_Openinterest"].values),
            "p_oi": _series(g["p_Openinterest"].values),
            "c_vol": _series(g["c_Volume_1"].values),
            "p_vol": _series(g["p_Volume_1"].values),
            "c_last": _series(g["c_Last"].values),
            "c_prev": _series(g["c_1"].values),
            "p_last": _series(g["p_Last"].values),
            "p_prev": _series(g["p_1"].values),
            "c_iv": _series(g["c_IV_%"].values) if "c_IV_%" in g.columns else [],
            "p_iv": _series(g["p_IV_%"].values) if "p_IV_%" in g.columns else [],
            "atm": atm,
            "upper_2sigma": _to_float(upper_2sigma),
            "lower_2sigma": _to_float(lower_2sigma),
            "bus_days": _to_float(bus_days),
            "tenor_bus_days": _to_float(tenor_bd),
            "move": _to_float(move),
            "prob": prob,
            "call_wall": _to_float(_ew_cw),
            "put_wall": _to_float(_ew_pw),
        })
        wheel_rows.extend(_wheel_candidates(g, expirydt, last_price, _ticker.prev_busday_close_price, lower_2sigma, upper_2sigma))

    wheel_rows.sort(key=lambda x: x["ann_roc"], reverse=True)

    if not iv_valid:
        _iv_state.update({
            "price": last_price,
            "date": _ticker._get_et_date(),
            "strike_hash": strike_hash,
            "by_expiry": fresh_iv,
        })

    return {
        "ticker": _ticker.ticker,
        "lastSalePrice": _to_float(last_price),
        "prevClose": _to_float(_ticker.prev_busday_close_price),
        "marketStatus": _ticker.marketStatus,
        "dataSource": _ticker.dataSource,
        "timestamp": et_now().strftime("%I:%M %p"),
        "expiries": expiries,
        "cm_iv": {"cm30": _constant_maturity_iv(expiries, 30), "cm7": _constant_maturity_iv(expiries, 7)},
        "front_iv": front_atm_iv(expiries),
        "dte1": _dte1_iv(expiries),
        "gex": _compute_gex(expiries, last_price),
        "charm": _compute_charm(expiries, last_price),
        "wheel": wheel_rows,
    }


def _fetch_symbol_chart(symbol, assetclass):
    """Intraday [epoch_ms, price] points from the Nasdaq chart endpoint."""
    url = f"https://api.nasdaq.com/api/quote/{symbol}/chart?assetclass={assetclass}"
    resp = http_get(url, headers=get_headers(), timeout=15)
    resp.raise_for_status()
    chart = (resp.json().get("data") or {}).get("chart") or []
    return [[int(p["x"]), _to_float(p["y"])] for p in chart if p.get("y") is not None]


def _fetch_symbol_quote(symbol, assetclass):
    """Return (last_price, prev_close) from the Nasdaq info endpoint."""
    url = f"https://api.nasdaq.com/api/quote/{symbol}/info?assetclass={assetclass}"
    resp = http_get(url, headers=get_headers(), timeout=15)
    resp.raise_for_status()
    d = (resp.json().get("data") or {}).get("primaryData") or {}
    last = prev = None
    m = re.findall(r"\d+\.\d+", str(d.get("lastSalePrice", "")).replace(",", ""))
    if m:
        last = float(m[0])
    try:
        nc = float(str(d.get("netChange", "")).replace(",", ""))
        if last is not None:
            prev = last - nc
    except (ValueError, AttributeError):
        pass
    return last, prev


def build_spot_payload(ticker=DEFAULT_TICKER):
    """Ticker + SPY spot series: the 4:00-9:30 ET pre-market before the open, else the 9:30-16:00 session."""
    tk = _get_ticker(ticker)
    raw = _fetch_symbol_chart(tk.ticker, "stocks")
    if tk.prev_busday_close_price is None:  # populate prev close on first spot load
        try:
            tk.get_lastSalePrice()
        except Exception:
            pass
    spy_raw, spy_last, spy_prev = [], None, None
    try:
        spy_raw = _fetch_symbol_chart("SPY", "etf")
        spy_last, spy_prev = _fetch_symbol_quote("SPY", "etf")
    except Exception:
        traceback.print_exc()
    if spy_last is None and spy_raw:
        spy_last = spy_raw[-1][1]
    pre_start, open_ms, close_ms = _et_premarket_epoch_ms(), _et_open_epoch_ms(), _et_close_epoch_ms()
    now_et = datetime.now(ZoneInfo("America/New_York"))
    now_ms = int(now_et.replace(tzinfo=timezone.utc).timestamp() * 1000)
    premarket = now_et.weekday() < 5 and pre_start <= now_ms < open_ms
    # After the open, drop pre-market points so the regular session starts clean.
    lo, hi = (pre_start, open_ms) if premarket else (open_ms, None)
    keep = lambda pts: [p for p in pts if p[0] >= lo and (hi is None or p[0] < hi)]
    points, spy_points = keep(raw), keep(spy_raw)
    return {
        "ticker": tk.ticker,
        "points": points,
        "last": raw[-1][1] if raw else None,
        "prevClose": _to_float(tk.prev_busday_close_price),
        "phase": "pre" if premarket else "regular",
        "sessionStart": pre_start if premarket else open_ms,
        "sessionEnd": open_ms if premarket else close_ms,
        "openAt": open_ms,
        "spy_points": spy_points,
        "spy_last": _to_float(spy_last),
        "spy_prevClose": _to_float(spy_prev),
    }


def _et_premarket_epoch_ms():
    """Today's 4:00 AM ET (pre-market start) as an epoch in Nasdaq's ET-as-UTC convention."""
    pm = datetime.now(ZoneInfo("America/New_York")).replace(hour=4, minute=0, second=0, microsecond=0)
    return int(pm.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _et_open_epoch_ms():
    """Today's 9:30 AM ET as an epoch in Nasdaq's ET-as-UTC convention."""
    op = datetime.now(ZoneInfo("America/New_York")).replace(hour=9, minute=30, second=0, microsecond=0)
    return int(op.replace(tzinfo=timezone.utc).timestamp() * 1000)


def _et_close_epoch_ms():
    """Today's 4:00 PM ET as an epoch in Nasdaq's ET-as-UTC convention."""
    close = datetime.now(ZoneInfo("America/New_York")).replace(hour=16, minute=0, second=0, microsecond=0)
    return int(close.replace(tzinfo=timezone.utc).timestamp() * 1000)


# Shared short-TTL cache so many spot-stream clients don't each hit the quote API.
_spot_lock = threading.Lock()
_spot_caches = {}  # ticker -> {"ts", "price", "status"}


def get_cached_spot_price(ticker=DEFAULT_TICKER, max_age_seconds=4.0):
    """Return (last_price, market_status) for a ticker, refreshing every few seconds."""
    ticker = _norm_ticker(ticker)
    now = time.time()
    with _spot_lock:
        c = _spot_caches.get(ticker)
        if c is not None and c["price"] is not None and now - c["ts"] < max_age_seconds:
            return c["price"], c["status"]
        tk = _get_ticker(ticker)
        tk.get_lastSalePrice()
        c = {"price": _to_float(tk.lastSalePrice), "status": tk.marketStatus, "ts": time.time()}
        _spot_caches[ticker] = c
        return c["price"], c["status"]


# ── Earnings: next report date, EPS surprise history, consensus forecasts ────
_EARN_TTL = 6 * 3600
_earn_lock = threading.Lock()
_earn_caches = {}  # ticker -> {"ts", "payload"}


def _nasdaq_json(path):
    resp = http_get(f"https://api.nasdaq.com/api/{path}", headers=get_headers(), timeout=15)
    resp.raise_for_status()
    return resp.json().get("data") or {}


def _fiscal_sort_key(label):
    try:
        return datetime.strptime(label.strip(), "%b %Y")
    except (ValueError, AttributeError):
        return datetime.max


def _event_day(d, timing):
    """First session that trades on the news: same day if BMO, else the next business day."""
    return d if timing == "BMO" else pd.Timestamp(np.busday_offset(d.date(), 1, roll="forward")).to_pydatetime()


def build_earnings_payload(ticker=DEFAULT_TICKER):
    ticker = _norm_ticker(ticker)
    date_d = _nasdaq_json(f"analyst/{ticker}/earnings-date")
    surprise_d = _nasdaq_json(f"company/{ticker}/earnings-surprise")
    forecast_d = _nasdaq_json(f"analyst/{ticker}/earnings-forecast")

    text = " ".join(str(date_d.get(k) or "") for k in ("reportText", "announcement"))
    m = re.search(r"(\d{1,2}/\d{1,2}/\d{4})", text)
    next_dt = datetime.strptime(m.group(1), "%m/%d/%Y") if m else None
    low = text.lower()
    confirmed = next_dt is not None and "estimated" not in low
    timing = "AMC" if "after market close" in low else "BMO" if "before market open" in low else None

    next_info = None
    if next_dt is not None:
        # Unconfirmed vendor dates are algorithmic; allow the report a week earlier.
        earliest = next_dt if confirmed else next_dt - pd.Timedelta(days=7)
        next_info = {
            "date": next_dt.strftime("%Y-%m-%d"),
            "confirmed": confirmed,
            "timing": timing,
            "window_start": earliest.strftime("%Y-%m-%d"),
            "event_day_earliest": _event_day(earliest, timing).strftime("%Y-%m-%d"),
            "event_day_latest": _event_day(next_dt, timing).strftime("%Y-%m-%d"),
            "days_to": (next_dt.date() - et_now().date()).days,
            "text": str(date_d.get("reportText") or "").strip(),
        }

    history = []
    for r in ((surprise_d.get("earningsSurpriseTable") or {}).get("rows") or []):
        try:
            rep = datetime.strptime(str(r.get("dateReported")), "%m/%d/%Y").strftime("%Y-%m-%d")
        except ValueError:
            rep = None
        history.append({
            "quarter": str(r.get("fiscalQtrEnd") or "").strip(),
            "reported": rep,
            "eps": _to_float(r.get("eps")),
            "consensus": _to_float(r.get("consensusForecast")),
            "surprise_pct": _to_float(r.get("percentageSurprise")),
        })
    history.sort(key=lambda h: _fiscal_sort_key(h["quarter"]))

    def _forecast_rows(block):
        return [{
            "period": str(r.get("fiscalEnd") or "").strip(),
            "consensus": _to_float(r.get("consensusEPSForecast")),
            "high": _to_float(r.get("highEPSForecast")),
            "low": _to_float(r.get("lowEPSForecast")),
            "estimates": _to_float(r.get("noOfEstimates")),
            "up": _to_float(r.get("up")),
            "down": _to_float(r.get("down")),
        } for r in ((forecast_d.get(block) or {}).get("rows") or [])]

    quarterly = sorted(_forecast_rows("quarterlyForecast"), key=lambda q: _fiscal_sort_key(q["period"]))
    return {
        "ticker": ticker,
        "available": bool(next_info or history or quarterly),
        "next": next_info,
        "history": history,
        "quarterly": quarterly,
        "yearly": _forecast_rows("yearlyForecast"),
    }


def get_cached_earnings(ticker=DEFAULT_TICKER):
    """Earnings payload refreshed every few hours; serves the last good copy on failure."""
    ticker = _norm_ticker(ticker)
    with _earn_lock:
        entry = _earn_caches.get(ticker)
        if entry is not None and time.time() - entry["ts"] < _EARN_TTL:
            return entry["payload"]
        try:
            payload = build_earnings_payload(ticker)
        except Exception:
            traceback.print_exc()
            if entry is not None:
                return entry["payload"]
            return {"ticker": ticker, "available": False}
        _earn_caches[ticker] = {"payload": payload, "ts": time.time()}
        return payload


_spy_lock = threading.Lock()
_spy_cache = {"ts": 0.0, "price": None}


def get_cached_spy_price(max_age_seconds=4.0):
    """Return SPY's live last price, refreshing at most every few seconds."""
    now = time.time()
    with _spy_lock:
        if _spy_cache["price"] is not None and now - _spy_cache["ts"] < max_age_seconds:
            return _spy_cache["price"]
        try:
            last, _ = _fetch_symbol_quote("SPY", "etf")
        except Exception:
            last = None
        if last is not None:
            _spy_cache["price"] = _to_float(last)
            _spy_cache["ts"] = time.time()
        return _spy_cache["price"]


def build_leap_payload():
    """Return the LEAP-options theta curves plus per-point drill-down URLs."""
    nl = Nasdaq_Leap()
    df, dict_color = nl.get_nasdaq_leap_option_chain()
    if df is None or df.empty:
        raise RuntimeError("No LEAP data returned from Nasdaq.")

    df["c_Volume_1"] = pd.to_numeric(df["c_Volume"].astype(str), errors="coerce").fillna(0)
    df["c_Openinterest"] = pd.to_numeric(df["c_Openinterest"].astype(str), errors="coerce").fillna(0)
    spot = df["strike"].min()

    def marker_radius(strike, oi):
        if strike > spot:
            return max(oi / 600.0, 0)
        return 0

    series = []
    for expirydt, grp in df.groupby("expirygroup"):
        g = grp.sort_values(by="strike")
        days = int((pd.to_datetime(expirydt, format="%b %d %Y") - pd.Timestamp.today()) / np.timedelta64(1, "D"))
        green = int(dict_color.get(expirydt, 128))
        points = []
        for _, row in g.iterrows():
            strike = _to_float(row["strike"])
            last = _to_float(row["c_Last"])
            oi = _to_float(row["c_Openinterest"]) or 0
            vol = _to_float(row["c_Volume_1"]) or 0
            points.append({
                "x": strike,
                "y": last,
                "oi": oi,
                "vol": vol,
                "radius": round(marker_radius(strike or 0, oi), 2),
                "url": row.get("drillDownURL", ""),
            })
        series.append({
            "expiry": expirydt,
            "color": f"rgb(0,{green},0)",
            "days_to_expiry": days,
            "points": points,
        })

    # Order legend the way the Plotly version did: nearest expiry first.
    series.sort(key=lambda s: s["days_to_expiry"])
    return {
        "ticker": "TSLA",
        "timestamp": datetime.today().strftime("%I:%M %p"),
        "series": series,
    }
