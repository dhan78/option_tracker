"""FastAPI application serving the Highcharts option-tracker dashboard."""

from __future__ import annotations

import asyncio
import json
import os
import pathlib
import time
import traceback
from contextlib import asynccontextmanager, suppress
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import orjson
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from starlette.middleware.gzip import GZipMiddleware

from option_tracker.utils.pc_utils import get_headers, http_get, is_regular_session
from option_tracker.webapp.data import (
    build_option_chain_payload,
    build_leap_payload,
    build_spot_payload,
    get_cached_option_chain,
    get_cached_spot_price,
    get_cached_spy_price,
    _compute_gex,
    _compute_charm,
    record_pin,
    get_pin_history,
    record_iv_daily,
    get_iv_stats,
    get_iv_daily_history,
    get_iv_rv_history,
    get_tracked_tickers,
    get_cached_earnings,
    _earnings_within,
    get_dte1_stats,
    DEFAULT_TICKER,
)

STATIC_DIR = pathlib.Path(__file__).parent / "static"

# Streaming cadence knobs (seconds) — override via environment variables.
WS_INTERVAL_SECONDS = int(os.environ.get("OPTION_STREAM_INTERVAL", "15"))
SPOT_INTERVAL_SECONDS = int(os.environ.get("SPOT_STREAM_INTERVAL", "5"))
SPOT_CLOSED_INTERVAL_SECONDS = int(os.environ.get("SPOT_STREAM_CLOSED_INTERVAL", "60"))


def _et_epoch_ms():
    """Current ET wall-clock encoded as an epoch (matches Nasdaq chart x values)."""
    et = datetime.now(ZoneInfo("America/New_York"))
    return int(et.replace(tzinfo=timezone.utc).timestamp() * 1000)


# Record pin snapshots continuously (k=0.3) so the tracker keeps filling even with
# no browser open. Shares the 14s chain cache, so it adds no extra Nasdaq load.
_PIN_RECORD_INTERVAL = 30


async def _record_one(ticker):
    try:
        payload = await asyncio.to_thread(get_cached_option_chain, ticker)
        if not is_regular_session(payload.get("marketStatus")):
            return  # overnight quotes are stale; the >1h gap then starts a fresh session
        expiries = payload.get("expiries") or []
        gex = await asyncio.to_thread(
            _compute_gex, expiries, payload.get("lastSalePrice"), 0.3
        )
        atm_iv = (payload.get("front_iv") or {}).get("iv")
        record_pin(gex, atm_iv, ticker)
        cm = payload.get("cm_iv") or {}
        record_iv_daily(atm_iv, payload.get("marketStatus"), ticker, cm30=cm.get("cm30"),
                        cm7=cm.get("cm7"), earn30=_earnings_within(ticker, 30), dte1=payload.get("dte1"))
    except Exception:
        traceback.print_exc()


async def _pin_recorder():
    while True:
        # Tickers rebuild under per-ticker locks, so refresh them concurrently.
        await asyncio.gather(*(_record_one(t) for t in list(get_tracked_tickers())))
        await asyncio.sleep(_PIN_RECORD_INTERVAL)


@asynccontextmanager
async def lifespan(_app):
    task = asyncio.create_task(_pin_recorder())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


app = FastAPI(title="Options Pulse", lifespan=lifespan)
app.add_middleware(GZipMiddleware, minimum_size=500)


@app.middleware("http")
async def no_store(request, call_next):
    """Always serve fresh HTML/JS/CSS so browsers never run stale dashboard code."""
    response = await call_next(request)
    if request.url.path == "/" or request.url.path.startswith(("/leap", "/static")):
        response.headers["Cache-Control"] = "no-store, max-age=0"
    return response


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "option_chain.html")


@app.get("/leap")
def leap_page():
    return FileResponse(STATIC_DIR / "leap.html")


@app.get("/favicon.ico")
def favicon():
    return FileResponse(STATIC_DIR / "favicon.svg", media_type="image/svg+xml")


def _diff_message(last, payload):
    """Build a 'full' or per-expiry 'delta' message for the WebSocket stream."""
    same_structure = last is not None and (
        [e["expiry"] for e in last["expiries"]] == [e["expiry"] for e in payload["expiries"]]
    )
    if not same_structure:
        return {"type": "full", "payload": payload}

    last_by = {e["expiry"]: e for e in last["expiries"]}
    changed = {
        e["expiry"]: e
        for e in payload["expiries"]
        if json.dumps(e, sort_keys=True) != json.dumps(last_by.get(e["expiry"]), sort_keys=True)
    }
    return {
        "type": "delta",
        "lastSalePrice": payload["lastSalePrice"],
        "prevClose": payload["prevClose"],
        "marketStatus": payload["marketStatus"],
        "dataSource": payload["dataSource"],
        "timestamp": payload["timestamp"],
        "expiries": changed,
        "front_iv": payload.get("front_iv"),
        "gex": payload["gex"],
        "charm": payload["charm"],
        "wheel": payload["wheel"],
    }


@app.websocket("/ws/option-chain")
async def ws_option_chain(ws: WebSocket):
    """Stream option-chain updates: an initial full payload then per-expiry deltas."""
    await ws.accept()
    ticker = ws.query_params.get("ticker") or DEFAULT_TICKER
    last = None
    try:
        while True:
            try:
                payload = await asyncio.to_thread(get_cached_option_chain, ticker)
            except Exception as exc:
                traceback.print_exc()
                await ws.send_text(orjson.dumps({"error": str(exc)}).decode())
                await asyncio.sleep(WS_INTERVAL_SECONDS)
                continue
            await ws.send_text(orjson.dumps(_diff_message(last, payload)).decode())
            last = payload
            await asyncio.sleep(WS_INTERVAL_SECONDS)
    except WebSocketDisconnect:
        return
    except Exception:
        traceback.print_exc()
        return


@app.get("/api/option-chain")
def api_option_chain(ticker: str = Query(DEFAULT_TICKER)):
    try:
        return get_cached_option_chain(ticker)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.get("/api/gex")
def api_gex(k: float = Query(0.0, ge=0.0, le=2.0), ticker: str = Query(DEFAULT_TICKER),
            iv_lb: int = Query(30, ge=10, le=252)):
    """Recompute GEX + charm off the cached chain using adjusted OI (OI + k·vol)."""
    try:
        payload = get_cached_option_chain(ticker)
        spot = payload.get("lastSalePrice")
        expiries = payload.get("expiries") or []
        gex = _compute_gex(expiries, spot, blend_k=k)
        atm_iv = (payload.get("front_iv") or {}).get("iv")
        return {
            "k": k,
            "gex": gex,
            "charm": _compute_charm(expiries, spot, blend_k=k),
            "pin_history": get_pin_history(ticker),
            "iv_stats": get_iv_stats(atm_iv, ticker, cm30=(payload.get("cm_iv") or {}).get("cm30"),
                                     cm7=(payload.get("cm_iv") or {}).get("cm7")),
            "iv_daily": get_iv_daily_history(ticker),
            "iv_rv": get_iv_rv_history(ticker),
            "dte1": get_dte1_stats(ticker, payload.get("dte1"), iv_lb),
        }
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.get("/api/earnings")
def api_earnings(ticker: str = Query(DEFAULT_TICKER)):
    return get_cached_earnings(ticker)


@app.get("/api/leap")
def api_leap():
    try:
        return build_leap_payload()
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.get("/api/spot")
def api_spot(ticker: str = Query(DEFAULT_TICKER)):
    try:
        return build_spot_payload(ticker)
    except Exception as exc:
        traceback.print_exc()
        return JSONResponse(status_code=502, content={"error": str(exc)})


@app.websocket("/ws/spot")
async def ws_spot(ws: WebSocket):
    """Stream the ticker's live last price; the client may set its own cadence."""
    await ws.accept()
    ticker = ws.query_params.get("ticker") or DEFAULT_TICKER
    cfg = {"interval": SPOT_INTERVAL_SECONDS}

    async def reader():
        # Client sends {"interval": N} to change this connection's cadence.
        try:
            while True:
                msg = await ws.receive_text()
                try:
                    d = json.loads(msg)
                    if "interval" in d:
                        cfg["interval"] = max(1, min(300, int(d["interval"])))
                except Exception:
                    pass
        except Exception:
            return

    reader_task = asyncio.create_task(reader())
    try:
        while True:
            try:
                price, status = await asyncio.to_thread(get_cached_spot_price, ticker)
                spy = await asyncio.to_thread(get_cached_spy_price)
            except Exception:
                await asyncio.sleep(cfg["interval"])
                continue
            await ws.send_text(orjson.dumps(
                {"t": _et_epoch_ms(), "price": price, "spy": spy, "status": status}
            ).decode())
            # Slow the stream when the market is closed (price won't move); pre-market counts as live.
            s = (status or "").lower()
            is_open = "open" in s or "pre" in s
            delay = cfg["interval"] if is_open else max(cfg["interval"], SPOT_CLOSED_INTERVAL_SECONDS)
            await asyncio.sleep(delay)
    except WebSocketDisconnect:
        return
    except Exception:
        return
    finally:
        reader_task.cancel()


@app.get("/api/leap/drilldown")
def api_leap_drilldown(url: str = Query(...)):
    """Server-side proxy for a LEAP contract's drill-down chart image."""
    if not url.startswith("https://app.quotemedia.com/"):
        raise HTTPException(status_code=400, detail="Unsupported drill-down URL.")
    try:
        resp = http_get(url, headers=get_headers(), timeout=15)
        resp.raise_for_status()
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Drill-down fetch failed: {exc}")
    media_type = resp.headers.get("Content-Type", "image/png")
    return Response(content=resp.content, media_type=media_type)


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def main():
    import uvicorn

    print("Starting option-tracker (Highcharts) on http://0.0.0.0:8050")
    uvicorn.run(app, host="0.0.0.0", port=8050)


if __name__ == "__main__":
    main()
