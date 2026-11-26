import asyncio
import hmac
import re
import time
from collections import defaultdict, deque
from contextlib import asynccontextmanager
from typing import Literal
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from config import settings
from database import init_db, get_conn
from data_fetcher import (
    backfill_historical_ohlcv,
    fetch_dexscreener_snapshot,
    get_latest_candle_timestamp,
)
from strategy import StrategyParams
from backtester import run_backtest, run_walk_forward
from agent_tools import (
    get_live_market_state,
    tool_get_portfolio_metrics,
    tool_step_paper_trader,
    run_agent_chat,
)

_rate_buckets: dict[str, deque[float]] = defaultdict(deque)
_USER_ID_PATTERN = re.compile(r"^[a-zA-Z0-9_-]{1,64}$")


def resolve_user_id(x_user_id: str | None = Header(default="default")) -> str:
    uid = (x_user_id or "default").strip()
    if not _USER_ID_PATTERN.match(uid):
        raise HTTPException(status_code=400, detail="Invalid X-User-Id header format.")
    return uid


def require_api_key(
    x_api_key: str | None = Header(default=None),
    authorization: str | None = Header(default=None),
) -> None:
    expected = settings.API_AUTH_TOKEN.strip()
    if not expected:
        return  # Local development mode when API_AUTH_TOKEN is unset

    supplied = (x_api_key or "").strip()
    if not supplied and authorization and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()

    if not supplied or not hmac.compare_digest(supplied, expected):
        raise HTTPException(status_code=401, detail="Unauthorized: valid API key required.")


def rate_limit(max_per_min: int, scope: str):
    async def _limiter(request: Request) -> None:
        client_ip = request.client.host if request.client else "unknown"
        key = f"{scope}:{client_ip}"
        now = time.monotonic()
        bucket = _rate_buckets[key]
        while bucket and now - bucket[0] > 60.0:
            bucket.popleft()
        if len(bucket) >= max_per_min:
            raise HTTPException(status_code=429, detail=f"Rate limit exceeded ({max_per_min}/min).")
        bucket.append(now)

    return _limiter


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
    message: str = Field(..., min_length=1, max_length=settings.MAX_CHAT_CHARS)


class PaperStepRequest(BaseModel):
    force_signal: Literal["BUY", "SELL"] | None = None
    idempotency_key: str | None = Field(default=None, max_length=128)


@app.get("/api/health")
async def health():
    conn = get_conn()
    try:
        candle_count = conn.execute("SELECT COUNT(*) FROM historical_candles").fetchone()[0]
        snap_count = conn.execute("SELECT COUNT(*) FROM live_snapshots").fetchone()[0]
    finally:
        conn.close()

    latest_ts = get_latest_candle_timestamp()
    age_sec = (int(time.time()) - latest_ts) if latest_ts is not None else None
    is_fresh = age_sec is not None and age_sec <= settings.MAX_CANDLE_AGE_SEC

    return {
        "status": "ok" if is_fresh else "degraded",
        "candles_fresh": is_fresh,
        "latest_candle_age_sec": age_sec,
        "chain_id": settings.CHAIN_ID,
        "pair_address": settings.PAIR_ADDRESS,
        "pair_label": f"{settings.BASE_SYMBOL}/{settings.QUOTE_SYMBOL}",
        "cached_candles": candle_count,
        "live_snapshots": snap_count,
    }


@app.post(
    "/api/backfill",
    dependencies=[Depends(require_api_key), Depends(rate_limit(10, "backfill"))],
)
async def trigger_backfill():
    try:
        count = await backfill_historical_ohlcv(2000)
        return {"status": "ok", "cached_candles": count}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get("/api/live", dependencies=[Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "live"))])
async def get_live(user_id: str = Depends(resolve_user_id)):
    try:
        state = await get_live_market_state(use_cache_if_fresh=True, user_id=user_id)
        portfolio = tool_get_portfolio_metrics(user_id=user_id)
        conn = get_conn()
        try:
            recent_trades = [
                dict(r)
                for r in conn.execute(
                    "SELECT * FROM simulated_trades WHERE user_id = ? AND mode = 'PAPER' ORDER BY id DESC LIMIT 20",
                    (user_id,),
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


@app.post("/api/backtest", dependencies=[Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "backtest"))])
async def post_backtest(params: StrategyParams):
    try:
        await backfill_historical_ohlcv(2000)
        return await asyncio.to_thread(run_backtest, params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/walk-forward", dependencies=[Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "wf"))])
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


@app.post("/api/walk-forward", dependencies=[Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "wf"))])
async def post_walk_forward(params: StrategyParams):
    try:
        await backfill_historical_ohlcv(2000)
        return await asyncio.to_thread(run_walk_forward, params)
    except Exception as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.post(
    "/api/paper-step",
    dependencies=[
        Depends(require_api_key),
        Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "paper")),
    ],
)
async def post_paper_step(
    req: PaperStepRequest,
    user_id: str = Depends(resolve_user_id),
    idempotency_key: str | None = Header(default=None),
):
    idem = (req.idempotency_key or idempotency_key or "").strip() or None
    try:
        return await tool_step_paper_trader(
            force_signal=req.force_signal,
            user_id=user_id,
            idempotency_key=idem,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.post(
    "/api/agent/chat",
    dependencies=[
        Depends(require_api_key),
        Depends(rate_limit(settings.LLM_RATE_LIMIT_PER_MIN, "chat")),
    ],
)
async def post_agent_chat(req: ChatRequest, user_id: str = Depends(resolve_user_id)):
    try:
        return await run_agent_chat(req.message, user_id=user_id)
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@app.get(
    "/api/audit-logs",
    dependencies=[Depends(require_api_key), Depends(rate_limit(settings.RATE_LIMIT_PER_MIN, "audit"))],
)
async def get_audit_logs(user_id: str = Depends(resolve_user_id)):
    conn = get_conn()
    try:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM agent_audit_log WHERE user_id = ? ORDER BY id DESC LIMIT 25",
                (user_id,),
            ).fetchall()
        ]
    finally:
        conn.close()
    return {"logs": rows}