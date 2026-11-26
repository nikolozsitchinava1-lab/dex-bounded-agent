import asyncio
import json
import random
import sqlite3
import time
from openai import AsyncOpenAI, APIError, APITimeoutError, RateLimitError
from config import settings
from database import atomic_transaction, get_conn
from data_fetcher import (
    StaleMarketDataError,
    backfill_historical_ohlcv,
    ensure_fresh_candles,
    fetch_dexscreener_snapshot,
)
from simulator import simulate_amm_buy, simulate_amm_sell, evaluate_risk_gate
from strategy import StrategyParams, compute_indicators
from backtester import load_candles_df, run_backtest

POSITION_EPS = 1e-6
_last_snapshot_cache: dict | None = None

SYSTEM_PROMPT = """You are a Bounded-Autonomy DEX Trading Orchestrator for the locked Raydium SOL/USDC pool.
RULES:
1. NEVER invent prices, reserves, slippage, or PnL numbers.
2. ALWAYS invoke the provided deterministic Python tools to read live DexScreener data, run backtests, step the paper trader, or check portfolio metrics.
3. Clearly distinguish simulated paper-trading results from live capital execution.
4. Explain returned tool metrics concisely and accurately."""


def _log_tool(tool_name: str, input_data: dict, output_data: dict, user_id: str = "default") -> dict:
    now_ts = int(time.time())
    in_str = json.dumps(input_data)
    out_str = json.dumps(output_data)
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO agent_audit_log (user_id, timestamp, tool_name, input_json, output_json) VALUES (?, ?, ?, ?, ?)",
            (user_id, now_ts, tool_name, in_str, out_str),
        )
        conn.commit()
    finally:
        conn.close()
    return {"timestamp": now_ts, "tool_name": tool_name, "input": input_data, "output": output_data}


def _compute_portfolio_from_conn(conn: sqlite3.Connection, user_id: str = "default") -> dict:
    trades = conn.execute(
        "SELECT * FROM simulated_trades WHERE user_id = ? AND mode = 'PAPER' ORDER BY id ASC",
        (user_id,),
    ).fetchall()
    latest_snap = conn.execute(
        "SELECT * FROM live_snapshots ORDER BY id DESC LIMIT 1"
    ).fetchone()

    now_ts = int(time.time())
    cutoff_24h = now_ts - 86400

    cash = settings.INITIAL_CAPITAL_USD
    pos_base = 0.0
    total_fees_gas = 0.0
    realized_pnl = 0.0
    realized_24h = 0.0
    open_entry_cost = 0.0
    open_entry_eff_price = 0.0

    for t in trades:
        total_fees_gas += float(t["fee_usd"]) + float(t["gas_usd"])
        if t["side"] == "BUY":
            cash -= float(t["amount_quote"]) + float(t["gas_usd"])
            pos_base += float(t["amount_base"])
            open_entry_cost += float(t["amount_quote"]) + float(t["gas_usd"])
            open_entry_eff_price = float(t["effective_price"])
        elif t["side"] == "SELL":
            cash += float(t["amount_quote"]) - float(t["gas_usd"])
            pos_base -= float(t["amount_base"])
            pnl = float(t["pnl_net"])
            realized_pnl += pnl
            if int(t["timestamp"]) >= cutoff_24h:
                realized_24h += pnl
            if pos_base <= POSITION_EPS:
                pos_base = 0.0
                open_entry_cost = 0.0
                open_entry_eff_price = 0.0

    spot = float(latest_snap["price_usd"]) if latest_snap else 0.0
    unrealized_pnl = (pos_base * spot - open_entry_cost) if (pos_base > POSITION_EPS and spot > 0) else 0.0
    equity = cash + (pos_base * spot)
    net_profit = equity - settings.INITIAL_CAPITAL_USD
    daily_pnl_pct = (realized_24h + unrealized_pnl) / settings.INITIAL_CAPITAL_USD

    return {
        "user_id": user_id,
        "cash_exact": cash,
        "pos_base_exact": pos_base,
        "open_entry_cost": open_entry_cost,
        "open_entry_eff_price": open_entry_eff_price,
        "daily_pnl_pct": daily_pnl_pct,
        "spot": spot,
        "equity": equity,
        "net_profit": net_profit,
        "realized_pnl": realized_pnl,
        "total_fees_gas": total_fees_gas,
        "trade_count": len(trades),
    }


def _compute_portfolio_raw(user_id: str = "default") -> dict:
    conn = get_conn()
    try:
        return _compute_portfolio_from_conn(conn, user_id=user_id)
    finally:
        conn.close()


def tool_get_portfolio_metrics(user_id: str = "default") -> dict:
    raw = _compute_portfolio_raw(user_id=user_id)
    return {
        "user_id": user_id,
        "cash_usd": round(raw["cash_exact"], 2),
        "position_base_sol": round(raw["pos_base_exact"], 6),
        "current_spot_price": round(raw["spot"], 4),
        "total_equity_usd": round(raw["equity"], 2),
        "net_profit_usd": round(raw["net_profit"], 2),
        "realized_pnl_usd": round(raw["realized_pnl"], 2),
        "total_fees_and_gas_usd": round(raw["total_fees_gas"], 4),
        "paper_trade_count": raw["trade_count"],
    }


async def get_live_market_state(use_cache_if_fresh: bool = False, user_id: str = "default") -> dict:
    global _last_snapshot_cache
    snap: dict | None = None
    now_ts = int(time.time())

    if use_cache_if_fresh and _last_snapshot_cache is not None:
        if (now_ts - int(_last_snapshot_cache["timestamp"])) <= 30:
            snap = dict(_last_snapshot_cache)

    if snap is None:
        snap = await fetch_dexscreener_snapshot()
        _last_snapshot_cache = dict(snap)

    raw_portfolio = _compute_portfolio_raw(user_id=user_id)
    allowed, reason = evaluate_risk_gate(
        "BUY",
        settings.TRADE_SIZE_USD,
        snap["liquidity_usd"],
        snap["reserve_quote"],
        raw_portfolio["daily_pnl_pct"],
    )
    est_buy = simulate_amm_buy(settings.TRADE_SIZE_USD, snap["reserve_base"], snap["reserve_quote"])
    return {
        **snap,
        "trade_size_usd": settings.TRADE_SIZE_USD,
        "risk_gate_approved": allowed,
        "risk_gate_reason": reason,
        "estimated_buy": est_buy,
    }


async def tool_get_live_dexscreener_state(user_id: str = "default") -> dict:
    return await get_live_market_state(use_cache_if_fresh=False, user_id=user_id)


def tool_run_strategy_backtest(
    ema_fast: int = 12,
    ema_slow: int = 26,
    rsi_period: int = 14,
    rsi_buy_threshold: float = 55.0,
    stop_loss_pct: float = 0.03,
) -> dict:
    params = StrategyParams(
        ema_fast=ema_fast,
        ema_slow=ema_slow,
        rsi_period=rsi_period,
        rsi_buy_threshold=rsi_buy_threshold,
        stop_loss_pct=stop_loss_pct,
    )
    res = run_backtest(params)
    summary = {k: v for k, v in res.items() if k not in ("equity_curve", "trades")}
    summary["recent_trades"] = res["trades"][-5:]
    return summary


async def tool_step_paper_trader(
    force_signal: str | None = None,
    user_id: str = "default",
    idempotency_key: str | None = None,
) -> dict:
    global _last_snapshot_cache
    snap = await fetch_dexscreener_snapshot()
    _last_snapshot_cache = dict(snap)

    try:
        ensure_fresh_candles()
    except StaleMarketDataError:
        await backfill_historical_ohlcv(target_candles=2000)
        try:
            ensure_fresh_candles()
        except StaleMarketDataError as stale_exc:
            return {
                "action": "REJECTED",
                "reason": str(stale_exc),
                "snapshot": snap,
            }

    candles_df = load_candles_df(120)
    default_params = StrategyParams()

    # Atomic read-check-write inside BEGIN IMMEDIATE to prevent duplicate concurrent BUYs/SELLs
    with atomic_transaction() as conn:
        if idempotency_key:
            existing = conn.execute(
                "SELECT * FROM simulated_trades WHERE user_id = ? AND idempotency_key = ?",
                (user_id, idempotency_key),
            ).fetchone()
            if existing:
                return {
                    "action": f"IDEMPOTENT_REPLAY_{existing['side']}",
                    "reason": "Duplicate idempotency_key returned existing committed fill.",
                    "trade_id": existing["id"],
                    "spot_price": existing["spot_price"],
                    "effective_price": existing["effective_price"],
                }

        raw_portfolio = _compute_portfolio_from_conn(conn, user_id=user_id)
        pos_base = raw_portfolio["pos_base_exact"]
        cash = raw_portfolio["cash_exact"]
        signal = "HOLD"
        stop_triggered = False

        if force_signal in ("BUY", "SELL"):
            signal = force_signal
        else:
            if pos_base > POSITION_EPS and raw_portfolio["open_entry_eff_price"] > 0:
                if snap["price_usd"] <= raw_portfolio["open_entry_eff_price"] * (1.0 - default_params.stop_loss_pct):
                    signal = "SELL"
                    stop_triggered = True

            if not stop_triggered and len(candles_df) >= 50:
                ind = compute_indicators(candles_df, default_params)
                signal = str(ind.iloc[-1]["exec_signal"])

        if signal == "BUY":
            if pos_base > POSITION_EPS:
                return {
                    "action": "REJECTED",
                    "reason": "BLOCKED: Single-position invariant active; close open SOL position first.",
                    "snapshot": snap,
                }

            required_cash = settings.TRADE_SIZE_USD + settings.ESTIMATED_GAS_USD
            if cash < required_cash:
                return {
                    "action": "REJECTED",
                    "reason": f"BLOCKED: Paper cash ${cash:.2f} < required ${required_cash:.2f}.",
                    "snapshot": snap,
                }

            allowed, reason = evaluate_risk_gate(
                "BUY",
                settings.TRADE_SIZE_USD,
                snap["liquidity_usd"],
                snap["reserve_quote"],
                raw_portfolio["daily_pnl_pct"],
            )
            if not allowed:
                return {"action": "REJECTED", "reason": reason, "snapshot": snap}

            fill = simulate_amm_buy(settings.TRADE_SIZE_USD, snap["reserve_base"], snap["reserve_quote"])
            conn.execute(
                """
                INSERT INTO simulated_trades
                (user_id, idempotency_key, mode, timestamp, side, spot_price, effective_price, amount_quote, amount_base, fee_usd, slippage_pct, gas_usd, pnl_net)
                VALUES (?, ?, 'PAPER', ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, 0.0)
                """,
                (
                    user_id,
                    idempotency_key,
                    snap["timestamp"],
                    fill["spot_price"],
                    fill["effective_price"],
                    fill["amount_quote"],
                    fill["amount_base"],
                    fill["fee_usd"],
                    fill["slippage_pct"],
                    fill["gas_usd"],
                ),
            )
            return {"action": "EXECUTED_BUY", "reason": reason, "fill": fill}

        if signal == "SELL":
            if pos_base <= POSITION_EPS:
                return {
                    "action": "REJECTED",
                    "reason": "BLOCKED: No open SOL position to sell.",
                    "snapshot": snap,
                }

            fill = simulate_amm_sell(pos_base, snap["reserve_base"], snap["reserve_quote"])
            entry_cost = raw_portfolio["open_entry_cost"] or settings.TRADE_SIZE_USD
            pnl_net = round((fill["amount_quote"] - fill["gas_usd"]) - entry_cost, 4)

            conn.execute(
                """
                INSERT INTO simulated_trades
                (user_id, idempotency_key, mode, timestamp, side, spot_price, effective_price, amount_quote, amount_base, fee_usd, slippage_pct, gas_usd, pnl_net)
                VALUES (?, ?, 'PAPER', ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    idempotency_key,
                    snap["timestamp"],
                    fill["spot_price"],
                    fill["effective_price"],
                    fill["amount_quote"],
                    pos_base,
                    fill["fee_usd"],
                    fill["slippage_pct"],
                    fill["gas_usd"],
                    pnl_net,
                ),
            )
            reason = "Triggered by stop-loss protection." if stop_triggered else "Strategy/manual exit executed."
            return {"action": "EXECUTED_SELL", "reason": reason, "pnl_net": pnl_net, "fill": fill}

    return {
        "action": "NO_OP",
        "evaluated_signal": signal,
        "candle_count": len(candles_df),
        "spot_price": snap["price_usd"],
        "liquidity_usd": snap["liquidity_usd"],
    }


TOOLS_SCHEMA = [
    {
        "type": "function",
        "function": {
            "name": "get_live_dexscreener_state",
            "description": "Fetch live spot price, pool reserves, 24h volume, AMM slippage estimate, and Risk Gate status from DexScreener.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "run_strategy_backtest",
            "description": "Run a deterministic historical backtest with 1-bar execution delay and return net profit after fees/gas, max drawdown, win rate, and recent trades.",
            "parameters": {
                "type": "object",
                "properties": {
                    "ema_fast": {"type": "integer", "default": 12},
                    "ema_slow": {"type": "integer", "default": 26},
                    "rsi_period": {"type": "integer", "default": 14},
                    "rsi_buy_threshold": {"type": "number", "default": 55.0},
                    "stop_loss_pct": {"type": "number", "default": 0.03},
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "step_paper_trader",
            "description": "Evaluate live DexScreener price tick and 15m strategy signal to execute a simulated AMM paper swap if triggered and approved by Risk Gate.",
            "parameters": {
                "type": "object",
                "properties": {
                    "force_signal": {
                        "type": "string",
                        "enum": ["BUY", "SELL"],
                        "description": "Optional manual override during live demo to test BUY/SELL AMM math and Risk Gate.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_portfolio_metrics",
            "description": "Get live paper-trading cash balance, open SOL position, net profit after fees/gas, and trade count.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]


async def _chat_with_openrouter_routing(
    client: AsyncOpenAI, messages: list[dict], require_tool: bool
):
    models = settings.get_llm_models()
    primary_model = models[0]
    tool_choice = "required" if require_tool else "auto"

    for attempt in range(2):
        try:
            return await client.chat.completions.create(
                model=primary_model,
                messages=messages,
                tools=TOOLS_SCHEMA,
                tool_choice=tool_choice,
                extra_body={"models": models},
            )
        except RateLimitError:
            if attempt == 0:
                await asyncio.sleep(0.75 + random.uniform(0.0, 0.5))
                continue
            raise
        except APIError as exc:
            status = getattr(exc, "status_code", None)
            if status in (500, 502, 503, 504) and attempt == 0:
                await asyncio.sleep(0.75 + random.uniform(0.0, 0.5))
                continue
            raise


async def run_agent_chat(user_message: str, user_id: str = "default") -> dict:
    if not settings.LLM_API_KEY:
        raise ValueError("LLM_API_KEY is missing in backend/.env")

    client = AsyncOpenAI(
        api_key=settings.LLM_API_KEY,
        base_url=settings.LLM_BASE_URL,
        timeout=settings.LLM_TIMEOUT_SEC,
        max_retries=0,
    )
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]
    executed_logs: list[dict] = []

    try:
        for turn in range(4):
            response = await _chat_with_openrouter_routing(
                client, messages, require_tool=(turn == 0)
            )
            msg = response.choices[0].message

            assistant_msg: dict = {
                "role": "assistant",
                "content": msg.content or "",
            }
            if msg.tool_calls:
                assistant_msg["tool_calls"] = [
                    {
                        "id": tc.id,
                        "type": "function",
                        "function": {
                            "name": tc.function.name,
                            "arguments": tc.function.arguments or "{}",
                        },
                    }
                    for tc in msg.tool_calls
                ]
            messages.append(assistant_msg)

            if not msg.tool_calls:
                return {"reply": msg.content or "", "tool_logs": executed_logs}

            for tc in msg.tool_calls:
                fn_name = tc.function.name
                args: dict = {}
                try:
                    parsed = json.loads(tc.function.arguments or "{}")
                    if not isinstance(parsed, dict):
                        raise ValueError("Tool arguments must be a JSON object.")
                    args = parsed

                    if fn_name == "get_live_dexscreener_state":
                        result = await tool_get_live_dexscreener_state(user_id=user_id)
                    elif fn_name == "run_strategy_backtest":
                        result = await asyncio.to_thread(tool_run_strategy_backtest, **args)
                    elif fn_name == "step_paper_trader":
                        result = await tool_step_paper_trader(user_id=user_id, **args)
                    elif fn_name == "get_portfolio_metrics":
                        result = tool_get_portfolio_metrics(user_id=user_id)
                    else:
                        result = {"error": f"Unknown tool {fn_name}"}
                except Exception as exc:
                    result = {"error": f"{type(exc).__name__}: {exc}"}

                log_entry = _log_tool(fn_name, args, result, user_id=user_id)
                executed_logs.append(log_entry)

                messages.append({
                    "role": "tool",
                    "tool_call_id": tc.id,
                    "content": json.dumps(result),
                })
    except APITimeoutError:
        return {
            "reply": "Agent request timed out after 20s before completing all tool synthesis steps.",
            "error_code": "LLM_TIMEOUT",
            "tool_logs": executed_logs,
        }

    return {
        "reply": "Agent reached the maximum 4-turn tool execution limit before finalizing a summary.",
        "error_code": "MAX_TOOL_TURNS_EXCEEDED",
        "tool_logs": executed_logs,
    }