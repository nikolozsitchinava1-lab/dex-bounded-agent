"use client";

import React from "react";

export interface EquityPoint {
  timestamp: number;
  close: number;
  equity: number;
  drawdown_pct: number;
}

export interface TradeMarker {
  timestamp: number;
  side: string;
  spot_price: number;
  effective_price: number;
  pnl_net: number;
}

export interface LiveTick {
  timestamp: number;
  price_usd: number;
  liquidity_usd: number;
}

function formatTime(ts: number): string {
  const d = new Date(ts * 1000);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric" }) +
    " " +
    d.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
}

export function BacktestCharts({
  data,
  trades,
}: {
  data: EquityPoint[];
  trades: TradeMarker[];
}) {
  if (!data || data.length < 2) {
    return (
      <div className="h-64 flex items-center justify-center border border-zinc-800 rounded-lg bg-zinc-950 text-zinc-500 text-sm">
        Run a backtest to render price, trade markers, and equity curves.
      </div>
    );
  }

  const width = 800;
  const priceHeight = 200;
  const equityHeight = 140;
  const padX = 48;
  const padY = 18;

  const closes = data.map((d) => d.close);
  const minPrice = Math.min(...closes);
  const maxPrice = Math.max(...closes);
  const priceRange = maxPrice - minPrice || 1;

  const equities = data.map((d) => d.equity);
  const minEq = Math.min(...equities);
  const maxEq = Math.max(...equities);
  const eqRange = maxEq - minEq || 1;

  const getX = (idx: number) =>
    padX + (idx / (data.length - 1)) * (width - padX * 2);

  const getPriceY = (val: number) =>
    padY + (1 - (val - minPrice) / priceRange) * (priceHeight - padY * 2);

  const getEqY = (val: number) =>
    padY + (1 - (val - minEq) / eqRange) * (equityHeight - padY * 2);

  const pricePath = data
    .map((d, i) => `${i === 0 ? "M" : "L"} ${getX(i).toFixed(1)} ${getPriceY(d.close).toFixed(1)}`)
    .join(" ");

  const eqPath = data
    .map((d, i) => `${i === 0 ? "M" : "L"} ${getX(i).toFixed(1)} ${getEqY(d.equity).toFixed(1)}`)
    .join(" ");

  const startTs = data[0].timestamp;
  const endTs = data[data.length - 1].timestamp;
  const tsSpan = endTs - startTs || 1;

  return (
    <div className="space-y-4">
      {/* Price + Trade Execution Markers */}
      <div className="border border-zinc-800 rounded-lg bg-zinc-950 p-3">
        <div className="flex items-center justify-between text-xs text-zinc-400 mb-2">
          <span className="font-medium text-zinc-200">
            SOL/USDC Historical Price &amp; 1-Bar Delayed Executions
          </span>
          <div className="flex items-center gap-4">
            <span className="flex items-center gap-1.5">
              <span className="inline-block w-2.5 h-2.5 bg-emerald-400 rotate-45" />
              BUY
            </span>
            <span className="flex items-center gap-1.5">
              <span className="inline-block w-2.5 h-2.5 bg-rose-500 rotate-45" />
              SELL / STOP
            </span>
          </div>
        </div>

        <svg viewBox={`0 0 ${width} ${priceHeight}`} className="w-full h-48 overflow-visible">
          {/* Grid lines */}
          {[0, 0.5, 1].map((t, i) => {
            const y = padY + t * (priceHeight - padY * 2);
            const labelVal = maxPrice - t * priceRange;
            return (
              <g key={i}>
                <line
                  x1={padX}
                  y1={y}
                  x2={width - padX}
                  y2={y}
                  stroke="#27272a"
                  strokeDasharray="3 3"
                />
                <text x={4} y={y + 4} fill="#71717a" fontSize="10" fontFamily="monospace">
                  ${labelVal.toFixed(2)}
                </text>
              </g>
            );
          })}

          <path d={pricePath} fill="none" stroke="#e4e4e7" strokeWidth="1.75" />

          {trades.map((tr, idx) => {
            if (tr.timestamp < startTs || tr.timestamp > endTs) return null;
            const ratio = (tr.timestamp - startTs) / tsSpan;
            const cx = padX + ratio * (width - padX * 2);
            const cy = getPriceY(Math.min(Math.max(tr.spot_price, minPrice), maxPrice));
            const isBuy = tr.side === "BUY";
            return (
              <g key={idx}>
                <polygon
                  points={
                    isBuy
                      ? `${cx},${cy - 6} ${cx - 5},${cy + 4} ${cx + 5},${cy + 4}`
                      : `${cx},${cy + 6} ${cx - 5},${cy - 4} ${cx + 5},${cy - 4}`
                  }
                  fill={isBuy ? "#34d399" : "#f43f5e"}
                />
              </g>
            );
          })}
        </svg>
        <div className="flex justify-between text-[11px] font-mono text-zinc-500 mt-1 px-10">
          <span>{formatTime(startTs)}</span>
          <span>{formatTime(endTs)}</span>
        </div>
      </div>

      {/* Mark-to-Market Equity Curve */}
      <div className="border border-zinc-800 rounded-lg bg-zinc-950 p-3">
        <div className="flex items-center justify-between text-xs text-zinc-400 mb-2">
          <span className="font-medium text-zinc-200">
            Mark-to-Market Portfolio Equity (Net of LP Fees, Slippage &amp; Gas)
          </span>
          <span className="font-mono text-zinc-300">
            Range: ${minEq.toFixed(2)} – ${maxEq.toFixed(2)}
          </span>
        </div>
        <svg viewBox={`0 0 ${width} ${equityHeight}`} className="w-full h-36 overflow-visible">
          {[0, 0.5, 1].map((t, i) => {
            const y = padY + t * (equityHeight - padY * 2);
            const labelVal = maxEq - t * eqRange;
            return (
              <g key={i}>
                <line
                  x1={padX}
                  y1={y}
                  x2={width - padX}
                  y2={y}
                  stroke="#27272a"
                  strokeDasharray="3 3"
                />
                <text x={4} y={y + 4} fill="#71717a" fontSize="10" fontFamily="monospace">
                  ${labelVal.toFixed(0)}
                </text>
              </g>
            );
          })}
          <path d={eqPath} fill="none" stroke="#38bdf8" strokeWidth="2" />
        </svg>
      </div>
    </div>
  );
}

export function LiveTickChart({ ticks }: { ticks: LiveTick[] }) {
  if (!ticks || ticks.length < 2) {
    return (
      <div className="h-40 flex items-center justify-center border border-zinc-800 rounded-lg bg-zinc-950 text-zinc-500 text-xs">
        Collecting live DexScreener ticks (updates every 15s)...
      </div>
    );
  }

  const width = 760;
  const height = 140;
  const padX = 52;
  const padY = 16;

  const prices = ticks.map((t) => t.price_usd);
  const minP = Math.min(...prices);
  const maxP = Math.max(...prices);
  const span = maxP - minP || 0.01;

  const getX = (i: number) => padX + (i / (ticks.length - 1)) * (width - padX * 2);
  const getY = (p: number) => padY + (1 - (p - minP) / span) * (height - padY * 2);

  const path = ticks
    .map((t, i) => `${i === 0 ? "M" : "L"} ${getX(i).toFixed(1)} ${getY(t.price_usd).toFixed(1)}`)
    .join(" ");

  return (
    <div className="border border-zinc-800 rounded-lg bg-zinc-950 p-3">
      <div className="flex justify-between items-center text-xs text-zinc-400 mb-2">
        <span className="font-medium text-zinc-200">Live DexScreener Spot Feed (15s Interval)</span>
        <span className="font-mono text-emerald-400">
          Latest: ${ticks[ticks.length - 1].price_usd.toFixed(4)}
        </span>
      </div>
      <svg viewBox={`0 0 ${width} ${height}`} className="w-full h-36 overflow-visible">
        {[0, 1].map((t, i) => {
          const y = padY + t * (height - padY * 2);
          const val = maxP - t * span;
          return (
            <g key={i}>
              <line x1={padX} y1={y} x2={width - padX} y2={y} stroke="#27272a" strokeDasharray="3 3" />
              <text x={4} y={y + 4} fill="#71717a" fontSize="10" fontFamily="monospace">
                ${val.toFixed(3)}
              </text>
            </g>
          );
        })}
        <path d={path} fill="none" stroke="#34d399" strokeWidth="2" />
        <circle
          cx={getX(ticks.length - 1)}
          cy={getY(ticks[ticks.length - 1].price_usd)}
          r="3.5"
          fill="#34d399"
        />
      </svg>
    </div>
  );
}