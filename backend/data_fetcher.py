import asyncio
import time
import httpx
from config import settings
from database import get_conn

_backfill_lock = asyncio.Lock()


def _count_candles() -> int:
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM historical_candles WHERE pair_address = ? AND timeframe = '15m'",
            (settings.PAIR_ADDRESS,),
        ).fetchone()[0]
    finally:
        conn.close()


def _insert_candles(rows: list[tuple]) -> int:
    conn = get_conn()
    try:
        conn.executemany(
            """
            INSERT OR REPLACE INTO historical_candles
            (pair_address, timeframe, timestamp, open, high, low, close, volume)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        conn.commit()
        return conn.execute(
            "SELECT COUNT(*) FROM historical_candles WHERE pair_address = ? AND timeframe = '15m'",
            (settings.PAIR_ADDRESS,),
        ).fetchone()[0]
    finally:
        conn.close()


async def backfill_historical_ohlcv(target_candles: int = 2000) -> int:
    async with _backfill_lock:
        existing = _count_candles()
        if existing >= target_candles:
            return existing

        url = (
            f"https://api.geckoterminal.com/api/v2/networks/"
            f"{settings.CHAIN_ID}/pools/{settings.PAIR_ADDRESS}/ohlcv/minute"
        )
        headers = {"Accept": "application/json;version=20230203"}
        before_ts = None
        total_inserted = existing
        rate_limit_retries = 0

        async with httpx.AsyncClient(timeout=20.0) as client:
            while total_inserted < target_candles:
                params: dict[str, int] = {"aggregate": 15, "limit": 1000}
                if before_ts is not None:
                    params["before_timestamp"] = before_ts

                resp = await client.get(url, params=params, headers=headers)
                if resp.status_code == 429:
                    rate_limit_retries += 1
                    if rate_limit_retries > 5:
                        raise RuntimeError("GeckoTerminal rate limit exceeded after 5 retries.")
                    await asyncio.sleep(min(12.0 * rate_limit_retries, 30.0))
                    continue

                rate_limit_retries = 0
                resp.raise_for_status()

                ohlcv_list = resp.json().get("data", {}).get("attributes", {}).get("ohlcv_list", [])
                if not ohlcv_list:
                    break

                rows = [
                    (
                        settings.PAIR_ADDRESS,
                        "15m",
                        int(c[0]),
                        float(c[1]),
                        float(c[2]),
                        float(c[3]),
                        float(c[4]),
                        float(c[5]),
                    )
                    for c in ohlcv_list
                ]

                total_inserted = _insert_candles(rows)
                oldest_ts = min(r[2] for r in rows)
                before_ts = oldest_ts - 1

                if total_inserted < target_candles:
                    await asyncio.sleep(3.0)

        return total_inserted


async def fetch_dexscreener_snapshot() -> dict:
    url = f"https://api.dexscreener.com/latest/dex/pairs/{settings.CHAIN_ID}/{settings.PAIR_ADDRESS}"
    async with httpx.AsyncClient(timeout=15.0) as client:
        resp = await client.get(url)
        resp.raise_for_status()
        data = resp.json()

    pairs = data.get("pairs") or ([data["pair"]] if data.get("pair") else [])
    if not pairs:
        raise ValueError("DexScreener returned no pair data for locked pool.")

    pair = pairs[0]
    price_raw = pair.get("priceUsd")
    if price_raw is None:
        raise ValueError("DexScreener snapshot missing priceUsd.")
    price_usd = float(price_raw)
    if price_usd <= 0:
        raise ValueError("DexScreener returned non-positive priceUsd.")

    liq = pair.get("liquidity") or {}
    reserve_base = float(liq.get("base") or 0)
    reserve_quote = float(liq.get("quote") or 0)
    liquidity_usd = float(liq.get("usd") or 0)
    if reserve_base <= 0 or reserve_quote <= 0:
        raise ValueError("DexScreener returned non-positive pool reserves.")

    now_ts = int(time.time())
    snapshot = {
        "pair_address": settings.PAIR_ADDRESS,
        "timestamp": now_ts,
        "price_usd": price_usd,
        "reserve_base": reserve_base,
        "reserve_quote": reserve_quote,
        "liquidity_usd": liquidity_usd,
        "volume_24h": float((pair.get("volume") or {}).get("h24") or 0),
        "dex_id": pair.get("dexId", "raydium"),
    }

    conn = get_conn()
    try:
        conn.execute(
            """
            INSERT INTO live_snapshots
            (pair_address, timestamp, price_usd, reserve_base, reserve_quote, liquidity_usd)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                snapshot["pair_address"],
                snapshot["timestamp"],
                snapshot["price_usd"],
                snapshot["reserve_base"],
                snapshot["reserve_quote"],
                snapshot["liquidity_usd"],
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return snapshot