"""Two-pot budget arithmetic (docs/formulas.md §9, D12-D15). Pure, Decimal only.

Pot balances themselves come from the ledger (milestone 7); this module only computes what a new
month adds and what is reported as excess.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from spyi_bot.config import BudgetConfig

ZERO = Decimal(0)


@dataclass(frozen=True)
class Pots:
    regular: Decimal
    reserve: Decimal


@dataclass(frozen=True)
class MonthlyAllocation:
    period: str                 # "YYYY-MM"
    regular_added: Decimal      # what actually goes into the pot
    reserve_added: Decimal
    regular_excess: Decimal     # allocation that didn't fit under the cap (reported, not added)
    reserve_excess: Decimal
    after: Pots


def period_of(at: datetime, tz: str) -> str:
    """Budget month in the operator's timezone (a purchase at 00:30 Berlin on the 1st is the new month)."""
    if at.tzinfo is None:
        raise ValueError("period_of needs an aware datetime")
    local = at.astimezone(ZoneInfo(tz))
    return f"{local.year:04d}-{local.month:02d}"


def allocate_month(period: str, before: Pots, cfg: BudgetConfig) -> MonthlyAllocation:
    """G_new = min(G + 45, 90); R_new = min(R + 15, 180); the rest is excess."""
    reg_added, reg_excess = _capped_add(before.regular, cfg.regular_monthly, cfg.regular_cap)
    res_added, res_excess = _capped_add(before.reserve, cfg.reserve_monthly, cfg.reserve_cap)
    return MonthlyAllocation(
        period=period,
        regular_added=reg_added,
        reserve_added=res_added,
        regular_excess=reg_excess,
        reserve_excess=res_excess,
        after=Pots(before.regular + reg_added, before.reserve + res_added),
    )


def _capped_add(balance: Decimal, monthly: Decimal, cap: Decimal) -> tuple[Decimal, Decimal]:
    if balance < 0:
        raise ValueError("pot balance is negative; ledger is inconsistent")
    room = max(cap - balance, ZERO)
    added = min(monthly, room)
    return added, monthly - added
