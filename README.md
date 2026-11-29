[github_repository_readme.md](https://github.com/user-attachments/files/35565798/github_repository_readme.md)
# Bounded-Autonomy DEX Agent (`SOL/USDC`)

**Decoupling probabilistic LLM orchestration from deterministic DeFi execution.**

Bounded-Autonomy DEX Agent is a full-stack quantitative research and paper-trading workbench for Solana's Raydium `SOL/USDC` liquidity pool (`58oQChx4yWmvKdwLLZzBi4ChoCc2fqCUWBkwMihLYQo2`). Instead of allowing an LLM to calculate prices, estimate slippage, or bypass risk rules via prompt drift, the model acts strictly as a tool-calling orchestrator (`tool_choice="required"`) bound by hardcoded Python circuit breakers, a constant-product ($x \cdot y = k$) AMM simulator, and an atomic SQLite audit ledger.

> **Disclaimer:** Paper simulation and quantitative research only. This repository does not hold private keys or execute live on-chain transactions.

---

## Core Architecture

```mermaid
flowchart LR
    U[Next.js Dashboard] --> LLM[Gemini Orchestrator<br/>tool_choice=required]
    LLM -->|Structured Tool Call| GATE{Hardcoded Python<br/>Risk Gate}
    GATE -->|TVL < $25k / Impact > 1%<br/>Loss >= 5% / Age > 20m| REJ[BLOCKED + Audit Log]
    GATE -->|Approved| AMM[Deterministic x·y=k<br/>AMM Simulator]
    AMM --> DB[(SQLite Atomic Ledger<br/>BEGIN IMMEDIATE)]
    DB -->|Verified JSON| LLM
    LLM -->|Grounded Explanation| U
```

### Key Design Principles
* **Zero LLM Math:** The LLM never computes token prices, pool reserves, or PnL. Every figure in its response originates from verified Python tool outputs accompanied by a raw JSON audit trail.
* **Hardcoded Circuit Breakers:** Trade execution intents are programmatically gated before state mutation:
  * **Liquidity Floor:** Blocks execution if pool TVL drops below `$25,000`.
  * **Pool Impact Cap:** Caps single orders at `1.0%` of the pool's quote reserve.
  * **Daily Kill Switch:** Halts automated entries once daily drawdown reaches `-5.0%`.
  * **Data Freshness Gate:** Rejects 15-minute OHLCV candles older than `20 minutes` (`1,200s`).
* **Constant-Product AMM Simulation ($x \cdot y = k$):** Models exact Raydium AMM v4 reserve price impact, `0.25%` LP swap fee per side, and Solana transaction gas overhead.
* **Bias-Free Backtesting & Atomic Persistence:** Enforces a strict 1-bar delayed execution (`exec_signal = raw_signal.shift(1)`) to eliminate look-ahead bias, alongside SQLite `BEGIN IMMEDIATE` write locks and `idempotency_key` deduplication.

---

## Tech Stack

| Layer | Technology |
| :--- | :--- |
| **Backend API & Quant Engine** | Python 3.11, FastAPI, Uvicorn, Pandas, NumPy |
| **Database & Audit Ledger** | SQLite (`WAL` mode, `BEGIN IMMEDIATE` atomic transactions) |
| **LLM Orchestration** | Gemini via OpenRouter (`tool_choice="required"`, single-call 20s failover) |
| **Market Data Feeds** | DexScreener API (15s live pool telemetry) & GeckoTerminal API (15m OHLCV) |
| **Frontend Workbench** | Next.js (App Router), TypeScript, Tailwind CSS |
| **QA & Testing** | `pytest` (7 deterministic financial & concurrency invariant tests) |

---

## Repository Structure

```text
dex-bounded-agent/
├── backend/
│   ├── main.py              # FastAPI endpoints, CORS, background pollers, LLM tool loop
│   ├── amm.py               # Constant-product (x·y=k) AMM math & hardcoded Risk Gate
│   ├── backtester.py        # 1-bar delayed Rule-of-5 backtester & 3:1 walk-forward slices
│   ├── database.py          # Atomic SQLite ledger, idempotency keys & JSON audit logs
│   ├── test_invariants.py   # 7 automated pytest financial & concurrency invariant tests
│   ├── requirements.txt     # Python dependencies
│   └── Dockerfile           # Container config for cloud deployment
├── frontend/
│   └── src/app/page.tsx     # Two-tab workbench (Backtest & Walk-Forward / Live Paper Trader)
└── README.md
```

---

## Quickstart (Local Setup)

### 1. Start the FastAPI Backend
```bash
cd backend
python -m venv .venv

# Windows PowerShell:
.\.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

Create a `backend/.env` file:
```env
LLM_API_KEY=your_openrouter_api_key
CORS_ORIGINS=http://localhost:3000,http://127.0.0.1:3000
```

Run the server:
```bash
python -m uvicorn main:app --reload --port 8000
```

### 2. Start the Next.js Frontend
Open a second terminal:
```bash
cd frontend
npm install
npm run dev
```
Open `http://localhost:3000` in your browser.

---

## Running Invariant Tests

Run the automated QA suite to verify round-trip AMM fee drag, `NaN`/`Inf` rejection, 1-bar signal delay, and concurrent order race protection:

```bash
cd backend
pytest -v
```

---

## Empirical Backtest Insight

Running the default 15-minute EMA/RSI Rule-of-5 strategy across 2,000 Raydium `SOL/USDC` candles (~20.8 days) yields **-$237.95** net (`11.5%` win rate, `0.08` profit factor). Because Raydium AMM v4 charges a `0.25%` fee per side (`0.50%+` round-trip hurdle before price impact and gas), high-frequency 15m scalping is structurally unprofitable on constant-product pools—demonstrating why deterministic pre-trade simulation prevents live capital loss before risking real funds.

---

## Roadmap

* **Phase P1 (Complete):** Deterministic AMM engine, hardcoded Risk Gate, atomic SQLite ledger, 7/7 passing `pytest` invariants, and live Next.js workbench.
* **Phase P2 (Strategy Optimization):** Migrate execution routing to `0.01%–0.04%` concentrated liquidity pools (CLMM / Jupiter), shift to 4H/1D timeframes, and implement nested in-sample walk-forward parameter optimization across 12+ months of historical data.
* **Phase P3 (Constrained Mainnet Pilot):** Isolate Solana RPC transaction signing into a dedicated **Rust** microservice with pre-flight `simulateTransaction` checks, Pyth/Jupiter dual-oracle price sanity bounds, and a `$250` micro-cap pilot limit.
