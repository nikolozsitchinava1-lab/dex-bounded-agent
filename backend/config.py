from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Locked canonical Raydium Wrapped SOL / USDC pool on Solana (~$16M TVL)
    CHAIN_ID: str = "solana"
    PAIR_ADDRESS: str = "58oQChx4yWmvKdwLLZzBi4ChoCc2fqCUWBkwMihLYQo2"
    BASE_SYMBOL: str = "SOL"
    QUOTE_SYMBOL: str = "USDC"

    # DEX & Risk Gate Constants (Non-overridable by LLM)
    LP_FEE_RATE: float = 0.0025            # 0.25% Raydium AMM swap fee
    BACKTEST_SLIPPAGE_RATE: float = 0.005  # 0.50% conservative historical slippage
    ESTIMATED_GAS_USD: float = 0.02
    INITIAL_CAPITAL_USD: float = 10000.0
    TRADE_SIZE_USD: float = 500.0
    MIN_LIQUIDITY_USD: float = 25000.0
    MAX_POOL_IMPACT_PCT: float = 0.01      # Cap order at 1% of quote reserve
    MAX_DAILY_LOSS_PCT: float = 0.05       # 5% daily loss kill switch
    MAX_CANDLE_AGE_SEC: int = 1200         # 20-minute stale-data circuit breaker

    # Security & Rate Limits (Set API_AUTH_TOKEN in .env to lock mutating/LLM endpoints)
    API_AUTH_TOKEN: str = ""
    MAX_CHAT_CHARS: int = 1000
    RATE_LIMIT_PER_MIN: int = 60
    LLM_RATE_LIMIT_PER_MIN: int = 15

    # LLM Config (OpenRouter uses provider/model slugs; gemini-2.5-flash retired 2026-12-01)
    LLM_API_KEY: str = ""
    LLM_BASE_URL: str = "https://openrouter.ai/api/v1"
    LLM_MODEL: str = "google/gemini-3.8-flash"
    LLM_FALLBACK_MODELS: str = "google/gemini-3.7-flash,google/gemini-2.5-flash-lite"
    LLM_TIMEOUT_SEC: float = 20.0

    # Comma-separated allowed origins for CORS
    CORS_ORIGINS: str = "http://localhost:3000,http://127.0.0.1:3000"

    DB_PATH: str = "dex_bot.db"

    def get_cors_origins(self) -> list[str]:
        return [o.strip() for o in self.CORS_ORIGINS.split(",") if o.strip()]

    def get_llm_models(self) -> list[str]:
        fallbacks = [m.strip() for m in self.LLM_FALLBACK_MODELS.split(",") if m.strip()]
        seen: list[str] = []
        for m in [self.LLM_MODEL, *fallbacks]:
            if m and m not in seen:
                seen.append(m)
        return seen

    class Config:
        env_file = ".env"


settings = Settings()