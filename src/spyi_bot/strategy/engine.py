"""Decision engine (docs/formulas.md §4-§8, spec §4). Pure: a Snapshot in, an Evaluation out.

Per poll the engine:
  1. closes the dip cycle if a new high was confirmed, or opens one when the first small
     threshold is confirmed;
  2. lists triggered candidates in priority order: steep dip → small dip → 7-day fallback
     (only the lowest unfired tranche of each kind);
  3. runs every check on each candidate and approves the first one that passes all of them.
At most one purchase per poll (one unresolved order per instrument, D37).

The caller supplies everything (state, balances, recent observations, broker facts) and persists
the result. Nothing here reads a clock, the database, the broker or Telegram.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Literal, Sequence

from spyi_bot.config import Settings
from spyi_bot.strategy.formulas import drawdown_pct, round_down_cents

Trigger = Literal["steep_dip", "small_dip", "fallback"]
Pot = Literal["regular", "reserve"]
ZERO = Decimal(0)


@dataclass(frozen=True)
class Observation:
    at: datetime
    price: Decimal
    valid: bool


@dataclass(frozen=True)
class CycleState:
    cycle_id: int | None            # None = opened in this evaluation, not yet persisted
    reference_high: Decimal
    fired_small: frozenset[int] = frozenset()
    fired_steep: frozenset[int] = frozenset()
    small_spent: Decimal = ZERO


@dataclass(frozen=True)
class Snapshot:
    now: datetime
    ticker: str
    # system
    enabled: bool
    paused: bool
    broker_healthy: bool
    # market (observations: oldest → newest, the last one is the current poll)
    market_open: bool
    observations: Sequence[Observation]
    market_high: Decimal | None
    new_high_confirmed: bool
    cycle: CycleState | None
    # budget (pot balances from the ledger; spend/time figures from executions)
    regular_pot: Decimal
    reserve_pot: Decimal
    regular_spent_today: Decimal          # Europe/Berlin calendar day, regular-pot buys only
    last_regular_buy_at: datetime | None
    last_steep_buy_at: datetime | None
    fallback_reference_at: datetime       # last bot buy of any kind, or bot start if none yet
    # broker
    available_cash: Decimal | None        # None = unknown → fail closed
    unresolved_order: bool


@dataclass(frozen=True)
class Check:
    name: str
    passed: bool
    detail: str


@dataclass(frozen=True)
class Decision:
    trigger: Trigger
    pot: Pot
    tranche_index: int | None
    amount: Decimal
    approved: bool
    rejection_reason: str | None
    checks: tuple[Check, ...]
    price: Decimal | None
    market_high: Decimal | None
    drawdown_pct: Decimal | None
    pot_balance_before: Decimal
    pot_balance_after: Decimal
    config_hash: str

    def explain(self) -> str:
        head = f"{self.trigger} {'#' + str(self.tranche_index + 1) if self.tranche_index is not None else ''}"
        verdict = "APPROVED" if self.approved else f"REJECTED ({self.rejection_reason})"
        return f"{head.strip()} €{self.amount} from {self.pot} pot: {verdict}"


@dataclass(frozen=True)
class Evaluation:
    cycle_action: Literal["open", "close"] | None
    cycle: CycleState | None                 # cycle after the action (None if closed / none open)
    decision: Decision | None                # the approved one, else the highest-priority rejection
    rejected: tuple[Decision, ...] = field(default_factory=tuple)
    drawdown_pct: Decimal | None = None


# ---------------------------------------------------------------------------

def evaluate(snap: Snapshot, cfg: Settings) -> Evaluation:
    current = snap.observations[-1] if snap.observations else None
    price = current.price if current else None
    high = snap.market_high
    dd = drawdown_pct(high, price) if (high and price is not None and current.valid) else None

    # 1. cycle transitions
    cycle, action = snap.cycle, None
    if snap.new_high_confirmed and cycle is not None:
        cycle, action = None, "close"
    elif cycle is None and high is not None and dd is not None:
        first = cfg.small_dips.tranches[0].drawdown_pct
        ok, _ = _confirmed(snap.observations, high, first, cfg)
        if ok:
            cycle, action = CycleState(cycle_id=None, reference_high=high), "open"

    # 2. candidates in priority order
    candidates: list[tuple[Trigger, int | None, Decimal]] = []
    if dd is not None and cycle is not None:
        for i, t in enumerate(cfg.steep_dips.tranches):
            if i not in cycle.fired_steep and dd >= t.drawdown_pct:
                amount = round_down_cents(min(t.reserve_fraction * snap.reserve_pot,
                                              cfg.steep_dips.max_order, snap.reserve_pot))
                candidates.append(("steep_dip", i, amount))
                break
        for i, t in enumerate(cfg.small_dips.tranches):
            if i not in cycle.fired_small and dd >= t.drawdown_pct:
                candidates.append(("small_dip", i, t.amount))
                break
    if cfg.fallback.enabled and snap.now - snap.fallback_reference_at >= timedelta(days=cfg.fallback.days_without_buy):
        candidates.append(("fallback", None, cfg.fallback.amount))

    # 3. checks
    decisions = [_check(snap, cfg, cycle, dd, trig, idx, amt) for trig, idx, amt in candidates]
    approved = next((d for d in decisions if d.approved), None)
    rejected = tuple(d for d in decisions if not d.approved)
    chosen = approved or (rejected[0] if rejected else None)
    return Evaluation(action, cycle, chosen, rejected, dd)


def _check(
    snap: Snapshot, cfg: Settings, cycle: CycleState | None, dd: Decimal | None,
    trigger: Trigger, idx: int | None, amount: Decimal,
) -> Decision:
    current = snap.observations[-1] if snap.observations else None
    pot: Pot = "reserve" if trigger == "steep_dip" else "regular"
    balance = snap.reserve_pot if pot == "reserve" else snap.regular_pot
    checks: list[Check] = []

    def add(name: str, passed: bool, detail: str) -> None:
        checks.append(Check(name, passed, detail))

    # Spec §4 order.
    add("system_enabled", snap.enabled and not snap.paused,
        "enabled" if snap.enabled and not snap.paused else ("paused" if snap.paused else "disabled"))
    add("instrument_allowlisted", snap.ticker == cfg.instrument.ticker, snap.ticker)
    add("broker_healthy", snap.broker_healthy, "ok" if snap.broker_healthy else "last broker call failed")
    add("price_valid", current is not None and current.valid,
        f"{current.price}" if current is not None else "no observation")
    add("market_open", snap.market_open, "open" if snap.market_open else "closed")
    add("no_unresolved_order", not snap.unresolved_order,
        "none" if not snap.unresolved_order else "an order is still unresolved")

    if trigger == "fallback":
        days = (snap.now - snap.fallback_reference_at).total_seconds() / 86400
        add("trigger_not_fired", True, f"{days:.1f} days since last bot buy")
        add("price_confirmed", True, "not required for fallback")
    else:
        fired = (cycle.fired_steep if trigger == "steep_dip" else cycle.fired_small) if cycle else frozenset()
        add("trigger_not_fired", cycle is not None and idx not in fired,
            f"cycle {cycle.cycle_id if cycle and cycle.cycle_id is not None else 'new'}" if cycle else "no open cycle")
        tranches = cfg.steep_dips.tranches if trigger == "steep_dip" else cfg.small_dips.tranches
        theta = tranches[idx].drawdown_pct
        ok, detail = _confirmed(snap.observations, snap.market_high, theta, cfg)
        add("price_confirmed", ok, detail)

    add("amount_positive", amount > 0, f"€{amount}")
    add("pot_budget", amount <= balance, f"€{amount} of €{balance} in {pot} pot")
    if snap.available_cash is None:
        add("broker_cash", False, "broker cash unknown")
    else:
        add("broker_cash", amount <= snap.available_cash, f"€{amount} vs €{snap.available_cash} available")

    if pot == "regular":
        lim = cfg.limits
        add("max_order", amount <= lim.max_order, f"€{amount} ≤ €{lim.max_order}")
        add("max_daily", snap.regular_spent_today + amount <= lim.max_daily,
            f"€{snap.regular_spent_today} spent today + €{amount} ≤ €{lim.max_daily}")
        add("spacing", _spaced(snap.now, snap.last_regular_buy_at, lim.min_spacing_hours),
            _spacing_detail(snap.now, snap.last_regular_buy_at, lim.min_spacing_hours))
        if trigger == "small_dip":
            spent = cycle.small_spent if cycle else ZERO
            cap = cfg.small_dips.max_spend_per_cycle
            add("max_cycle", spent + amount <= cap, f"€{spent} this cycle + €{amount} ≤ €{cap}")
    else:
        cap = cfg.steep_dips.max_order
        add("max_order", amount <= cap, f"€{amount} ≤ €{cap} (steep)")
        add("spacing", _spaced(snap.now, snap.last_steep_buy_at, cfg.limits.min_spacing_hours),
            _spacing_detail(snap.now, snap.last_steep_buy_at, cfg.limits.min_spacing_hours) + " (steep vs steep)")

    failed = next((c for c in checks if not c.passed), None)
    return Decision(
        trigger=trigger,
        pot=pot,
        tranche_index=idx,
        amount=amount,
        approved=failed is None,
        rejection_reason=f"{failed.name}: {failed.detail}" if failed else None,
        checks=tuple(checks),
        price=current.price if current else None,
        market_high=snap.market_high,
        drawdown_pct=dd,
        pot_balance_before=balance,
        pot_balance_after=balance - amount if failed is None else balance,
        config_hash=cfg.config_hash,
    )


def _confirmed(obs: Sequence[Observation], high: Decimal | None, theta: Decimal, cfg: Settings) -> tuple[bool, str]:
    """D ≥ θ on the last N observations, all valid, each pair at least min_gap apart."""
    n = cfg.prices.confirmation_polls
    gap = timedelta(seconds=cfg.prices.confirmation_min_gap_seconds)
    if high is None:
        return False, "no market high yet"
    last = list(obs)[-n:]
    if len(last) < n:
        return False, f"{len(last)}/{n} observations"
    if not all(o.valid for o in last):
        return False, "an invalid observation within the confirmation window"
    if any(b.at - a.at < gap for a, b in zip(last, last[1:])):
        return False, f"confirming polls closer than {gap}"
    below = [o for o in last if drawdown_pct(high, o.price) >= theta]
    if len(below) < n:
        return False, f"{len(below)}/{n} polls at ≥ {theta}% drawdown"
    return True, f"{n}/{n} polls at ≥ {theta}% drawdown"


def _spaced(now: datetime, last: datetime | None, hours: int) -> bool:
    return last is None or now - last >= timedelta(hours=hours)


def _spacing_detail(now: datetime, last: datetime | None, hours: int) -> str:
    if last is None:
        return "no previous buy"
    return f"{(now - last).total_seconds() / 3600:.1f} h since last buy (min {hours} h)"
