"use client";

import React, { useEffect, useState, useCallback } from "react";
import {
  Activity,
  ShieldCheck,
  ShieldAlert,
  Play,
  Send,
  Terminal,
  RefreshCw,
  AlertTriangle,
  ChevronDown,
  ChevronUp,
} from "lucide-react";
import { BacktestCharts, LiveTickChart, EquityPoint, TradeMarker, LiveTick } from "@/components/Charts";

const API_BASE = (process.env.NEXT_PUBLIC_API_URL || "http://127.0.0.1:8000")
  .trim()
  .replace(/\/$/, "");

interface BacktestResult {
  params: {
    ema_fast: number;
    ema_slow: number;
    rsi_period: number;
    rsi_buy_threshold: number;
    stop_loss_pct: number;
  };
  candle_count: number;
  initial_capital_usd: number;
  final_equity_usd: number;
  net_profit_usd: number;
  net_return_pct: number;
  total_fees_and_gas_usd: number;
  max_drawdown_pct: number;
  win_rate_pct: number;
  profit_factor: number;
  trade_count: number;
  trades: TradeMarker[];
  equity_curve: EquityPoint[];
}

interface LivePayload {
  market: {
    pair_address: string;
    timestamp: number;
    price_usd: number;
    reserve_base: number;
    reserve_quote: number;
    liquidity_usd: number;
    volume_24h: number;
    dex_id: string;
    trade_size_usd: number;
    risk_gate_approved: boolean;
    risk_gate_reason: string;
    estimated_buy: {
      spot_price: number;
      effective_price: number;
      amount_quote: number;
      amount_base: number;
      fee_usd: number;
      slippage_pct: number;
      gas_usd: number;
    };
  };
  portfolio: {
    cash_usd: number;
    position_base_sol: number;
    current_spot_price: number;
    total_equity_usd: number;
    net_profit_usd: number;
    realized_pnl_usd: number;
    total_fees_and_gas_usd: number;
    paper_trade_count: number;
  };
  recent_trades: Array<{
    id: number;
    timestamp: number;
    side: string;
    spot_price: number;
    effective_price: number;
    amount_quote: number;
    amount_base: number;
    fee_usd: number;
    slippage_pct: number;
    gas_usd: number;
    pnl_net: number;
  }>;
  recent_ticks: LiveTick[];
}

interface ToolLog {
  timestamp: number;
  tool_name: string;
  input: Record<string, unknown>;
  output: Record<string, unknown>;
}

interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  toolLogs?: ToolLog[];
}

export default function DashboardPage() {
  const [activeTab, setActiveTab] = useState<"backtest" | "live">("backtest");
  const [liveData, setLiveData] = useState<LivePayload | null>(null);
  const [backtest, setBacktest] = useState<BacktestResult | null>(null);
  const [wfWindows, setWfWindows] = useState<Array<Record<string, number>>>([]);
  const [loadingBt, setLoadingBt] = useState(false);
  const [loadingStep, setLoadingStep] = useState(false);
  const [stepBanner, setStepBanner] = useState<string | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  // Rule-of-5 Parameters
  const [emaFast, setEmaFast] = useState(12);
  const [emaSlow, setEmaSlow] = useState(26);
  const [rsiPeriod, setRsiPeriod] = useState(14);
  const [rsiThreshold, setRsiThreshold] = useState(55);
  const [stopLossPct, setStopLossPct] = useState(0.03);

  // AI Agent Chat
  const [messages, setMessages] = useState<ChatMessage[]>([
    {
      role: "assistant",
      content:
        "Bounded-Autonomy Orchestrator ready for Raydium SOL/USDC. Ask me to inspect live DexScreener liquidity, run backtests, or step the paper trader.",
    },
  ]);
  const [chatInput, setChatInput] = useState("");
  const [sendingChat, setSendingChat] = useState(false);
  const [expandedLogIdx, setExpandedLogIdx] = useState<number | null>(null);

  const fetchLive = useCallback(async () => {
    try {
      const res = await fetch(`${API_BASE}/api/live`);
      if (!res.ok) throw new Error(`Live API returned ${res.status}`);
      const data = await res.json();
      setLiveData(data);
      setErrorMsg(null);
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : "Failed to reach FastAPI backend.");
    }
  }, []);

  const executeBacktest = useCallback(async () => {
    setLoadingBt(true);
    setErrorMsg(null);
    const payload = {
      ema_fast: emaFast,
      ema_slow: emaSlow,
      rsi_period: rsiPeriod,
      rsi_buy_threshold: rsiThreshold,
      stop_loss_pct: stopLossPct,
    };

    try {
      const res = await fetch(`${API_BASE}/api/backtest`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Backtest error");
      setBacktest(data);

      // Keep rolling holdout windows synchronized with the active UI parameters
      const qs = new URLSearchParams({
        ema_fast: String(emaFast),
        ema_slow: String(emaSlow),
        rsi_period: String(rsiPeriod),
        rsi_buy_threshold: String(rsiThreshold),
        stop_loss_pct: String(stopLossPct),
      });
      const wfRes = await fetch(`${API_BASE}/api/walk-forward?${qs.toString()}`);
      if (wfRes.ok) {
        const wfData = await wfRes.json();
        setWfWindows(wfData.windows || []);
      }
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : "Backtest request failed");
    } finally {
      setLoadingBt(false);
    }
  }, [emaFast, emaSlow, rsiPeriod, rsiThreshold, stopLossPct]);

  useEffect(() => {
    fetchLive();
    executeBacktest();
    const interval = setInterval(fetchLive, 12000);
    return () => clearInterval(interval);
  }, [fetchLive, executeBacktest]);

  const triggerPaperStep = async (forceSignal: "BUY" | "SELL" | null = null) => {
    setLoadingStep(true);
    setStepBanner(null);
    try {
      const res = await fetch(`${API_BASE}/api/paper-step`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ force_signal: forceSignal }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Paper step failed");
      setStepBanner(
        `${data.action}: ${data.reason || `Signal=${data.evaluated_signal} | Spot=$${data.spot_price}`}`
      );
      await fetchLive();
    } catch (err: unknown) {
      setErrorMsg(err instanceof Error ? err.message : "Paper step error");
    } finally {
      setLoadingStep(false);
    }
  };

  const sendAgentMessage = async (promptText?: string) => {
    const text = (promptText ?? chatInput).trim();
    if (!text || sendingChat) return;

    setMessages((prev) => [...prev, { role: "user", content: text }]);
    if (!promptText) setChatInput("");
    setSendingChat(true);

    try {
      const res = await fetch(`${API_BASE}/api/agent/chat`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ message: text }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data.detail || "Agent call failed");

      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          content: data.reply,
          toolLogs: data.tool_logs || [],
        },
      ]);
      setExpandedLogIdx(messages.length + 1);
      await fetchLive();
    } catch (err: unknown) {
      setMessages((prev) => [
        ...prev,
        {
          role: "assistant",
          content: `Error: ${err instanceof Error ? err.message : "Agent request failed"}`,
        },
      ]);
    } finally {
      setSendingChat(false);
    }
  };

  const estBuy = liveData?.market?.estimated_buy;

  return (
    <div className="min-h-screen bg-black text-zinc-100 font-sans">
      {/* Top Simulation Disclaimer & Header */}
      <header className="border-b border-zinc-800 bg-zinc-950 px-4 py-3">
        <div className="max-w-7xl mx-auto flex flex-col sm:flex-row sm:items-center sm:justify-between gap-2">
          <div className="flex items-center gap-3">
            <Activity className="w-5 h-5 text-emerald-400 shrink-0" />
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-base font-semibold tracking-tight">
                  Bounded-Autonomy DEX Agent
                </h1>
                <span className="text-[11px] font-mono px-2 py-0.5 rounded bg-zinc-900 border border-zinc-700 text-zinc-300">
                  SOL/USDC • Raydium
                </span>
              </div>
              <p className="text-xs text-zinc-400">
                Deterministic x·y=k AMM Engine + Hardcoded Risk Gate + Gemini Tool Orchestrator
              </p>
            </div>
          </div>

          <div className="flex items-center gap-2 text-[11px] text-amber-300 bg-amber-950/40 border border-amber-800/60 px-3 py-1.5 rounded">
            <AlertTriangle className="w-3.5 h-3.5 shrink-0" />
            <span>PAPER SIMULATION ONLY — Historical backtests do not guarantee future returns.</span>
          </div>
        </div>
      </header>

      <main className="max-w-7xl mx-auto p-4 space-y-4">
        {errorMsg && (
          <div className="p-3 rounded-lg bg-rose-950/60 border border-rose-800 text-rose-200 text-xs flex items-center justify-between">
            <span>Backend Connection Notice: {errorMsg}</span>
            <button
              onClick={fetchLive}
              className="px-2 py-1 rounded bg-rose-900 hover:bg-rose-800 text-white font-medium"
            >
              Retry
            </button>
          </div>
        )}

        {/* Top 4 KPI Cards */}
        <div className="grid grid-cols-2 lg:grid-cols-4 gap-3">
          <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
            <div className="text-xs text-zinc-400">Live Spot Price (DexScreener)</div>
            <div className="text-xl font-mono font-semibold mt-1 text-white">
              {liveData ? `$${liveData.market.price_usd.toFixed(4)}` : "—"}
            </div>
            <div className="text-[11px] font-mono text-zinc-500 mt-1">
              24h Vol: {liveData ? `$${(liveData.market.volume_24h / 1e6).toFixed(2)}M` : "—"}
            </div>
          </div>

          <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
            <div className="text-xs text-zinc-400">Pool Liquidity (TVL)</div>
            <div className="text-xl font-mono font-semibold mt-1 text-white">
              {liveData ? `$${(liveData.market.liquidity_usd / 1e6).toFixed(2)}M` : "—"}
            </div>
            <div className="text-[11px] mt-1 flex items-center gap-1">
              {liveData?.market.risk_gate_approved ? (
                <span className="text-emerald-400 flex items-center gap-1">
                  <ShieldCheck className="w-3.5 h-3.5" /> Risk Gate: PASSED
                </span>
              ) : (
                <span className="text-rose-400 flex items-center gap-1">
                  <ShieldAlert className="w-3.5 h-3.5" /> Risk Gate: BLOCKED
                </span>
              )}
            </div>
          </div>

          <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
            <div className="text-xs text-zinc-400">Backtest Net Profit (After Fees/Gas)</div>
            <div
              className={`text-xl font-mono font-semibold mt-1 ${
                (backtest?.net_profit_usd ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"
              }`}
            >
              {backtest
                ? `${backtest.net_profit_usd >= 0 ? "+" : ""}$${backtest.net_profit_usd.toFixed(2)} (${backtest.net_return_pct}%)`
                : "—"}
            </div>
            <div className="text-[11px] font-mono text-zinc-500 mt-1">
              Fees+Gas: {backtest ? `$${backtest.total_fees_and_gas_usd.toFixed(2)}` : "—"}
            </div>
          </div>

          <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
            <div className="text-xs text-zinc-400">Maximum Drawdown (MDD)</div>
            <div className="text-xl font-mono font-semibold mt-1 text-amber-400">
              {backtest ? `${backtest.max_drawdown_pct.toFixed(2)}%` : "—"}
            </div>
            <div className="text-[11px] font-mono text-zinc-500 mt-1">
              Win Rate: {backtest ? `${backtest.win_rate_pct}% (${backtest.trade_count} trades)` : "—"}
            </div>
          </div>
        </div>

        {/* Main 12-Column Split: Left Quant Workbench (8 cols) + Right AI Agent (4 cols) */}
        <div className="grid grid-cols-1 lg:grid-cols-12 gap-4">
          {/* LEFT WORKBENCH */}
          <div className="lg:col-span-8 space-y-4">
            {/* Tab Switcher */}
            <div className="flex items-center justify-between border-b border-zinc-800 pb-2">
              <div className="flex gap-2">
                <button
                  onClick={() => setActiveTab("backtest")}
                  className={`px-3 py-1.5 rounded text-xs font-medium transition ${
                    activeTab === "backtest"
                      ? "bg-zinc-100 text-black"
                      : "bg-zinc-900 text-zinc-400 hover:text-zinc-200"
                  }`}
                >
                  1. Backtest &amp; Rolling Holdout (2,000 Candles)
                </button>
                <button
                  onClick={() => setActiveTab("live")}
                  className={`px-3 py-1.5 rounded text-xs font-medium transition ${
                    activeTab === "live"
                      ? "bg-zinc-100 text-black"
                      : "bg-zinc-900 text-zinc-400 hover:text-zinc-200"
                  }`}
                >
                  2. Live DexScreener Paper Trader
                </button>
              </div>
              <span className="text-[11px] font-mono text-zinc-500 hidden sm:inline">
                Pool: 58oQC...LYQo2
              </span>
            </div>

            {activeTab === "backtest" ? (
              <div className="space-y-4">
                {/* Rule-of-5 Strategy Parameter Controls */}
                <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
                  <div className="flex items-center justify-between mb-3">
                    <span className="text-xs font-medium text-zinc-200">
                      Deterministic Rule-of-5 Parameters (1-Bar Delayed Execution)
                    </span>
                    <button
                      onClick={executeBacktest}
                      disabled={loadingBt}
                      className="flex items-center gap-1.5 px-3 py-1.5 rounded bg-emerald-500 hover:bg-emerald-400 text-black font-semibold text-xs disabled:opacity-50"
                    >
                      <Play className="w-3.5 h-3.5" />
                      {loadingBt ? "Running..." : "Run Backtest"}
                    </button>
                  </div>

                  <div className="grid grid-cols-2 sm:grid-cols-5 gap-2.5 text-xs">
                    <label className="space-y-1">
                      <span className="text-zinc-400 block">EMA Fast</span>
                      <input
                        type="number"
                        value={emaFast}
                        onChange={(e) => setEmaFast(Number(e.target.value))}
                        className="w-full px-2.5 py-1.5 rounded bg-black border border-zinc-700 font-mono text-white"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-zinc-400 block">EMA Slow</span>
                      <input
                        type="number"
                        value={emaSlow}
                        onChange={(e) => setEmaSlow(Number(e.target.value))}
                        className="w-full px-2.5 py-1.5 rounded bg-black border border-zinc-700 font-mono text-white"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-zinc-400 block">RSI Period</span>
                      <input
                        type="number"
                        value={rsiPeriod}
                        onChange={(e) => setRsiPeriod(Number(e.target.value))}
                        className="w-full px-2.5 py-1.5 rounded bg-black border border-zinc-700 font-mono text-white"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-zinc-400 block">RSI Buy &gt;</span>
                      <input
                        type="number"
                        value={rsiThreshold}
                        onChange={(e) => setRsiThreshold(Number(e.target.value))}
                        className="w-full px-2.5 py-1.5 rounded bg-black border border-zinc-700 font-mono text-white"
                      />
                    </label>
                    <label className="space-y-1">
                      <span className="text-zinc-400 block">Stop Loss %</span>
                      <input
                        type="number"
                        step="0.005"
                        value={stopLossPct}
                        onChange={(e) => setStopLossPct(Number(e.target.value))}
                        className="w-full px-2.5 py-1.5 rounded bg-black border border-zinc-700 font-mono text-white"
                      />
                    </label>
                  </div>
                </div>

                <BacktestCharts
                  data={backtest?.equity_curve || []}
                  trades={backtest?.trades || []}
                />

                {/* 3:1 Rolling Holdout Validation Table */}
                {wfWindows.length > 0 && (
                  <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
                    <div className="text-xs font-medium text-zinc-200 mb-2">
                      3:1 Rolling Holdout Validation (Fixed-Parameter Out-of-Sample Slice Check)
                    </div>
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs font-mono text-left">
                        <thead className="text-zinc-400 border-b border-zinc-800">
                          <tr>
                            <th className="py-1.5">Window</th>
                            <th className="py-1.5">In-Sample PnL</th>
                            <th className="py-1.5">IS MDD</th>
                            <th className="py-1.5">Out-of-Sample PnL</th>
                            <th className="py-1.5">OOS MDD</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-zinc-900">
                          {wfWindows.map((w) => (
                            <tr key={w.window}>
                              <td className="py-1.5 text-zinc-300">W{w.window}</td>
                              <td className="py-1.5">${w.is_net_profit_usd}</td>
                              <td className="py-1.5 text-zinc-400">{w.is_mdd_pct}%</td>
                              <td
                                className={`py-1.5 ${
                                  w.oos_net_profit_usd >= 0 ? "text-emerald-400" : "text-rose-400"
                                }`}
                              >
                                ${w.oos_net_profit_usd}
                              </td>
                              <td className="py-1.5 text-zinc-400">{w.oos_mdd_pct}%</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  </div>
                )}
              </div>
            ) : (
              /* TAB 2: LIVE DEXSCREENER PAPER TRADER */
              <div className="space-y-4">
                <LiveTickChart ticks={liveData?.recent_ticks || []} />

                {/* Live AMM Slippage & Risk Gate Inspector */}
                <div className="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950 space-y-2">
                    <div className="text-xs font-medium text-zinc-200">
                      Live Constant-Product (x·y=k) AMM Quote ($
                      {liveData?.market.trade_size_usd ?? 500} Order)
                    </div>
                    {estBuy ? (
                      <div className="text-xs font-mono space-y-1 text-zinc-300">
                        <div className="flex justify-between">
                          <span className="text-zinc-500">Spot Price:</span>
                          <span>${estBuy.spot_price}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-500">Effective Fill Price:</span>
                          <span className="text-amber-300">${estBuy.effective_price}</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-500">AMM Price Impact:</span>
                          <span>{estBuy.slippage_pct}%</span>
                        </div>
                        <div className="flex justify-between">
                          <span className="text-zinc-500">LP Fee (0.25%) + Gas:</span>
                          <span>
                            ${estBuy.fee_usd} + ${estBuy.gas_usd}
                          </span>
                        </div>
                      </div>
                    ) : (
                      <div className="text-xs text-zinc-500">Loading pool reserves...</div>
                    )}
                  </div>

                  <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950 space-y-2.5">
                    <div className="text-xs font-medium text-zinc-200">
                      Paper Portfolio &amp; Live Demo Controls
                    </div>
                    <div className="text-xs font-mono space-y-1 text-zinc-300">
                      <div className="flex justify-between">
                        <span className="text-zinc-500">Paper Cash:</span>
                        <span>${liveData?.portfolio.cash_usd.toFixed(2) ?? "10000.00"}</span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-zinc-500">Open SOL Position:</span>
                        <span>{liveData?.portfolio.position_base_sol ?? 0} SOL</span>
                      </div>
                      <div className="flex justify-between">
                        <span className="text-zinc-500">Live Net PnL:</span>
                        <span className="text-emerald-400">
                          ${liveData?.portfolio.net_profit_usd.toFixed(2) ?? "0.00"}
                        </span>
                      </div>
                    </div>

                    <div className="flex flex-wrap gap-2 pt-1">
                      <button
                        onClick={() => triggerPaperStep(null)}
                        disabled={loadingStep}
                        className="px-2.5 py-1.5 rounded bg-zinc-800 hover:bg-zinc-700 text-xs font-medium flex items-center gap-1"
                      >
                        <RefreshCw className="w-3 h-3" /> Step Strategy
                      </button>
                      <button
                        onClick={() => triggerPaperStep("BUY")}
                        disabled={loadingStep}
                        className="px-2.5 py-1.5 rounded bg-emerald-600 hover:bg-emerald-500 text-white text-xs font-medium"
                      >
                        Demo BUY ($500)
                      </button>
                      <button
                        onClick={() => triggerPaperStep("SELL")}
                        disabled={loadingStep}
                        className="px-2.5 py-1.5 rounded bg-rose-600 hover:bg-rose-500 text-white text-xs font-medium"
                      >
                        Demo SELL
                      </button>
                    </div>
                  </div>
                </div>

                {stepBanner && (
                  <div className="p-2.5 rounded border border-zinc-700 bg-zinc-900 text-xs font-mono text-emerald-300">
                    {stepBanner}
                  </div>
                )}

                {/* Simulated Trades Ledger */}
                <div className="p-3.5 rounded-lg border border-zinc-800 bg-zinc-950">
                  <div className="text-xs font-medium text-zinc-200 mb-2">
                    Live Paper Execution Ledger (SQLite Audit)
                  </div>
                  {liveData?.recent_trades && liveData.recent_trades.length > 0 ? (
                    <div className="overflow-x-auto">
                      <table className="w-full text-xs font-mono text-left">
                        <thead className="text-zinc-400 border-b border-zinc-800">
                          <tr>
                            <th className="py-1.5">Side</th>
                            <th className="py-1.5">Spot</th>
                            <th className="py-1.5">Effective</th>
                            <th className="py-1.5">Slippage</th>
                            <th className="py-1.5">Net PnL</th>
                          </tr>
                        </thead>
                        <tbody className="divide-y divide-zinc-900">
                          {liveData.recent_trades.map((t) => (
                            <tr key={t.id}>
                              <td
                                className={`py-1.5 font-semibold ${
                                  t.side === "BUY" ? "text-emerald-400" : "text-rose-400"
                                }`}
                              >
                                {t.side}
                              </td>
                              <td className="py-1.5">${t.spot_price}</td>
                              <td className="py-1.5">${t.effective_price}</td>
                              <td className="py-1.5">{t.slippage_pct}%</td>
                              <td className="py-1.5">${t.pnl_net}</td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <div className="text-xs text-zinc-500">
                      No paper trades yet. Click &ldquo;Demo BUY ($500)&rdquo; or ask the AI Agent to execute a paper cycle.
                    </div>
                  )}
                </div>
              </div>
            )}
          </div>

          {/* RIGHT AI AGENT ORCHESTRATOR */}
          <div className="lg:col-span-4 flex flex-col border border-zinc-800 rounded-lg bg-zinc-950 h-[620px]">
            <div className="p-3 border-b border-zinc-800 flex items-center justify-between">
              <div className="flex items-center gap-2">
                <Terminal className="w-4 h-4 text-sky-400" />
                <span className="text-xs font-semibold text-zinc-100">
                  AI Agent Orchestrator
                </span>
              </div>
              <span className="text-[10px] font-mono px-1.5 py-0.5 rounded bg-sky-950 text-sky-300 border border-sky-800">
                Tool-Verified
              </span>
            </div>

            {/* One-Click Demo Prompt Chips */}
            <div className="p-2 border-b border-zinc-900 flex flex-wrap gap-1.5">
              {[
                "Check live DexScreener liquidity",
                "Backtest with 2% stop-loss",
                "Run a live paper trade step",
              ].map((preset) => (
                <button
                  key={preset}
                  onClick={() => sendAgentMessage(preset)}
                  disabled={sendingChat}
                  className="text-[11px] px-2 py-1 rounded bg-zinc-900 hover:bg-zinc-800 text-zinc-300 border border-zinc-800 transition"
                >
                  {preset}
                </button>
              ))}
            </div>

            {/* Chat Feed */}
            <div className="flex-1 overflow-y-auto p-3 space-y-3 text-xs">
              {messages.map((m, idx) => (
                <div
                  key={idx}
                  className={`p-2.5 rounded-lg ${
                    m.role === "user"
                      ? "bg-zinc-800 text-white ml-6"
                      : "bg-zinc-900/90 border border-zinc-800 text-zinc-200 mr-2"
                  }`}
                >
                  <div className="whitespace-pre-wrap leading-relaxed">{m.content}</div>

                  {m.toolLogs && m.toolLogs.length > 0 && (
                    <div className="mt-2 pt-2 border-t border-zinc-800">
                      <button
                        onClick={() =>
                          setExpandedLogIdx(expandedLogIdx === idx ? null : idx)
                        }
                        className="flex items-center justify-between w-full text-[11px] font-mono text-sky-400 hover:text-sky-300"
                      >
                        <span>
                          Audit Trail ({m.toolLogs.length} tool call
                          {m.toolLogs.length > 1 ? "s" : ""})
                        </span>
                        {expandedLogIdx === idx ? (
                          <ChevronUp className="w-3.5 h-3.5" />
                        ) : (
                          <ChevronDown className="w-3.5 h-3.5" />
                        )}
                      </button>

                      {expandedLogIdx === idx && (
                        <pre className="mt-1.5 p-2 rounded bg-black border border-zinc-800 text-[10px] font-mono text-emerald-300 overflow-x-auto max-h-48">
                          {JSON.stringify(m.toolLogs, null, 2)}
                        </pre>
                      )}
                    </div>
                  )}
                </div>
              ))}
              {sendingChat && (
                <div className="text-xs font-mono text-zinc-400 animate-pulse">
                  Agent invoking deterministic Python tools...
                </div>
              )}
            </div>

            {/* Chat Input */}
            <form
              onSubmit={(e) => {
                e.preventDefault();
                sendAgentMessage();
              }}
              className="p-2.5 border-t border-zinc-800 flex gap-2"
            >
              <input
                type="text"
                value={chatInput}
                onChange={(e) => setChatInput(e.target.value)}
                placeholder="Ask agent to test strategy or check pool..."
                className="flex-1 px-3 py-1.5 rounded bg-black border border-zinc-700 text-xs text-white focus:outline-none focus:border-sky-500"
              />
              <button
                type="submit"
                disabled={sendingChat}
                className="px-3 py-1.5 rounded bg-sky-500 hover:bg-sky-400 text-black font-semibold text-xs disabled:opacity-50"
              >
                <Send className="w-3.5 h-3.5" />
              </button>
            </form>
          </div>
        </div>
      </main>
    </div>
  );
}