# Formulas: Trading 212 data only

Agreed 2026-12-09 (D31). The bot uses **only** the Trading 212 API (and Telegram for messages).
No external price feeds.

## What Trading 212 gives us

| Need | T212 source |
|---|---|
| Current price `P` | `GET /equity/positions?ticker=SPYId_EQ` → `currentPrice` (EUR, no timestamp) |
| Is the market open? | `GET /equity/metadata/exchanges` → working schedule 166 (Xetra) OPEN/CLOSE events |
| Cash check | `GET /equity/account/summary` → `cash.availableToTrade` |
| Fill price / fees (later) | `GET /equity/history/orders` → `fill.price`, `fill.walletImpact.taxes` |

There's no price-history endpoint, so the **high is built from the bot's own observations**.
Optional starting value: the operator types the 52-week high shown in the Trading 212 app
into `prices.initial_market_high`.

## Symbols

| Symbol | Meaning | Default |
|---|---|---|
| `P_t` | price at poll t | |
| `H` | market high (reference) | |
| `D_t` | drawdown % at poll t | |
| `R`, `G` | reserve pot / regular pot balance (€) | |
| `S` | stale window | 60 min |
| `J` | jump guard | 3 % |
| `N` | confirmation polls | 2 |

## 1. Is a price valid?

A poll's price is **valid** only if all of these hold:

```
market_open(now)                                   # from the T212 schedule
P_t > 0
P_t changed at least once in the last S minutes    # else: stale
|P_t / P_last_valid − 1| × 100 ≤ J                 # else: jump (suspicious)
```

A jump isn't thrown away: if the **next** poll is within `J` of the jumped price, the new level is
accepted from then on. A real move survives one poll; a glitch doesn't.
Invalid prices are recorded with their reason and never trigger anything.

## 2. Market high `H`

```
Start:  H = initial_market_high      if configured
        H = first valid P            otherwise (cold start)

Update: if P_t > H on N consecutive valid polls:
            H = min(those N prices)        # conservative: the confirmed level
            close the open dip cycle (all tranches re-arm)
```

`H` never goes down, and is never lowered by a purchase.

## 3. Drawdown

```
D_t = (H − P_t) / H × 100
```

Rise = `P_t > H` (handled by §2). Daily % change is reported but never triggers a buy.

**Trigger prices** (handy for Telegram): the price at which a threshold `θ` is reached is
`H × (1 − θ/100)`.

Example with an assumed `H = €11.80`:

| Threshold | Trigger price | Action |
|---|---|---|
| −1 % | €11.682 | small tranche 1: €5 |
| −2 % | €11.564 | small tranche 2: €5 |
| −3 % | €11.446 | small tranche 3: €5 |
| −5 % | €11.210 | steep tranche 1: 25 % of R |
| −10 % | €10.620 | steep tranche 2: 50 % of R |

At `P = €11.518` → `D = (11.80 − 11.518) / 11.80 × 100 = 2.39 %` → tranches 1–2 eligible.

## 4. Dip cycle

```
Open a cycle when D ≥ first small threshold on N consecutive valid polls (no open cycle).
Close it when a new H is confirmed (§2).
```

## 5. Small-dip tranches (regular pot)

For tranche `k` with threshold `θ_k` and amount `a_k`:

```
fire if:  D ≥ θ_k on N consecutive valid polls
      and tranche k not yet fired in this cycle
      and limits pass (§8)
amount = a_k                     # €5 each
```

Catch-up: if several tranches are eligible, fire the **lowest unfired one**; others wait for the
next allowed slot and fire only if `D ≥ θ_k` still holds then.

## 6. Steep-dip tranches (reserve pot)

```
fire if:  D ≥ θ_k on N consecutive valid polls  (θ = 5 %, 10 %)
      and tranche k not yet fired in this cycle
amount_1 = round_down_cents( min(0.25 × R, 100, R) )
amount_2 = round_down_cents( min(0.50 × R_now, 100, R_now) )   # R_now = reserve after tranche 1
```

Example with `R = €180`: tranche 1 = €45 → `R = €135`; tranche 2 = €67.50 → `R = €67.50` kept.

## 7. 7-day fallback (regular pot)

```
fire if:  now − last_bot_buy_at ≥ 7 days
      and valid price, market open
      and G ≥ 15 and limits pass
amount = €15
```

Any bot buy (small, steep, or fallback) sets `last_bot_buy_at = now`.

## 8. Limits (checked right before every decision)

```
regular-pot buys (small + fallback):
    amount ≤ 15                          # per order
    spent_today + amount ≤ 15            # per day (Europe/Berlin calendar day)
    now − last_regular_buy ≥ 12 h        # spacing
    spent_this_cycle_small + amount ≤ 15
    amount ≤ G
steep buys:
    amount ≤ 100 and amount ≤ R
all buys:
    amount ≤ availableToTrade (T212 cash)
    no unresolved order for SPYId_EQ
```

## 8b. One purchase per poll (D37)

Candidates in priority order — **steep dip → small dip → fallback** — each the lowest unfired
tranche of its kind. All checks run on each; the first candidate passing all of them is approved.
Steep buys are 12 h apart from other steep buys (D40). Amounts are never shrunk (D39).

## 9. Monthly pots (1st of month, Europe/Berlin)

```
G_new = min(G_old + 45, 90)     excess_G = max(G_old + 45 − 90, 0)
R_new = min(R_old + 15, 180)    excess_R = max(R_old + 15 − 180, 0)
```

Excess is reported as unallocated, never added.

## 10. Order quantity (v2 only)

```
quantity = round_down( amount / P_t , T212 quantity precision )
```

The real cost comes from the fill and is what the ledger records.

## Rounding

Money rounds **down** to cents (`ROUND_DOWN`): the bot never spends more than the rule allows.
Percentages are compared unrounded.
