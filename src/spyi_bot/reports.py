"""Summary report (spec §13), built only from the database. Plain text, reused by Telegram later.

Shows contributions and time period next to holdings; never presents unrealised P/L as success.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from spyi_bot.config import Settings
from spyi_bot.db.state_repo import load_state
from spyi_bot.ledger import open_cycle_state, pot_balances
from spyi_bot.strategy.formulas import drawdown_pct, trigger_price

ZERO = Decimal(0)


def summary(conn: sqlite3.Connection, settings: Settings, instrument_id: int, now: datetime) -> str:
    tz = ZoneInfo(settings.prices.display_timezone)
    local = now.astimezone(tz)
    day_start = datetime.combine(local.date(), time(0), tzinfo=tz)
    state = load_state(conn, instrument_id)
    high = state.high.market_high
    mode = "DRY-RUN" if settings.mode.dry_run else "LIVE"
    if state.paused:
        mode += " (PAUSED)"

    lines = [f"SPYI bot — {local:%a %d %b %Y %H:%M} ({settings.prices.display_timezone}) — mode {mode}", ""]

    last = conn.execute(
        "SELECT price, received_at FROM price_observations WHERE instrument_id = ? AND validity = 'valid'"
        " ORDER BY id DESC LIMIT 1", (instrument_id,)).fetchone()
    if last is None:
        lines.append("Price:        no valid price recorded yet")
    else:
        dd = f"{drawdown_pct(high, last['price']):.2f}%" if high else "n/a"
        lines.append(f"Price:        €{last['price']} at {last['received_at'].astimezone(tz):%d %b %H:%M}")
        lines.append(f"Market high:  €{high} (drawdown {dd})" if high else "Market high:  not set yet")

    cycle = open_cycle_state(conn, instrument_id)
    if cycle is None:
        lines.append("Dip cycle:    none open")
    else:
        small = [f"#{i + 1}" for i in sorted(cycle.fired_small)] or ["none"]
        steep = [f"#{i + 1}" for i in sorted(cycle.fired_steep)] or ["none"]
        lines.append(f"Dip cycle:    open since high €{cycle.reference_high}; small fired {', '.join(small)}"
                     f" (€{cycle.small_spent}), steep fired {', '.join(steep)}")
    if high:
        nxt = [f"-{t.drawdown_pct}% @ €{trigger_price(high, t.drawdown_pct):.3f}"
               for i, t in enumerate(settings.small_dips.tranches) if not cycle or i not in cycle.fired_small]
        nxt += [f"-{t.drawdown_pct}% @ €{trigger_price(high, t.drawdown_pct):.3f} (steep)"
                for i, t in enumerate(settings.steep_dips.tranches) if not cycle or i not in cycle.fired_steep]
        lines.append(f"Next triggers: {', '.join(nxt) if nxt else 'none left this cycle'}")

    lines.append("")
    pots = pot_balances(conn)
    period = f"{local.year:04d}-{local.month:02d}"
    bp = {r["pot"]: r for r in conn.execute("SELECT * FROM budget_periods WHERE period = ?", (period,))}
    lines.append(f"Pots:         regular €{pots.regular} (cap €{settings.budget.regular_cap}), "
                 f"reserve €{pots.reserve} (cap €{settings.budget.reserve_cap})")
    if bp:
        alloc = sum((r["allocated"] for r in bp.values()), ZERO)
        excess = sum((r["excess_unallocated"] for r in bp.values()), ZERO)
        lines.append(f"This month:   allocated €{alloc}" + (f", €{excess} over the caps (unallocated)" if excess else ""))

    contributed = sum((r["allocated"] for r in conn.execute("SELECT allocated FROM budget_periods")), ZERO)
    first = conn.execute("SELECT MIN(period) FROM budget_periods").fetchone()[0]
    spent = qty = ZERO
    fills = 0
    for r in conn.execute("SELECT total_cost, quantity FROM executions"):
        spent += r["total_cost"]
        qty += r["quantity"]
        fills += 1
    avg = f"€{(spent / qty):.4f}" if qty else "n/a"
    lines.append(f"Since {first or 'start'}: allocated €{contributed}, bought €{spent} in {fills} fills "
                 f"({qty} units, avg {avg})")
    if last is not None and qty:
        lines.append(f"              market value of bot-bought units €{(qty * last['price']):.2f} "
                     f"(vs €{spent} paid; fees in simulation: €0)")

    lines.append("")
    today = conn.execute(
        "SELECT outcome, COUNT(*) AS n FROM decisions WHERE instrument_id = ? AND created_at >= ? GROUP BY outcome",
        (instrument_id, day_start)).fetchall()
    counts = {r["outcome"]: r["n"] for r in today}
    lines.append(f"Today:        {counts.get('approved', 0)} approved, {counts.get('rejected', 0)} rejected decisions")
    for r in conn.execute(
        "SELECT created_at, trigger_type, proposed_amount, outcome, rejection_reason FROM decisions"
        " WHERE instrument_id = ? ORDER BY created_at DESC, rowid DESC LIMIT 5", (instrument_id,)):
        verdict = "approved" if r["outcome"] == "approved" else f"rejected: {r['rejection_reason']}"
        lines.append(f"  {r['created_at'].astimezone(tz):%d %b %H:%M} {r['trigger_type']} €{r['proposed_amount']} {verdict}")

    problems = conn.execute(
        "SELECT event_type, COUNT(*) AS n FROM system_events WHERE severity IN ('warning','error','critical')"
        " AND created_at >= ? GROUP BY event_type", (now - timedelta(days=1),)).fetchall()
    if problems:
        lines.append("Last 24 h warnings: " + ", ".join(f"{r['event_type']} ×{r['n']}" for r in problems))
    lines.append("Reconciliation: not applicable in dry-run")
    return "\n".join(lines)


def config_summary(s: Settings) -> str:
    small = ", ".join(f"-{t.drawdown_pct}%→€{t.amount}" for t in s.small_dips.tranches)
    steep = ", ".join(f"-{t.drawdown_pct}%→{(t.reserve_fraction * 100).normalize():f}% of reserve" for t in s.steep_dips.tranches)
    fb = (
        f"€{s.fallback.amount} after {s.fallback.days_without_buy} days without a buy"
        if s.fallback.enabled else "disabled"
    )
    return "\n".join([
        f"Mode:        {'DRY-RUN' if s.mode.dry_run else 'LIVE'}",
        f"Instrument:  {s.instrument.ticker} / {s.instrument.isin} ({s.instrument.currency})",
        f"Budget:      €{s.budget.monthly_allocation}/month = regular €{s.budget.regular_monthly} "
        f"(cap €{s.budget.regular_cap}) + reserve €{s.budget.reserve_monthly} (cap €{s.budget.reserve_cap})",
        f"Small dips:  {small} (max €{s.small_dips.max_spend_per_cycle}/cycle)",
        f"Fallback:    {fb}",
        f"Steep dips:  {steep} (max €{s.steep_dips.max_order}/order)",
        f"Limits:      €{s.limits.max_order}/order, €{s.limits.max_daily}/day, "
        f"{s.limits.min_spacing_hours} h spacing",
        f"Polling:     every {s.prices.poll_interval_seconds} s, {s.prices.confirmation_polls}-poll confirmation",
        f"Config hash: {s.config_hash}",
    ])
