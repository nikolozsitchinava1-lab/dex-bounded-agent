import asyncio
import math
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from config import settings
from database import get_conn, init_db
from simulator import evaluate_risk_gate, simulate_amm_buy, simulate_amm_sell
from strategy import StrategyParams, compute_indicators
import agent_tools
import main


@pytest.fixture(autouse=True)
def isolated_test_db(tmp_path, monkeypatch):
    db_file = tmp_path / "test_dex_bot.db"
    monkeypatch.setattr(settings, "DB_PATH", str(db_file))
    monkeypatch.setattr(settings, "API_AUTH_TOKEN", "")
    agent_tools._last_snapshot_cache = None
    init_db()
    yield


def _seed_candles(latest_age_sec: int = 60, count: int = 120):
    now = int(time.time())
    end_ts = now - latest_age_sec
    rows = []
    price = 150.0
    for i in range(count):
        ts = end_ts - (count - 1 - i) * 900
        price += math.sin(i / 5.0) * 0.5
        rows.append((settings.PAIR_ADDRESS, "15m", ts, price, price + 0.3, price - 0.3, price, 1000.0))
    conn = get_conn()
    try:
        conn.executemany(
            "INSERT INTO historical_candles VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            rows,
        )
        conn.commit()
    finally:
        conn.close()


# 1. AMM Constant-Product & Round-Trip Invariants
def test_amm_invariants_and_no_free_lunch():
    res_base = 100_000.0
    res_quote = 15_000_000.0

    small_buy = simulate_amm_buy(500.0, res_base, res_quote)
    large_buy = simulate_amm_buy(50_000.0, res_base, res_quote)

    assert small_buy["amount_base"] > 0
    assert large_buy["slippage_pct"] > small_buy["slippage_pct"]

    # Immediate round-trip buy -> sell at static reserves must strictly lose to fees + slippage
    round_trip_sell = simulate_amm_sell(small_buy["amount_base"], res_base, res_quote)
    assert round_trip_sell["amount_quote"] < 500.0


# 2. Risk Gate Boundaries & Non-Finite Input Rejection
def test_risk_gate_boundaries_and_nan():
    # Exact 5% daily loss kill switch
    ok, _ = evaluate_risk_gate("BUY", 500.0, 1_000_000.0, 500_000.0, daily_pnl_pct=-0.0499)
    assert ok is True

    blocked, reason = evaluate_risk_gate("BUY", 500.0, 1_000_000.0, 500_000.0, daily_pnl_pct=-0.05)
    assert blocked is False
    assert "kill-switch" in reason

    # Non-finite input rejection
    nan_blocked, _ = evaluate_risk_gate("BUY", float("nan"), 1_000_000.0, 500_000.0, 0.0)
    assert nan_blocked is False

    with pytest.raises(ValueError):
        simulate_amm_buy(float("inf"), 1000.0, 150000.0)


# 3. 1-Bar Delayed Execution Integrity (No Look-Ahead Bias)
def test_one_bar_delay_no_lookahead():
    closes = [100.0] * 30 + [100.0, 100.0, 120.0]
    df = pd.DataFrame({"close": closes})
    params = StrategyParams(ema_fast=5, ema_slow=15, rsi_period=10, rsi_buy_threshold=55.0)
    ind = compute_indicators(df, params)

    # Signal triggers on bar -1 (the jump to 120), so exec_signal on that same bar must still be HOLD
    assert ind.iloc[-1]["raw_signal"] == "BUY"
    assert ind.iloc[-1]["exec_signal"] == "HOLD"


# 4. Stale Candle Circuit Breaker & Health Check Truthfulness
def test_stale_candles_block_paper_trade_and_degrade_health(monkeypatch):
    _seed_candles(latest_age_sec=3600)  # 1 hour stale (> 20 min max)

    fake_snap = {
        "pair_address": settings.PAIR_ADDRESS,
        "timestamp": int(time.time()),
        "price_usd": 150.0,
        "reserve_base": 100_000.0,
        "reserve_quote": 15_000_000.0,
        "liquidity_usd": 30_000_000.0,
        "volume_24h": 5_000_000.0,
        "dex_id": "raydium",
    }
    monkeypatch.setattr(agent_tools, "fetch_dexscreener_snapshot", AsyncMock(return_value=fake_snap))
    monkeypatch.setattr(agent_tools, "backfill_historical_ohlcv", AsyncMock(return_value=120))

    res = asyncio.run(agent_tools.tool_step_paper_trader(force_signal="BUY"))
    assert res["action"] == "REJECTED"
    assert "stale" in res["reason"].lower()

    client = TestClient(main.app)
    health = client.get("/api/health").json()
    assert health["status"] == "degraded"
    assert health["candles_fresh"] is False


# 5. Concurrency, Single-Position Invariant & Idempotency
def test_concurrent_buys_and_idempotency(monkeypatch):
    _seed_candles(latest_age_sec=60)
    fake_snap = {
        "pair_address": settings.PAIR_ADDRESS,
        "timestamp": int(time.time()),
        "price_usd": 150.0,
        "reserve_base": 100_000.0,
        "reserve_quote": 15_000_000.0,
        "liquidity_usd": 30_000_000.0,
        "volume_24h": 5_000_000.0,
        "dex_id": "raydium",
    }
    monkeypatch.setattr(agent_tools, "fetch_dexscreener_snapshot", AsyncMock(return_value=fake_snap))

    async def _race():
        return await asyncio.gather(
            agent_tools.tool_step_paper_trader(force_signal="BUY", user_id="alice"),
            agent_tools.tool_step_paper_trader(force_signal="BUY", user_id="alice"),
        )

    r1, r2 = asyncio.run(_race())
    actions = sorted([r1["action"], r2["action"]])
    assert actions == ["EXECUTED_BUY", "REJECTED"]

    # Idempotent replay check
    idem_1 = asyncio.run(
        agent_tools.tool_step_paper_trader(force_signal="SELL", user_id="alice", idempotency_key="sell-req-1")
    )
    idem_2 = asyncio.run(
        agent_tools.tool_step_paper_trader(force_signal="SELL", user_id="alice", idempotency_key="sell-req-1")
    )
    assert idem_1["action"] == "EXECUTED_SELL"
    assert idem_2["action"] == "IDEMPOTENT_REPLAY_SELL"

    # User isolation: bob still has untouched $10,000 capital
    bob = agent_tools.tool_get_portfolio_metrics(user_id="bob")
    assert bob["cash_usd"] == 10000.0
    assert bob["paper_trade_count"] == 0


# 6. API Auth & Input Length Caps
def test_auth_and_input_caps(monkeypatch):
    monkeypatch.setattr(settings, "API_AUTH_TOKEN", "secret-demo-token")
    client = TestClient(main.app)

    unauth = client.post("/api/paper-step", json={"force_signal": "BUY"})
    assert unauth.status_code == 401

    oversized = client.post(
        "/api/agent/chat",
        headers={"X-API-Key": "secret-demo-token"},
        json={"message": "x" * 1500},
    )
    assert oversized.status_code == 422


# 7. LLM Tool-Calling Loop & Final Summary
def test_agent_chat_tool_loop(monkeypatch):
    monkeypatch.setattr(settings, "LLM_API_KEY", "test-key")

    tool_call = SimpleNamespace(
        id="tc_1",
        function=SimpleNamespace(name="get_portfolio_metrics", arguments="{}"),
    )
    turn_1 = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="", tool_calls=[tool_call]))])
    turn_2 = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Your paper portfolio has $10,000.00.", tool_calls=None))]
    )

    mock_create = AsyncMock(side_effect=[turn_1, turn_2])
    with patch("agent_tools.AsyncOpenAI") as mock_client_cls:
        mock_client_cls.return_value.chat.completions.create = mock_create
        out = asyncio.run(agent_tools.run_agent_chat("Check my balance"))

    assert "$10,000.00" in out["reply"]
    assert len(out["tool_logs"]) == 1
    assert out["tool_logs"][0]["tool_name"] == "get_portfolio_metrics"