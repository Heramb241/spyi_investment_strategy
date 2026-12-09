"""Core arithmetic from docs/formulas.md. Pure, Decimal only."""

from __future__ import annotations

from decimal import ROUND_DOWN, Decimal

HUNDRED = Decimal(100)
CENT = Decimal("0.01")


def drawdown_pct(market_high: Decimal, price: Decimal) -> Decimal:
    """D = (H − P) / H × 100. Negative when price is above the high."""
    if market_high <= 0:
        raise ValueError("market_high must be positive")
    return (market_high - price) / market_high * HUNDRED


def trigger_price(market_high: Decimal, threshold_pct: Decimal) -> Decimal:
    """Price at which drawdown reaches threshold_pct: H × (1 − θ/100)."""
    return market_high * (1 - threshold_pct / HUNDRED)


def change_pct(new: Decimal, old: Decimal) -> Decimal:
    """Signed % move from old to new."""
    if old <= 0:
        raise ValueError("old price must be positive")
    return (new / old - 1) * HUNDRED


def round_down_cents(amount: Decimal) -> Decimal:
    return amount.quantize(CENT, rounding=ROUND_DOWN)
