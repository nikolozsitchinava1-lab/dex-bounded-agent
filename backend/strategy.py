import numpy as np
import pandas as pd
from pydantic import BaseModel, Field, model_validator


class StrategyParams(BaseModel):
    ema_fast: int = Field(default=12, ge=3, le=50)
    ema_slow: int = Field(default=26, ge=10, le=200)
    rsi_period: int = Field(default=14, ge=5, le=30)
    rsi_buy_threshold: float = Field(default=55.0, ge=30.0, le=75.0)
    stop_loss_pct: float = Field(default=0.03, ge=0.005, le=0.15)

    @model_validator(mode="after")
    def validate_ema_order(self) -> "StrategyParams":
        if self.ema_fast >= self.ema_slow:
            raise ValueError("ema_fast must be strictly less than ema_slow.")
        return self


def compute_indicators(df: pd.DataFrame, params: StrategyParams) -> pd.DataFrame:
    out = df.copy()
    out["ema_fast"] = out["close"].ewm(span=params.ema_fast, adjust=False).mean()
    out["ema_slow"] = out["close"].ewm(span=params.ema_slow, adjust=False).mean()

    delta = out["close"].diff()
    gain = delta.clip(lower=0).ewm(alpha=1 / params.rsi_period, adjust=False).mean()
    loss = (-delta.clip(upper=0)).ewm(alpha=1 / params.rsi_period, adjust=False).mean()

    rs = gain / loss.replace(0, np.nan)
    rsi = 100.0 - (100.0 / (1.0 + rs))
    rsi = np.where(
        (loss == 0) & (gain > 0),
        100.0,
        np.where((loss == 0) & (gain == 0), 50.0, rsi),
    )
    out["rsi"] = pd.Series(rsi, index=out.index).fillna(50.0)

    prev_rsi = out["rsi"].shift(1)
    buy_cond = (
        (out["ema_fast"] > out["ema_slow"])
        & (out["rsi"] > params.rsi_buy_threshold)
        & (prev_rsi <= params.rsi_buy_threshold)
    )
    sell_cond = out["ema_fast"] < out["ema_slow"]

    out["raw_signal"] = np.where(buy_cond, "BUY", np.where(sell_cond, "SELL", "HOLD"))
    # Strict One-Bar Delay to prevent look-ahead bias
    out["exec_signal"] = out["raw_signal"].shift(1).fillna("HOLD")
    return out