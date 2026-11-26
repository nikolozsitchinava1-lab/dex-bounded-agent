import asyncio
import time
import httpx
from config import settings
from database import get_conn

_backfill_lock = asyncio.Lock()


class StaleMarketDataError(RuntimeError):
    """Raised when latest 15m OHLCV data exceeds MAX_CANDLE_AGE_SEC."""


def _count_candles() -> int:
    conn = get_conn()
    try:
        return conn.execute(
            "SELECT COUNT(*) FROM historical_candles WHERE pair_address = ? AND timeframe = '15m'",
            (settings.PAIR_ADDRESS,),
        ).fetchone()[0]
    finally:
        conn.close()


def get_latest_candle_timestamp() -> int | None:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT MAX(timestamp) FROM historical_candles WHERE pair_address = ? AND timeframe = '15m'",
            (settings.PAIR_ADDRESS,),
        ).fetchone()
        return int(row[0]) if row and row[0] is not None else None
    finally:
        conn.close()


def ensure_fresh_candles(max_age_sec: int | None = None) -> int:
    """Reject strategy execution if the latest 15m candle is stale."""
    limit = max_age_sec if max_age_sec is not None else settings.MAX_CANDLE_AGE_SEC
    latest_ts = get_latest_candle_timestamp()
    if latest_ts is None:
        raise StaleMarketDataError("BLOCKED: No historical 15m candles available in database.")
    age_sec = int(time.time()) - latest_ts
    if age_sec > limit:
        raise StaleMarketDataError(
            f"BLOCKED: Latest 15m candle is stale ({age_sec}s old > {limit}s max allowed)."
        )
    return latest_ts


def _insert_and_prune_candles(rows: list[tuple], rolling_window: int) -> int:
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
        # Retain a rolling window of the newest `rolling_window` candles
        conn.execute(
            """
            DELETE FROM historical_candles
            WHERE pair_address = ? AND timeframe = '15m'
              AND timestamp NOT IN (
                  SELECT timestamp FROM historical_candles
                  WHERE pair_address = ? AND timeframe = '15m'
                  ORDER BY timestamp DESC
                  LIMIT ?
              )
            """,
            (settings.PAIR_ADDRESS, settings.PAIR_ADDRESS, rolling_window),
        )
        conn.commit()
        return conn.execute(
            "SELECT COUNT(*) FROM historical_candles WHERE pair_address = ? AND timeframe = '15m'",
            (settings.PAIR_ADDRESS,),
        ).fetchone()[0]
    finally:
        conn.close()


async def _fetch_ohlcv_page(
    client: httpx.AsyncClient, url: str, headers: dict, before_ts: int | None = None
) -> list:
    rate_limit_retries = 0
    while True:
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

        resp.raise_for_status()
        return resp.json().get("data", {}).get("attributes", {}).get("ohlcv_list", [])


async def backfill_historical_ohlcv(target_candles: int = 2000) -> int:
    """Sync newest 15m candles first, then backfill history up to `target_candles`."""
    async with _backfill_lock:
        url = (
            f"https://api.geckoterminal.com/api/v2/networks/"
            f"{settings.CHAIN_ID}/pools/{settings.PAIR_ADDRESS}/ohlcv/minute"
        )
        headers = {"Accept": "application/json;version=20230203"}

        async with httpx.AsyncClient(timeout=20.0) as client:
            # 1. Always sync forward from the newest source candles first
            latest_ohlcv = await _fetch_ohlcv_page(client, url, headers, before_ts=None)
            if latest_ohlcv:
                latest_rows = [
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
                    for c in latest_ohlcv
                ]
                total_stored = _insert_and_prune_candles(latest_rows, target_candles)
                oldest_ts = min(r[2] for r in latest_rows)
            else:
                total_stored = _count_candles()
                oldest_ts = None

            # 2. If fewer than `target_candles` exist, walk backward to fill the window
            before_ts = (oldest_ts - 1) if oldest_ts is not None else None
            while total_stored < target_candles:
                await asyncio.sleep(2.0)
                ohlcv_list = await _fetch_ohlcv_page(client, url, headers, before_ts=before_ts)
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
                total_stored = _insert_and_prune_candles(rows, target_candles)
                oldest_ts = min(r[2] for r in rows)
                before_ts = oldest_ts - 1

        return total_stored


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