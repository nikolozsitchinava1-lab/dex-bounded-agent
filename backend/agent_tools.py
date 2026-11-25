import asyncio
import json
import time
import pandas as pd
from openai import AsyncOpenAI, APIError, RateLimitError
from config import settings
from database import get_conn
from data_fetcher import fetch_dexscreener_snapshot
from simulator import simulate_amm_buy, simulate_amm_sell, evaluate_risk_gate
from strategy import StrategyParams, compute_indicators
from backtester import load_candles_df, run_backtest

POSITION_EPS = 1e-6

SYSTEM_PROMPT = """You are a Bounded-Autonomy DEX Trading Orchestrator for the locked Raydium SOL/USDC pool.
RULES:
1. NEVER invent prices, reserves, slippage, or PnL numbers.
2. ALWAYS invoke the provided deterministic Python tools to read live DexScreener data, run backtests, step the paper trader, or check portfolio metrics.
3. Clearly distinguish simulated paper-trading results from live capital execution.
4. Explain returned tool metrics concisely and accurately."""


def _log_tool(tool_name: str, input_data: dict, output_data: dict) -> dict:
    now_ts = int(time.time())
    in_str = json.dumps(input_data)
    out_str = json.dumps(output_data)
    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO agent_audit_log (timestamp, tool_name, input_json, output_json) VALUES (?, ?, ?, ?)",
            (now_ts, tool_name, in_str, out_str),
        )
        conn.commit()
    finally:
        conn.close()
    return {"timestamp": now_ts, "tool_name": tool_name, "input": input_data, "output": output_data}


def _compute_portfolio_raw() -> dict:
    conn = get_conn()
    try:
        trades = conn.execute(
            "SELECT * FROM simulated_trades WHERE mode = 'PAPER' ORDER BY id ASC"
        ).fetchall()
        latest_snap = conn.execute(
            "SELECT * FROM live_snapshots ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()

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


def tool_get_portfolio_metrics() -> dict:
    raw = _compute_portfolio_raw()
    return {
        "cash_usd": round(raw["cash_exact"], 2),
        "position_base_sol": round(raw["pos_base_exact"], 6),
        "current_spot_price": round(raw["spot"], 4),
        "total_equity_usd": round(raw["equity"], 2),
        "net_profit_usd": round(raw["net_profit"], 2),
        "realized_pnl_usd": round(raw["realized_pnl"], 2),
        "total_fees_and_gas_usd": round(raw["total_fees_gas"], 4),
        "paper_trade_count": raw["trade_count"],
    }


async def get_live_market_state(use_cache_if_fresh: bool = False) -> dict:
    snap: dict | None = None
    if use_cache_if_fresh:
        conn = get_conn()
        try:
            row = conn.execute(
                "SELECT * FROM live_snapshots ORDER BY id DESC LIMIT 1"
            ).fetchone()
        finally:
            conn.close()
        if row and (int(time.time()) - int(row["timestamp"])) <= 30 and float(row["reserve_base"]) > 0 and float(row["reserve_quote"]) > 0:
            snap = {
                "pair_address": row["pair_address"],
                "timestamp": int(row["timestamp"]),
                "price_usd": float(row["price_usd"]),
                "reserve_base": float(row["reserve_base"]),
                "reserve_quote": float(row["reserve_quote"]),
                "liquidity_usd": float(row["liquidity_usd"]),
                "volume_24h": 0.0,
                "dex_id": "raydium",
            }

    if snap is None:
        snap = await fetch_dexscreener_snapshot()

    raw_portfolio = _compute_portfolio_raw()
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


async def tool_get_live_dexscreener_state() -> dict:
    return await get_live_market_state(use_cache_if_fresh=False)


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


async def tool_step_paper_trader(force_signal: str | None = None) -> dict:
    snap = await fetch_dexscreener_snapshot()
    raw_portfolio = _compute_portfolio_raw()
    pos_base = raw_portfolio["pos_base_exact"]
    cash = raw_portfolio["cash_exact"]
    default_params = StrategyParams()

    candles_df = load_candles_df(120)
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

    if signal == "BUY" and pos_base <= POSITION_EPS:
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
        conn = get_conn()
        try:
            conn.execute(
                """
                INSERT INTO simulated_trades
                (mode, timestamp, side, spot_price, effective_price, amount_quote, amount_base, fee_usd, slippage_pct, gas_usd, pnl_net)
                VALUES ('PAPER', ?, 'BUY', ?, ?, ?, ?, ?, ?, ?, 0.0)
                """,
                (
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
            conn.commit()
        finally:
            conn.close()
        return {"action": "EXECUTED_BUY", "reason": reason, "fill": fill}

    if signal == "SELL" and pos_base > POSITION_EPS:
        fill = simulate_amm_sell(pos_base, snap["reserve_base"], snap["reserve_quote"])
        entry_cost = raw_portfolio["open_entry_cost"] or settings.TRADE_SIZE_USD
        pnl_net = round((fill["amount_quote"] - fill["gas_usd"]) - entry_cost, 4)

        conn = get_conn()
        try:
            conn.execute(
                """
                INSERT INTO simulated_trades
                (mode, timestamp, side, spot_price, effective_price, amount_quote, amount_base, fee_usd, slippage_pct, gas_usd, pnl_net)
                VALUES ('PAPER', ?, 'SELL', ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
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
            conn.commit()
        finally:
            conn.close()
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


async def _chat_with_fallback(client: AsyncOpenAI, messages: list[dict]):
    last_exc: Exception | None = None
    for model_name in settings.get_llm_models():
        for attempt in range(2):
            try:
                return await client.chat.completions.create(
                    model=model_name,
                    messages=messages,
                    tools=TOOLS_SCHEMA,
                    tool_choice="auto",
                )
            except (RateLimitError, APIError) as exc:
                last_exc = exc
                await asyncio.sleep(1.0 * (attempt + 1))
    raise RuntimeError(f"All configured LLM models failed: {last_exc}")


async def run_agent_chat(user_message: str) -> dict:
    if not settings.LLM_API_KEY:
        raise ValueError("LLM_API_KEY is missing in backend/.env")

    client = AsyncOpenAI(api_key=settings.LLM_API_KEY, base_url=settings.LLM_BASE_URL)
    messages: list[dict] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": user_message},
    ]
    executed_logs: list[dict] = []

    for _ in range(4):
        response = await _chat_with_fallback(client, messages)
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
                    result = await tool_get_live_dexscreener_state()
                elif fn_name == "run_strategy_backtest":
                    result = await asyncio.to_thread(tool_run_strategy_backtest, **args)
                elif fn_name == "step_paper_trader":
                    result = await tool_step_paper_trader(**args)
                elif fn_name == "get_portfolio_metrics":
                    result = tool_get_portfolio_metrics()
                else:
                    result = {"error": f"Unknown tool {fn_name}"}
            except Exception as exc:
                result = {"error": f"{type(exc).__name__}: {exc}"}

            log_entry = _log_tool(fn_name, args, result)
            executed_logs.append(log_entry)

            messages.append({
                "role": "tool",
                "tool_call_id": tc.id,
                "content": json.dumps(result),
            })

    return {"reply": "Completed tool execution steps.", "tool_logs": executed_logs}