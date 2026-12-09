"""Market high-water mark (docs/formulas.md §2, D32, D34). Pure.

* No high yet → the first valid price becomes the high (or the operator's initial value, set elsewhere).
* A higher price must hold on N consecutive valid polls, each at least min_gap apart; the new high
  is the lowest of the confirming prices.
* An invalid poll, or a price at/below the high, resets the confirmation streak.
* The high never goes down.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

HighEventType = Literal["initialized", "new_high_pending", "new_high_confirmed"]


@dataclass(frozen=True)
class HighState:
    market_high: Decimal | None = None
    market_high_at: datetime | None = None
    pending_count: int = 0
    pending_min: Decimal | None = None
    pending_last_at: datetime | None = None

    def reset_pending(self) -> "HighState":
        return replace(self, pending_count=0, pending_min=None, pending_last_at=None)


@dataclass(frozen=True)
class HighRules:
    confirmations: int
    min_gap: timedelta


@dataclass(frozen=True)
class HighEvent:
    type: HighEventType
    old_high: Decimal | None
    new_high: Decimal | None
    detail: str


def update_high(
    state: HighState, price: Decimal, at: datetime, valid: bool, rules: HighRules
) -> tuple[HighState, HighEvent | None]:
    if not valid:
        return (state.reset_pending() if state.pending_count else state), None

    if state.market_high is None:
        new = HighState(market_high=price, market_high_at=at)
        return new, HighEvent("initialized", None, price, f"first valid price {price} set as market high")

    if price <= state.market_high:
        return (state.reset_pending() if state.pending_count else state), None

    if state.pending_last_at is not None and at - state.pending_last_at < rules.min_gap:
        return state, None  # too soon after the previous confirming poll: neither counts nor resets

    count = state.pending_count + 1
    low = price if state.pending_min is None else min(state.pending_min, price)
    if count >= rules.confirmations:
        new = HighState(market_high=low, market_high_at=at)
        return new, HighEvent(
            "new_high_confirmed", state.market_high, low,
            f"new high {low} confirmed on {count} polls (was {state.market_high})",
        )
    new = replace(state, pending_count=count, pending_min=low, pending_last_at=at)
    return new, HighEvent(
        "new_high_pending", state.market_high, None,
        f"price {price} above high {state.market_high}; {count}/{rules.confirmations} confirmations",
    )
