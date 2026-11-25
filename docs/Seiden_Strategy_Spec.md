# Seiden Supply / Demand Strategy — Specification v1.2

_25 Nov 2026 · strategy key `seiden_sd` · status: approved for build; candle and zone detection implemented_

This document is the single source for the strategy engine and for the strategy's entry in the Strategy catalog. Rules are fixed in code; every number in section 11 is a parameter stored in a versioned spec.

## 1. Idea

Price often leaves an area quickly when large buy or sell orders could not all be filled there. When price later returns to that area, the remaining orders can turn it again. The strategy finds those areas (zones), scores their quality, and places a limit order at the zone's near edge with a stop beyond its far edge.

## 2. Timeframes

| Horizon | Setup timeframe (zones are traded here) | Scan window | Context timeframe (curve and trend) |
|---|---|---|---|
| Intraday | 5M | 14 days | 1H |
| Intraday | 15M | 30 days | 1H |
| Swing | 1D | 180 days | 1W (built from completed 1D bars) |

Context timeframes are scanned over 60 days (1H) and 365 days (1W).

This is the starting set. Which timeframes and trade types work best is a question the agents may later study and propose changes to, through the normal approval path.

## 3. Candle measurements

For each bar *i* with open O, high H, low L, close C:

- Range R = H − L
- Body B = |C − O|
- Body ratio ρ = B / R (0 when R = 0)
- True range TR = max(H − L, |H − previous C|, |L − previous C|)
- **ATR(i)** = simple average of TR over the **14 bars before bar *i*** (bar *i* itself is excluded, so a large candle cannot inflate its own yardstick). Bars without 14 earlier bars are not classified.

### Candle types

| Type | Rule | Defaults |
|---|---|---|
| **Leg candle** (strong move) | ρ ≥ `leg_min_body_ratio` AND R ≥ `leg_min_atr_mult` × ATR | 0.60, 1.25 |
| **Base candle** (pause) | ρ ≤ `base_max_body_ratio` AND R ≤ `base_max_atr_mult` × ATR | 0.50, 1.00 |

A leg candle is bullish when C > O and bearish when C < O. A candle can be neither type.

## 4. Zone pattern

A zone is three parts in sequence:

1. **Leg-in:** one directional candle: ρ ≥ `leg_min_body_ratio` AND R ≥ `leg_in_min_atr_mult` × ATR. It needs the body of a leg candle, but a smaller range is enough.
2. **Base:** *k* consecutive base candles, with `min_base_candles` ≤ *k* ≤ `max_base_candles` for the timeframe.
3. **Leg-out:** one leg candle (the full leg rule of section 3), at bar *i*.

**Breakout check:** the leg-out must close beyond the base — above the highest base high for a bullish leg-out, below the lowest base low for a bearish one.

| Leg-in | Leg-out | Pattern | Zone type |
|---|---|---|---|
| Bearish | Bullish | DBR (drop–base–rally) | Demand |
| Bullish | Bullish | RBR (rally–base–rally) | Demand |
| Bullish | Bearish | RBD (rally–base–drop) | Supply |
| Bearish | Bearish | DBD (drop–base–drop) | Supply |

A zone exists only once its leg-out bar has closed. Zones are searched within the timeframe's scan window (section 2).

## 5. Zone edges

- **Near edge (proximal):** closest to current price; the entry reference.
- **Far edge (distal):** furthest from current price; the stop reference.

| | Demand | Supply |
|---|---|---|
| Near edge | Highest body top (max of O, C) among base candles | Lowest body bottom (min of O, C) among base candles |
| Far edge, reversal pattern (DBR / RBD) | Lowest low of leg-in, base and leg-out | Highest high of leg-in, base and leg-out |
| Far edge, continuation pattern (RBR / DBD) | Lowest low of base and leg-out | Highest high of base and leg-out |

**Width limit:** zone width W = |near − far| must be ≤ `max_zone_width_atr_mult` × ATR(i). Wider zones are discarded.

## 6. Zone life cycle

Checked on every bar *t* after the leg-out, on the zone's own timeframe. δ is the buffer from section 8.

| State | Demand zone | Supply zone |
|---|---|---|
| **Fresh** | No bar low has reached the near edge | No bar high has reached the near edge |
| **Touched** | A bar's low ≤ near edge, and the zone is not broken | A bar's high ≥ near edge, and the zone is not broken |
| **Broken** (permanently inactive) | A bar **closes** below far edge − δ | A bar **closes** above far edge + δ |

- Consecutive bars inside the zone count as **one** touch. A new touch starts only after a bar that does not touch.
- **Penetration** of a touch = how far price went into the zone, as a fraction of W (0 = near edge, 1 = far edge).
- A zone is tradeable while it is active and its touch count ≤ `max_zone_touches`.

## 7. Score (0 to 10)

Five items, 0 to 2 points each. A zone needs `min_score` to be planned.

| # | Item | 2 points | 1 point | 0 points |
|---|---|---|---|---|
| 1 | **Departure strength** | Gap out, OR the bar after the leg-out is another leg candle in the same direction, OR leg-out range ÷ W ≥ 2.0 | 1.0 ≤ leg-out range ÷ W < 2.0 | Below 1.0 |
| 2 | **Time at level** | 1–3 base candles | 4–6 | More than 6 |
| 3 | **Freshness** | Never touched | Touched once, penetration < 50% | Anything more |
| 4 | **Reward to risk** | ≥ 3.0, or no opposing zone | `min_rr` to < 3.0 | Below `min_rr` (zone is **not eligible**) |
| 5 | **Curve and trend** | Aligned with both | Aligned with one | Aligned with neither |

- **Gap out:** the leg-out opens more than `gap_min_pct` beyond the previous close, in the leg-out's direction.
- **Reward to risk** = distance from entry to the near edge of the nearest active opposing zone (on the setup or context timeframe, in the direction of profit) ÷ distance from entry to stop. Entry and stop as in section 8. This measures the room available; it does not set the exit.

### Curve and trend (context timeframe)

**Curve position** γ = (price − demand near edge) ÷ (supply near edge − demand near edge), using the nearest active context supply zone above price and the nearest active context demand zone below it.

| Curve position | Meaning | Rule |
|---|---|---|
| γ ≤ `curve_low` | Low on the curve | Demand zones only |
| Between | Middle | Trade only with the trend, and require score ≥ `mid_curve_min_score` |
| γ ≥ `curve_high` | High on the curve | Supply zones only |

If either context zone is missing, the curve is undefined: no curve restriction applies and the curve cannot count as "aligned".

**Trend:** look at context zones broken within the context scan window. If the most recently broken zone was a supply zone, the trend is **up**; if it was a demand zone, **down**; if none was broken, **sideways**.

**Aligned:** a demand zone is curve-aligned when γ ≤ `curve_low` and trend-aligned in an uptrend. A supply zone is curve-aligned when γ ≥ `curve_high` and trend-aligned in a downtrend.

## 8. Entry, stop and exit

### 8.1 What the strategy supplies

Buffer δ = `buffer_atr_mult` × ATR on the setup timeframe at planning time.

| | Long (demand) | Short (supply) |
|---|---|---|
| Entry (limit) | near edge + δ | near edge − δ |
| Initial stop | far edge − δ | far edge + δ |
| Risk per share (1R) | entry − stop | stop − entry |
| Initial target | entry + target R × 1R | entry − target R × 1R |

- **Safety limit:** skip the plan when 1R is more than `max_stop_pct` of the entry price.
- **Position size** = floor(capital × risk per trade ÷ 1R). Capital, risk per trade, target R, order-value caps and position limits come from the horizon settings (Planners).

### 8.2 Exit management (horizon rule, applies to every strategy)

Every trade uses a trailing stop and an expanding target. There is no fixed exit and no partial exit. A strategy may declare `exit_mode = fixed` to opt out; this strategy uses `trailing`.

**Trailing stop.** Profit is measured in R from the entry price, using the initial 1R. The stop only ever moves in the trade's favour. Shorts mirror the rules below.

| Horizon | Mode | When checked | Rule |
|---|---|---|---|
| Intraday | Ladder | Every price check | Once profit reaches *breakeven R*, the stop moves to the entry price. For each further full *ladder step* of profit, the stop moves up by one step. The stop is never closer to the current price than *minimum distance*. |
| Swing | ATR | Once a day, after the close | New stop = the higher of the current stop and (close − *ATR multiplier* × daily ATR). |

**Expanding target.** When price has covered *target trail start* (as a fraction) of the distance from entry to the current target, the target moves out by *target step* × 1R. This repeats as long as price keeps advancing. If a price check finds price already at or beyond the target, the trade exits at the target.

**How a trade ends:** the trailing stop is hit; the intraday square-off time arrives; the swing maximum holding period runs out; price jumps to the target between checks; or the user sells manually.

**Horizon exit settings (defaults):**

| Setting | Intraday | Swing | Tier |
|---|---|---|---|
| Target R (initial) | 2.0 | 2.0 | T2 |
| Trail mode | Ladder | ATR | LOCK |
| Breakeven R | 0.7 | — | T1 |
| Ladder step R | 0.2 | — | T1 |
| Minimum distance R | 0.4 | — | T1 |
| ATR multiplier | — | 2.0 | T2 |
| Target trail start | 0.80 | 0.80 | T1 |
| Target step R | 0.5 | 0.5 | T1 |

## 9. Direction

Supply and demand zones are always detected, because curve, trend and reward to risk need both. Whether shorts are traded is a horizon setting: swing trades demand zones only (long only); intraday may trade both.

## 10. Ranking

Plans are ordered by score, highest first. Ties are broken in this order:

1. Higher leg-out volume relative to the average volume of the 20 bars before it.
2. Newer zone.
3. More timeframes with an overlapping zone of the same type.

Sector trend is not used in version 1: the available sector data covers too few stocks and too short a history.

## 11. Strategy parameters

Defaults, allowed ranges, largest single change, and who may change them (T1 = agents may change within bounds; T2 = agent proposal needs approval; LOCK = person only).

| Key | Meaning | Swing (1D) | Intraday (5M, 15M) | Range | Max step | Tier |
|---|---|---|---|---|---|---|
| `atr_period` | Bars in ATR | 14 | 14 | fixed | — | LOCK |
| `leg_min_body_ratio` | Leg: body ÷ range | 0.60 | 0.60 | 0.50–0.80 | 0.05 | T1 |
| `leg_min_atr_mult` | Leg: range ÷ ATR | 1.25 | 1.25 | 1.00–2.00 | 0.10 | T1 |
| `leg_in_min_atr_mult` | Leg-in only: range ÷ ATR | 0.75 | 0.75 | 0.50–1.25 | 0.05 | T2 |
| `base_max_body_ratio` | Base: body ÷ range | 0.50 | 0.50 | 0.30–0.60 | 0.05 | T1 |
| `base_max_atr_mult` | Base: range ÷ ATR | 1.00 | 1.00 | 0.50–1.50 | 0.10 | T1 |
| `min_base_candles` | Fewest base candles | 1 | 1 | 1–2 | 1 | T2 |
| `max_base_candles` | Most base candles | 5 | 12 | 3–12 | 1 | T2 |
| `scan_lookback_days` | Days searched for zones | 180 | 14 (5M) · 30 (15M) | 7–365 | 30 (swing) · 7 (intraday) | T2 |
| `max_zone_width_atr_mult` | Widest zone, in ATR | 1.5 | 1.5 | 0.5–3.0 | 0.25 | T1 |
| `max_zone_touches` | Touches allowed | 1 | 1 | 0–1 | 1 | T2 |
| `gap_min_pct` | Smallest gap out | 0.3% | 0.3% | 0.1–1.0% | 0.1 | T1 |
| `min_score` | Score needed to plan | 7 | 7 | 5–9 | 1 | T1 |
| `mid_curve_min_score` | Score needed mid-curve | 8 | 8 | 7–10 | 1 | T1 |
| `min_rr` | Lowest reward to risk | 2.0 | 2.0 | 1.5–3.0 | 0.5 | T2 |
| `curve_low` / `curve_high` | Curve thresholds | 0.33 / 0.67 | 0.33 / 0.67 | fixed | — | LOCK |
| `buffer_atr_mult` | Entry and stop buffer, in ATR | 0.05 | 0.05 | 0.02–0.20 | 0.02 | T1 |
| `max_stop_pct` | Largest stop distance | 5% | 5% | fixed | — | LOCK |
| `exit_mode` | Exit handling | trailing | trailing | trailing / fixed | — | LOCK |
| Patterns, edge method, score table, timeframes | Structure of the rules | — | — | fixed | — | LOCK |

Context timeframes use the same rules with their own limits: 1H — up to 8 base candles, 60 days; 1W — up to 4 base candles, 365 days.

## 12. No look-ahead

Every calculation uses only bars that had closed at the time being evaluated:

- A zone appears after its leg-out bar closes. The "second leg candle" in score item 1 counts only once that next bar has closed.
- Weekly bars are built only from completed weeks.
- Touches, breaks, curve, trend and reward to risk are recomputed as of each evaluation time.

## 13. Not in version 1

- Sector trend.
- Trading zones on 1H or 1W (they are context only).
- A late-day target squeeze for intraday trades.
- Agent proposals to change timeframes or trade type (planned; the timeframe set is LOCK until then).

## 14. Decisions (23 Nov 2026)

1. The source specification is the base; gaps are filled with the rules in sections 4, 6, 7 and 10.
2. Leg-in must be a leg candle. _Amended on 25 Nov 2026; see decision 10._
3. Reward to risk: hard minimum 2.0; 3.0 earns the full score.
4. ATR excludes the current bar.
5. The opposing zone for reward to risk may come from the setup or the context timeframe.
6. Trend is read from the most recently broken context zone.
7. Intraday trades zones on 5M (14 days) and 15M (30 days) with 1H context; swing trades 1D zones with 1W context.
8. All trades exit by trailing stop and expanding target; no fixed or partial exit.
9. The rules are strict together and may find few zones. The first build step counts zones on three symbols before anything is built on top; the thresholds in section 11 are the levers.
10. **25 Nov 2026.** The leg-in needs the body of a leg candle but only `leg_in_min_atr_mult` (0.75) of range; the leg-out rule is unchanged. Reason, measured on 245 stocks, daily bars, 180 days to 20 Nov 2026: the strict rule found 132 zones (0.54 per stock; 60% of stocks had none) and rejected 85% of the base-then-leg-out shapes for lacking a full leg before the base. The amended rule found 335 zones (1.37 per stock; 29% of stocks had none).
