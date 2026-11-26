import sqlite3
from contextlib import contextmanager
from config import settings


def get_conn() -> sqlite3.Connection:
    conn = sqlite3.connect(settings.DB_PATH, timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000;")
    return conn


@contextmanager
def atomic_transaction():
    """Acquire an immediate SQLite write lock to guarantee atomic read-check-write transitions."""
    conn = get_conn()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _ensure_column(cur: sqlite3.Cursor, table: str, column: str, ddl: str) -> None:
    cols = {row[1] for row in cur.execute(f"PRAGMA table_info({table})").fetchall()}
    if column not in cols:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def init_db() -> None:
    conn = get_conn()
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        cur = conn.cursor()

        cur.execute("""
            CREATE TABLE IF NOT EXISTS historical_candles (
                pair_address TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                open REAL NOT NULL,
                high REAL NOT NULL,
                low REAL NOT NULL,
                close REAL NOT NULL,
                volume REAL NOT NULL,
                PRIMARY KEY (pair_address, timeframe, timestamp)
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS live_snapshots (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pair_address TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                price_usd REAL NOT NULL,
                reserve_base REAL NOT NULL,
                reserve_quote REAL NOT NULL,
                liquidity_usd REAL NOT NULL
            )
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS simulated_trades (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                idempotency_key TEXT,
                mode TEXT NOT NULL,
                timestamp INTEGER NOT NULL,
                side TEXT NOT NULL,
                spot_price REAL NOT NULL,
                effective_price REAL NOT NULL,
                amount_quote REAL NOT NULL,
                amount_base REAL NOT NULL,
                fee_usd REAL NOT NULL,
                slippage_pct REAL NOT NULL,
                gas_usd REAL NOT NULL,
                pnl_net REAL NOT NULL
            )
        """)

        # Backward-compatible migration if simulated_trades existed prior to P1
        _ensure_column(cur, "simulated_trades", "user_id", "user_id TEXT NOT NULL DEFAULT 'default'")
        _ensure_column(cur, "simulated_trades", "idempotency_key", "idempotency_key TEXT")

        cur.execute("""
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trades_user_idem
            ON simulated_trades(user_id, idempotency_key)
            WHERE idempotency_key IS NOT NULL
        """)
        cur.execute("""
            CREATE INDEX IF NOT EXISTS idx_trades_user_mode
            ON simulated_trades(user_id, mode, id)
        """)

        cur.execute("""
            CREATE TABLE IF NOT EXISTS agent_audit_log (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id TEXT NOT NULL DEFAULT 'default',
                timestamp INTEGER NOT NULL,
                tool_name TEXT NOT NULL,
                input_json TEXT NOT NULL,
                output_json TEXT NOT NULL
            )
        """)
        _ensure_column(cur, "agent_audit_log", "user_id", "user_id TEXT NOT NULL DEFAULT 'default'")

        conn.commit()
    finally:
        conn.close()