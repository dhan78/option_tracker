"""Import broker order-status CSV exports into the local datastore for trade-journal analysis.

    python scripts/import_orders.py <export.csv> [<export2.csv> ...]

Tables (in the git-ignored data_store.sqlite):
  trade_orders     raw option fills, keyed by order number, so re-importing overlapping exports is safe
  trade_positions  rebuilt on each run: one row per contract with net P&L, outcome and entry conditions
"""
from __future__ import annotations

import sqlite3
import sys

import numpy as np
import pandas as pd

import option_tracker.webapp.data as d
from option_tracker.utils.pc_utils import db, http_get

OPT_RE = r"^(?P<und>[A-Z]+) (?P<exp>\d\d/\d\d/\d{4}) (?P<k>[\d.]+) (?P<cp>[CP])$"


def load_orders(path: str) -> pd.DataFrame:
    o = pd.read_csv(path)
    o = o[o["Status"].isin(["Filled", "Closed partial fill"])].copy()
    m = o["Symbol"].str.extract(OPT_RE)
    o = o[m["und"].notna()].copy()
    m = m.loc[o.index]
    return pd.DataFrame({
        "order_number": o["Order Number"].astype(str),
        "symbol": o["Symbol"],
        "underlying": m["und"],
        "expiry": pd.to_datetime(m["exp"]).dt.strftime("%Y-%m-%d"),
        "strike": m["k"].astype(float),
        "right": m["cp"],
        "action": o["Action"],
        "status": o["Status"],
        "qty_ordered": o["Quantity|Face Value"].str.extract(r"(\d+)")[0].astype(int),
        "price": o["Fill Price"].str.replace("$", "", regex=False).astype(float),
        "ts": pd.to_datetime(o["Time and Date(ET)"], format="%I:%M %p %m/%d/%Y").dt.strftime("%Y-%m-%d %H:%M"),
    })


def save_orders(conn: sqlite3.Connection, new: pd.DataFrame) -> int:
    conn.execute("""CREATE TABLE IF NOT EXISTS trade_orders (
        order_number TEXT PRIMARY KEY, symbol TEXT, underlying TEXT, expiry TEXT, strike REAL, right TEXT,
        action TEXT, status TEXT, qty_ordered INTEGER, price REAL, ts TEXT)""")
    before = conn.execute("SELECT COUNT(*) FROM trade_orders").fetchone()[0]
    conn.executemany(
        "INSERT OR IGNORE INTO trade_orders VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        new[["order_number", "symbol", "underlying", "expiry", "strike", "right", "action", "status",
             "qty_ordered", "price", "ts"]].itertuples(index=False, name=None),
    )
    conn.commit()
    return conn.execute("SELECT COUNT(*) FROM trade_orders").fetchone()[0] - before


def daily_closes(ticker: str, start: str) -> dict:
    url = (f"https://api.nasdaq.com/api/quote/{ticker}/historical?assetclass=stocks"
           f"&fromdate={start}&limit=9999&todate={d.et_now():%Y-%m-%d}")
    rows = http_get(url, timeout=20).json()["data"]["tradesTable"]["rows"]
    return {pd.to_datetime(r["date"]).strftime("%Y-%m-%d"): float(r["close"].replace("$", "").replace(",", ""))
            for r in rows}


def build_positions(conn: sqlite3.Connection) -> pd.DataFrame:
    o = pd.read_sql("SELECT * FROM trade_orders", conn)
    o["ts"] = pd.to_datetime(o["ts"])
    o["qty"] = o["qty_ordered"]
    sells = o["action"].str.startswith("Sell")
    # The export omits filled size on partial fills: treat a partial closing fill as the remainder still open.
    for i in o.index[(o["status"] == "Closed partial fill") & ~sells]:
        g = o[o["symbol"] == o.at[i, "symbol"]]
        other = g[(g.index != i) & ~g["action"].str.startswith("Sell")]["qty"].sum()
        o.at[i, "qty"] = max(0, g[g["action"].str.startswith("Sell")]["qty"].sum() - other)
    o["cash"] = np.where(sells, 1, -1) * o["qty"] * o["price"] * 100

    today = d.et_now().strftime("%Y-%m-%d")
    out = []
    for und, gu in o.groupby("underlying"):
        closes = daily_closes(und, (gu["ts"].min() - pd.Timedelta(days=10)).strftime("%Y-%m-%d"))
        table = db.snapshot_table(und)
        try:
            snap = pd.read_sql(f"SELECT load_dt, load_tm, MAX(tsla_spot_price) spot FROM {table} GROUP BY load_dt, load_tm", conn)
            snap["ts"] = pd.to_datetime(snap["load_dt"] + " " + snap["load_tm"])
        except Exception:
            snap = pd.DataFrame(columns=["ts", "spot"])
        d.get_rv_stats(und)
        rvc = d._rv_caches.get(d._norm_ticker(und)) or {}
        ew, rv20 = rvc.get("ewma_series") or {}, rvc.get("series") or {}
        cm = dict(conn.execute("SELECT date, cm30_close FROM iv_daily WHERE ticker=? AND cm30_close IS NOT NULL", (und,)).fetchall()) \
            if conn.execute("SELECT name FROM sqlite_master WHERE name='iv_daily'").fetchone() else {}
        for sym, g in gu.groupby("symbol"):
            g = g.sort_values("ts")
            first = g.iloc[0]
            sold, bought = g[g["action"].str.startswith("Sell")], g[~g["action"].str.startswith("Sell")]
            open_qty = sold["qty"].sum() - bought["qty"].sum()
            exp, k, right = first["expiry"], first["strike"], first["right"]
            c = closes.get(exp)
            if open_qty <= 0:
                outcome = "bought back"
            elif exp >= today:
                outcome = "open"
            elif c is None:
                outcome = "expired (no close)"
            else:
                itm = c > k if right == "C" else c < k
                outcome = "assigned" if itm else "expired worthless"
            s = snap[(snap["ts"] <= first["ts"]) & (snap["ts"].dt.date == first["ts"].date())]
            spot = float(s.sort_values("ts")["spot"].iloc[-1]) if len(s) else None
            prior = max((x for x in ew if x < first["ts"].strftime("%Y-%m-%d")), default=None)
            dte = (pd.Timestamp(exp) - first["ts"].normalize()).days
            out.append({
                "symbol": sym, "underlying": und, "side": "CC" if right == "C" else "CSP", "expiry": exp, "strike": k,
                "entry_ts": first["ts"].strftime("%Y-%m-%d %H:%M"), "entry_weekday": first["ts"].strftime("%a"),
                "dte": int(dte), "hold": "same-day" if dte == 0 else "overnight",
                "contracts": int(sold["qty"].sum()),
                "avg_sold": round(float((sold["qty"] * sold["price"]).sum() / sold["qty"].sum()), 4) if len(sold) else None,
                "avg_bought": round(float((bought["qty"] * bought["price"]).sum() / bought["qty"].sum()), 4) if len(bought) else None,
                "net": round(float(g["cash"].sum()), 2), "outcome": outcome, "exp_close": c,
                "spot_entry": spot, "dist_pct": round(abs(k - spot) / spot * 100, 2) if spot else None,
                "rv_ewma": ew.get(prior), "rv20": rv20.get(prior), "iv30": cm.get(prior),
            })
    pos = pd.DataFrame(out).sort_values("entry_ts")
    pos.to_sql("trade_positions", conn, if_exists="replace", index=False)
    return pos


def main(paths: list[str]) -> None:
    if not paths:
        sys.exit(__doc__)
    conn = sqlite3.connect(db.DB_PATH)
    try:
        for p in paths:
            print(f"{p}: {save_orders(conn, load_orders(p))} new fills")
        pos = build_positions(conn)
    finally:
        conn.close()
    done = pos[pos["outcome"] != "open"]
    w, l = done.loc[done.net > 0, "net"].sum(), done.loc[done.net < 0, "net"].sum()
    print(f"trade_positions: {len(pos)} rows ({len(pos) - len(done)} open) | net ${done.net.sum():,.0f} | "
          f"PF {w / abs(l) if l else float('inf'):.2f} | assigned {int((done.outcome == 'assigned').sum())}")
    for h, g in done.groupby("hold"):
        gw, gl = g.loc[g.net > 0, "net"].sum(), g.loc[g.net < 0, "net"].sum()
        print(f"  {h:9s} n={len(g):3d} net ${g.net.sum():>10,.0f}  PF {gw / abs(gl) if gl else float('inf'):.2f}")


if __name__ == "__main__":
    main(sys.argv[1:])
