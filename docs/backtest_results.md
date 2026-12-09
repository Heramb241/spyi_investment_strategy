# Backtest results (2026-12-09)

Generated with `python -m spyi_bot.backtest` (poll every 15 min, config hash at the time of the run).
Synthetic paths are made up to exercise the rules; they predict nothing.

Backtest of the exact bot rules on made-up (or recorded) prices. Not a prediction of future returns; fees, spreads and real fills are not modelled.

### rally — steady rise, +15% over a year
04 Jan 2027 → 03 Jan 2028: price €11.498 → €15.200 (low €11.336)

| | contributed | invested | unused cash | buys | units | avg price | value of units | value + unused |
|---|---|---|---|---|---|---|---|---|
| strategy | €780 | €561.25 | €218.75 | 61 | 43.6667 | €12.8530 | €663.73 | €882.48 |
| weekly €15 | €780 | €735 | €45 | 49 | 57.0331 | €12.8873 | €866.90 | €911.90 |

Strategy buys: fallback ×25, small_dip ×35, steep_dip ×1

### crash — −25% over 6 weeks, then recovery over 6 months
04 Jan 2027 → 30 Sep 2027: price €11.481 → €12.908 (low €8.934)

| | contributed | invested | unused cash | buys | units | avg price | value of units | value + unused |
|---|---|---|---|---|---|---|---|---|
| strategy | €540 | €447.65 | €92.35 | 36 | 41.3002 | €10.8389 | €533.10 | €625.45 |
| weekly €15 | €540 | €540 | €0 | 36 | 49.5935 | €10.8885 | €640.15 | €640.15 |

Strategy buys: fallback ×24, small_dip ×9, steep_dip ×3

### bear — slow −20% over a year
04 Jan 2027 → 03 Jan 2028: price €11.499 → €9.656 (low €9.353)

| | contributed | invested | unused cash | buys | units | avg price | value of units | value + unused |
|---|---|---|---|---|---|---|---|---|
| strategy | €780 | €594.37 | €185.63 | 41 | 56.5493 | €10.5107 | €546.04 | €731.67 |
| weekly €15 | €780 | €735 | €45 | 49 | 70.0362 | €10.4946 | €676.27 | €721.27 |

Strategy buys: fallback ×36, small_dip ×3, steep_dip ×2

### chop — sideways ±3% swings every ~4 weeks
04 Jan 2027 → 30 Sep 2027: price €11.507 → €9.695 (low €9.417)

| | contributed | invested | unused cash | buys | units | avg price | value of units | value + unused |
|---|---|---|---|---|---|---|---|---|
| strategy | €540 | €421.87 | €118.13 | 31 | 39.3784 | €10.7132 | €381.77 | €499.90 |
| weekly €15 | €540 | €540 | €0 | 36 | 50.5359 | €10.6855 | €489.95 | €489.95 |

Strategy buys: fallback ×26, small_dip ×3, steep_dip ×2

