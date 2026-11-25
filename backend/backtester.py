import pandas as pd
from config import settings
from database import get_conn
from strategy import StrategyParams, compute_indicators


def load_candles_df(limit: int = 2000) -> pd.DataFrame:
    conn = get_conn()
    try:
        df = pd.read_sql_query(
            """
            SELECT timestamp, open, high, low, close, volume
            FROM historical_candles
            WHERE pair_address = ? AND timeframe = '15m'
            ORDER BY timestamp DESC
            LIMIT ?
            """,
            conn,
            params=(settings.PAIR_ADDRESS, limit),
        )
    finally:
        conn.close()

    if df.empty:
        return df
    return df.sort_values("timestamp").reset_index(drop=True)


def _downsample_equity_curve(series: list[dict], max_points: int = 500) -> list[dict]:
    n = len(series)
    if n <= max_points:
        return series
    bucket_size = max(1, n // (max_points // 2))
    out: list[dict] = []
    for start in range(0, n, bucket_size):
        chunk = series[start : start + bucket_size]
        if not chunk:
            continue
        hi = max(chunk, key=lambda p: p["equity"])
        lo = min(chunk, key=lambda p: p["equity"])
        if hi["timestamp"] <= lo["timestamp"]:
            out.append(hi)
            if lo["timestamp"] != hi["timestamp"]:
                out.append(lo)
        else:
            out.append(lo)
            out.append(hi)
    if out[-1]["timestamp"] != series[-1]["timestamp"]:
        out.append(series[-1])
    return out


def run_backtest(params: StrategyParams, df_override: pd.DataFrame | None = None) -> dict:
    df = df_override if df_override is not None else load_candles_df(2000)
    if df.empty or len(df) < 50:
        raise ValueError("Insufficient historical candles in SQLite. Run backfill first.")

    df = compute_indicators(df, params)

    cash = settings.INITIAL_CAPITAL_USD
    position_base = 0.0
    entry_price = 0.0
    entry_cost_usd = 0.0
    total_fees_gas = 0.0
    trades = []
    equity_series = []
    peak_equity = cash
    max_drawdown = 0.0

    cost_rate = settings.LP_FEE_RATE + settings.BACKTEST_SLIPPAGE_RATE

    for row in df.itertuples():
        # 1. Execute One-Bar Delayed Signal at Open (only if position state matches)
        if row.exec_signal == "BUY" and position_base == 0.0 and cash >= settings.TRADE_SIZE_USD:
            spend = settings.TRADE_SIZE_USD
            eff_price = row.open * (1.0 + cost_rate)
            bought_base = (spend - settings.ESTIMATED_GAS_USD) / eff_price
            fee_usd = spend * settings.LP_FEE_RATE
            cash -= spend
            position_base = bought_base
            entry_price = eff_price
            entry_cost_usd = spend
            total_fees_gas += fee_usd + settings.ESTIMATED_GAS_USD

            trades.append({
                "timestamp": int(row.timestamp),
                "side": "BUY",
                "spot_price": round(row.open, 4),
                "effective_price": round(eff_price, 4),
                "amount_quote": round(spend, 2),
                "amount_base": round(bought_base, 4),
                "fee_usd": round(fee_usd, 4),
                "gas_usd": settings.ESTIMATED_GAS_USD,
                "pnl_net": 0.0,
            })

        elif row.exec_signal == "SELL" and position_base > 0.0:
            eff_price = row.open * (1.0 - cost_rate)
            proceeds = (position_base * eff_price) - settings.ESTIMATED_GAS_USD
            fee_usd = position_base * row.open * settings.LP_FEE_RATE
            pnl_net = proceeds - entry_cost_usd
            cash += proceeds
            total_fees_gas += fee_usd + settings.ESTIMATED_GAS_USD

            trades.append({
                "timestamp": int(row.timestamp),
                "side": "SELL",
                "spot_price": round(row.open, 4),
                "effective_price": round(eff_price, 4),
                "amount_quote": round(proceeds, 2),
                "amount_base": round(position_base, 4),
                "fee_usd": round(fee_usd, 4),
                "gas_usd": settings.ESTIMATED_GAS_USD,
                "pnl_net": round(pnl_net, 2),
            })
            position_base = 0.0
            entry_price = 0.0

        # 2. Intra-bar Stop-Loss check (runs even if entered at open, respects gap-down open)
        if position_base > 0.0:
            stop_trigger = entry_price * (1.0 - params.stop_loss_pct)
            if row.low <= stop_trigger:
                stop_spot = min(row.open, stop_trigger)
                eff_price = stop_spot * (1.0 - cost_rate)
                proceeds = (position_base * eff_price) - settings.ESTIMATED_GAS_USD
                fee_usd = position_base * stop_spot * settings.LP_FEE_RATE
                pnl_net = proceeds - entry_cost_usd
                cash += proceeds
                total_fees_gas += fee_usd + settings.ESTIMATED_GAS_USD

                trades.append({
                    "timestamp": int(row.timestamp),
                    "side": "SELL (STOP)",
                    "spot_price": round(stop_spot, 4),
                    "effective_price": round(eff_price, 4),
                    "amount_quote": round(proceeds, 2),
                    "amount_base": round(position_base, 4),
                    "fee_usd": round(fee_usd, 4),
                    "gas_usd": settings.ESTIMATED_GAS_USD,
                    "pnl_net": round(pnl_net, 2),
                })
                position_base = 0.0
                entry_price = 0.0

        equity = cash + (position_base * row.close)
        peak_equity = max(peak_equity, equity)
        dd = (equity - peak_equity) / peak_equity if peak_equity > 0 else 0.0
        max_drawdown = min(max_drawdown, dd)

        equity_series.append({
            "timestamp": int(row.timestamp),
            "close": round(row.close, 4),
            "equity": round(equity, 2),
            "drawdown_pct": round(dd * 100.0, 3),
        })

    final_equity = equity_series[-1]["equity"]
    net_profit = final_equity - settings.INITIAL_CAPITAL_USD
    closed_trades = [t for t in trades if t["side"].startswith("SELL")]
    wins = [t for t in closed_trades if t["pnl_net"] > 0]
    losses = [t for t in closed_trades if t["pnl_net"] <= 0]

    gross_profit = sum(t["pnl_net"] for t in wins)
    gross_loss = abs(sum(t["pnl_net"] for t in losses))
    profit_factor = round(gross_profit / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_profit > 0 else 0.0)

    return {
        "params": params.model_dump(),
        "candle_count": len(df),
        "initial_capital_usd": settings.INITIAL_CAPITAL_USD,
        "final_equity_usd": round(final_equity, 2),
        "net_profit_usd": round(net_profit, 2),
        "net_return_pct": round((net_profit / settings.INITIAL_CAPITAL_USD) * 100.0, 2),
        "total_fees_and_gas_usd": round(total_fees_gas, 2),
        "max_drawdown_pct": round(max_drawdown * 100.0, 2),
        "win_rate_pct": round((len(wins) / len(closed_trades)) * 100.0, 1) if closed_trades else 0.0,
        "profit_factor": profit_factor,
        "trade_count": len(trades),
        "trades": trades[-250:],
        "equity_curve": _downsample_equity_curve(equity_series),
    }


def run_walk_forward(params: StrategyParams) -> dict:
    df = load_candles_df(2000)
    n = len(df)
    if n < 250:
        raise ValueError("Insufficient historical candles for 5-window walk-forward validation (need >= 250).")

    window_size = n // 5
    if int(window_size * 0.25) < 50:
        raise ValueError("Each walk-forward OOS slice requires at least 50 candles (need >= 1000 total).")

    windows = []
    for i in range(5):
        chunk = df.iloc[i * window_size : (i + 1) * window_size].reset_index(drop=True)
        split = int(len(chunk) * 0.75)  # 3:1 IS to OOS split
        is_res = run_backtest(params, chunk.iloc[:split].reset_index(drop=True))
        oos_res = run_backtest(params, chunk.iloc[split:].reset_index(drop=True))
        windows.append({
            "window": i + 1,
            "is_net_profit_usd": is_res["net_profit_usd"],
            "is_mdd_pct": is_res["max_drawdown_pct"],
            "oos_net_profit_usd": oos_res["net_profit_usd"],
            "oos_mdd_pct": oos_res["max_drawdown_pct"],
        })

    return {"windows": windows}