import asyncio
from contextlib import asynccontextmanager
from typing import Literal
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

from config import settings
from database import init_db, get_conn
from data_fetcher import backfill_historical_ohlcv, fetch_dexscreener_snapshot
from strategy import StrategyParams
from backtester import run_backtest, run_walk_forward
from agent_tools import (
    get_live_market_state,
    tool_get_portfolio_metrics,
    tool_step_paper_trader,
    run_agent_chat,
)


async def dexscreener_poll_loop():
    while True:
        try:
            await fetch_dexscreener_snapshot()
        except Exception as e:
            print(f"[Poller warning] {e}")
        await asyncio.sleep(15)


async def warm_backfill_task():
    try:
        await backfill_historical_ohlcv(2000)
    except Exception as e:
        print(f"[Backfill startup warning] {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    poll_task = asyncio.create_task(dexscreener_poll_loop())
    backfill_task = asyncio.create_task(warm_backfill_task())
    try:
        yield
    finally:
        poll_task.cancel()
        backfill_task.cancel()


app = FastAPI(title="Bounded-Autonomy DEX Trading Agent", lifespan=lifespan)

cors_origins = settings.get_cors_origins()
allow_creds = "*" not in cors_origins

app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=allow_creds,
    allow_methods=["*"],
    allow_headers=["*"],
)


class ChatRequest(BaseModel):
    message: str


class PaperStepRequest(BaseModel):
    force_signal: Literal["BUY", "SELL"] | None = None


@app.get("/api/health")
async def health():
    conn = get_conn()
    try:
        candle_count = conn.execute("SELECT COUNT(*) FROM historical_candles").fetchone()[0]
        snap_count = conn.execute("SELECT COUNT(*) FROM live_snapshots").fetchone()[0]
    finally:
        conn.close()
    return {
        "status": "ok",
        "chain_id": settings.CHAIN_ID,
        "pair_address": settings.PAIR_ADDRESS,
        "pair_label": f"{settings.BASE_SYMBOL}/{settings.QUOTE_SYMBOL}",
        "cached_candles": candle_count,
        "live_snapshots": snap_count,
    }


@app.post("/api/backfill")
async def trigger_backfill():
    try:
        count = await backfill_historical_ohlcv(2000)
        return {"status": "ok", "cached_candles": count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/live")
async def get_live():
    try:
        state = await get_live_market_state(use_cache_if_fresh=True)
        portfolio = tool_get_portfolio_metrics()
        conn = get_conn()
        try:
            recent_trades = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM simulated_trades WHERE mode = 'PAPER' ORDER BY id DESC LIMIT 20"
                ).fetchall()
            ]
            recent_ticks = [
                dict(r)
                for r in conn.execute(
                    "SELECT timestamp, price_usd, liquidity_usd FROM live_snapshots ORDER BY id DESC LIMIT 40"
                ).fetchall()
            ]
        finally:
            conn.close()
        return {
            "market": state,
            "portfolio": portfolio,
            "recent_trades": recent_trades,
            "recent_ticks": list(reversed(recent_ticks)),
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/backtest")
async def post_backtest(params: StrategyParams):
    try:
        await backfill_historical_ohlcv(2000)
        return await asyncio.to_thread(run_backtest, params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/walk-forward")
async def get_walk_forward(
    ema_fast: int = Query(default=12, ge=3, le=50),
    ema_slow: int = Query(default=26, ge=10, le=200),
    rsi_period: int = Query(default=14, ge=5, le=30),
    rsi_buy_threshold: float = Query(default=55.0, ge=30.0, le=75.0),
    stop_loss_pct: float = Query(default=0.03, ge=0.005, le=0.15),
):
    try:
        params = StrategyParams(
            ema_fast=ema_fast,
            ema_slow=ema_slow,
            rsi_period=rsi_period,
            rsi_buy_threshold=rsi_buy_threshold,
            stop_loss_pct=stop_loss_pct,
        )
        await backfill_historical_ohlcv(2000)
        return await asyncio.to_thread(run_walk_forward, params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/walk-forward")
async def post_walk_forward(params: StrategyParams):
    try:
        await backfill_historical_ohlcv(2000)
        return await asyncio.to_thread(run_walk_forward, params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post("/api/paper-step")
async def post_paper_step(req: PaperStepRequest):
    try:
        return await tool_step_paper_trader(req.force_signal)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post("/api/agent/chat")
async def post_agent_chat(req: ChatRequest):
    try:
        return await run_agent_chat(req.message)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/audit-logs")
async def get_audit_logs():
    conn = get_conn()
    try:
        rows = [
            dict(r)
            for r in conn.execute("SELECT * FROM agent_audit_log ORDER BY id DESC LIMIT 25").fetchall()
        ]
    finally:
        conn.close()
    return {"logs": rows}