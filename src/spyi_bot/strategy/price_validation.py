"""Is this price usable? (docs/formulas.md §1, D33). Pure: no I/O, no clock.

A price is valid only if: market open per the T212 schedule, price > 0, it changed within the
stale window (counted from the start of the current session), and it didn't jump more than
max_jump_pct from the last valid price. A jump is held: if the next poll is within max_jump_pct
of the jumped price, the new level is accepted.

Validity values match the price_observations.validity column. 'mismatch' means "inconsistent
with recent prices" (the jump guard).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal

from spyi_bot.strategy.formulas import change_pct

Validity = Literal["valid", "stale", "market_closed", "mismatch", "malformed"]


@dataclass(frozen=True)
class PriceTrackState:
    last_valid_price: Decimal | None = None
    last_valid_at: datetime | None = None
    last_seen_price: Decimal | None = None      # last price seen during an open session
    unchanged_since: datetime | None = None     # when last_seen_price was first seen
    jump_candidate: Decimal | None = None       # price held back by the jump guard


@dataclass(frozen=True)
class ValidationRules:
    stale_after: timedelta
    max_jump_pct: Decimal


@dataclass(frozen=True)
class Validation:
    validity: Validity
    reason: str | None
    state: PriceTrackState

    @property
    def is_valid(self) -> bool:
        return self.validity == "valid"


def validate_price(
    price: Decimal,
    at: datetime,
    market_open: bool | None,
    session_start: datetime | None,
    state: PriceTrackState,
    rules: ValidationRules,
) -> Validation:
    if market_open is None:
        return Validation("market_closed", "market schedule unknown (fail closed)", state)
    if not market_open:
        return Validation("market_closed", "market closed", state)
    if not price.is_finite() or price <= 0:
        return Validation("malformed", f"non-positive or non-finite price {price}", state)

    # Staleness: how long has this exact price been showing during the current session?
    if price != state.last_seen_price or state.unchanged_since is None:
        unchanged_since = at
    else:
        unchanged_since = state.unchanged_since
    effective_since = max(unchanged_since, session_start) if session_start else unchanged_since
    state = replace(state, last_seen_price=price, unchanged_since=unchanged_since)
    if at - effective_since > rules.stale_after:
        minutes = int((at - effective_since).total_seconds() // 60)
        return Validation("stale", f"price {price} unchanged for {minutes} min during market hours", state)

    # Jump guard.
    if state.last_valid_price is not None:
        jump = abs(change_pct(price, state.last_valid_price))
        if jump > rules.max_jump_pct:
            candidate = state.jump_candidate
            if candidate is not None and abs(change_pct(price, candidate)) <= rules.max_jump_pct:
                pass  # confirmed new level: fall through to accept
            else:
                return Validation(
                    "mismatch",
                    f"jump {jump:.2f}% from last valid {state.last_valid_price} exceeds {rules.max_jump_pct}%; "
                    "held until next poll confirms",
                    replace(state, jump_candidate=price),
                )

    return Validation("valid", None, replace(state, last_valid_price=price, last_valid_at=at, jump_candidate=None))
