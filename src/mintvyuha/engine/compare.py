"""Compare a backtest of a proposed change with the baseline, and decide whether it passes (FSD AGT-074).

Pure functions over two lists of closed trades, each {"entry_date": date, "pnl_r": float}.
  held-out   trades entered before the review window: the agents never saw them when they diagnosed
  in-sample  trades entered inside the review window
Results are also split by the market regime on each trade's entry day.
"""
from mintvyuha.config import AGENTS


def _stats(trades: list[dict]) -> dict:
    n = len(trades)
    wins = sum(1 for t in trades if t["pnl_r"] > 0)
    return {"trades": n, "win_rate_pct": round(100 * wins / n, 1) if n else None,
            "expectancy_r": round(sum(t["pnl_r"] for t in trades) / n, 3) if n else None}


def _pair(name: str, baseline: list[dict], variant: list[dict]) -> dict:
    b, v = _stats(baseline), _stats(variant)
    change = None if b["expectancy_r"] is None or v["expectancy_r"] is None else round(v["expectancy_r"] - b["expectancy_r"], 3)
    return {"segment": name, "baseline": b, "variant": v, "change_r": change}


def compare(baseline: list[dict], variant: list[dict], window_start, regimes: dict) -> dict:
    """Baseline against variant: overall, held-out, in-sample, and by regime of the entry day."""
    held = lambda trades: [t for t in trades if t["entry_date"] < window_start]
    seen = lambda trades: [t for t in trades if t["entry_date"] >= window_start]
    by_regime = lambda trades, r: [t for t in trades if regimes.get(t["entry_date"], "unknown") == r]
    labels = sorted({regimes.get(t["entry_date"], "unknown") for t in baseline + variant})
    return {"window_start": window_start,
            "overall": _pair("overall", baseline, variant),
            "held_out": _pair("held-out (before the review window)", held(baseline), held(variant)),
            "in_sample": _pair("in-sample (the review window)", seen(baseline), seen(variant)),
            "regimes": [_pair(r, by_regime(baseline, r), by_regime(variant, r)) for r in labels]}


def passes(comparison: dict) -> tuple[bool, list[str]]:
    """The pass rule: enough held-out trades, a held-out gain that clears the threshold, and no regime made
    clearly worse. Returns (passed, every reason it did not)."""
    a = AGENTS
    need, gain, limit = a["backtest_min_trades"], a["backtest_min_gain_r"], a["backtest_regime_limit_r"]
    held, reasons = comparison["held_out"], []
    if held["baseline"]["trades"] < need or held["variant"]["trades"] < need:
        reasons.append(f"too few held-out trades to judge ({held['baseline']['trades']} before, "
                       f"{held['variant']['trades']} after; {need} needed)")
    elif held["change_r"] < gain:
        reasons.append(f"held-out expectancy changed by {held['change_r']:+.3f}R; at least {gain:+.2f}R is needed")
    for r in comparison["regimes"]:
        if min(r["baseline"]["trades"], r["variant"]["trades"]) >= need and r["change_r"] < -limit:
            reasons.append(f"regime {r['segment']} got worse by {r['change_r']:+.3f}R; the limit is -{limit:.2f}R")
    return not reasons, reasons


def describe(result: dict) -> str:
    """A tested change in plain words, for research memory: what was measured, and whether it passed."""
    c, change, period = result["comparison"], result["change"], result["period"]
    ok, reasons = passes(c)

    def line(s: dict) -> str:
        b, v = s["baseline"], s["variant"]
        if b["expectancy_r"] is None or v["expectancy_r"] is None:
            return f"{s['segment']}: {b['trades']} trades before, {v['trades']} after"
        return (f"{s['segment']}: {b['expectancy_r']:+.2f}R over {b['trades']} trades before, "
                f"{v['expectancy_r']:+.2f}R over {v['trades']} after ({s['change_r']:+.2f}R)")
    return (f"Measured by backtest, {period['from']} to {period['to']}: changing {change['variable_id']} to "
            f"{change['new_value']:g}. " + ". ".join(line(s) for s in [c["overall"], c["held_out"], *c["regimes"]]) + ". "
            + ("It passed the test rule." if ok else "It was refused: " + "; ".join(reasons) + "."))
