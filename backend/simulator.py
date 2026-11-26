import math
from config import settings


def _validate_finite_positive(name: str, value: float) -> None:
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a finite positive number.")


def _validate_pool_and_amount(amount: float, reserve_base: float, reserve_quote: float) -> None:
    _validate_finite_positive("Swap amount", amount)
    _validate_finite_positive("reserve_base", reserve_base)
    _validate_finite_positive("reserve_quote", reserve_quote)


def simulate_amm_buy(amount_quote: float, reserve_base: float, reserve_quote: float) -> dict:
    _validate_pool_and_amount(amount_quote, reserve_base, reserve_quote)
    fee_rate = settings.LP_FEE_RATE
    effective_in = amount_quote * (1.0 - fee_rate)
    amount_base_out = reserve_base - (reserve_base * reserve_quote) / (reserve_quote + effective_in)
    if not math.isfinite(amount_base_out) or amount_base_out <= 0:
        raise ValueError("Simulated AMM buy output is non-positive.")

    spot_price = reserve_quote / reserve_base
    effective_price = amount_quote / amount_base_out
    slippage_pct = ((effective_price / spot_price) - 1.0) * 100.0
    fee_usd = amount_quote * fee_rate

    return {
        "side": "BUY",
        "spot_price": round(spot_price, 6),
        "effective_price": round(effective_price, 6),
        "amount_quote": round(amount_quote, 4),
        "amount_base": round(amount_base_out, 6),
        "fee_usd": round(fee_usd, 4),
        "slippage_pct": round(slippage_pct, 4),
        "gas_usd": settings.ESTIMATED_GAS_USD,
    }


def simulate_amm_sell(amount_base: float, reserve_base: float, reserve_quote: float) -> dict:
    _validate_pool_and_amount(amount_base, reserve_base, reserve_quote)
    fee_rate = settings.LP_FEE_RATE
    effective_in = amount_base * (1.0 - fee_rate)
    amount_quote_out = reserve_quote - (reserve_base * reserve_quote) / (reserve_base + effective_in)
    if not math.isfinite(amount_quote_out) or amount_quote_out <= 0:
        raise ValueError("Simulated AMM sell output is non-positive.")

    spot_price = reserve_quote / reserve_base
    effective_price = amount_quote_out / amount_base
    slippage_pct = (1.0 - (effective_price / spot_price)) * 100.0
    fee_usd = (amount_base * spot_price) * fee_rate

    return {
        "side": "SELL",
        "spot_price": round(spot_price, 6),
        "effective_price": round(effective_price, 6),
        "amount_quote": round(amount_quote_out, 4),
        "amount_base": round(amount_base, 6),
        "fee_usd": round(fee_usd, 4),
        "slippage_pct": round(slippage_pct, 4),
        "gas_usd": settings.ESTIMATED_GAS_USD,
    }


def evaluate_risk_gate(
    side: str,
    amount_quote: float,
    liquidity_usd: float,
    reserve_quote: float,
    daily_pnl_pct: float = 0.0,
) -> tuple[bool, str]:
    if side not in ("BUY", "SELL"):
        return False, f"BLOCKED: Invalid trade side '{side}'."

    if side == "SELL":
        return True, "APPROVED: SELL orders are never blocked."

    for label, val in (
        ("amount_quote", amount_quote),
        ("liquidity_usd", liquidity_usd),
        ("reserve_quote", reserve_quote),
        ("daily_pnl_pct", daily_pnl_pct),
    ):
        if not math.isfinite(val):
            return False, f"BLOCKED: Non-finite risk input '{label}'."

    if amount_quote <= 0:
        return False, "BLOCKED: Order amount must be positive."

    if liquidity_usd < settings.MIN_LIQUIDITY_USD:
        return False, f"BLOCKED: Pool liquidity ${liquidity_usd:,.2f} < minimum ${settings.MIN_LIQUIDITY_USD:,.2f}."

    max_allowed_quote = reserve_quote * settings.MAX_POOL_IMPACT_PCT
    if amount_quote > max_allowed_quote:
        return False, f"BLOCKED: Order ${amount_quote:,.2f} exceeds 1% pool quote cap (${max_allowed_quote:,.2f})."

    if daily_pnl_pct <= -settings.MAX_DAILY_LOSS_PCT:
        return False, f"BLOCKED: Daily loss kill-switch triggered ({daily_pnl_pct * 100:.2f}%)."

    return True, "APPROVED: All Risk Gate checks passed."