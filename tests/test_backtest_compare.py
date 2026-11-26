"""Comparing a tested change with its baseline, and the pass rule (FSD AGT-074). Pure code."""
from datetime import date

from mintvyuha.engine.compare import compare, describe, passes
from mintvyuha.engine.regime import MIN_SESSIONS, label_sessions

WINDOW = date(2026, 10, 1)
EARLY, LATE = date(2026, 9, 10), date(2026, 10, 10)
REGIMES = {EARLY: "sideways", LATE: "high_volatility"}


def trades(day, results):
    return [{"entry_date": day, "pnl_r": r} for r in results]


def test_trades_are_split_into_held_out_in_sample_and_regime():
    c = compare(trades(EARLY, [-1, -1, 2, -1]) + trades(LATE, [-1, -1]), trades(EARLY, [-1, 2, 2, -1]) + trades(LATE, [-1]),
                WINDOW, REGIMES)
    assert c["held_out"]["baseline"] == {"trades": 4, "win_rate_pct": 25.0, "expectancy_r": -0.25}
    assert c["held_out"]["variant"]["expectancy_r"] == 0.5 and c["held_out"]["change_r"] == 0.75
    assert c["in_sample"]["baseline"]["trades"] == 2 and c["in_sample"]["variant"]["trades"] == 1
    assert [r["segment"] for r in c["regimes"]] == ["high_volatility", "sideways"]
    assert c["overall"]["baseline"]["trades"] == 6


def held(before, after, late_before=(), late_after=()):
    return compare(trades(EARLY, before) + trades(LATE, late_before), trades(EARLY, after) + trades(LATE, late_after),
                   WINDOW, REGIMES)


def test_a_clear_held_out_gain_with_no_regime_hurt_passes():
    assert passes(held([-1] * 6, [-1, -1, -1, -1, 1, 1])) == (True, [])


def test_too_few_held_out_trades_cannot_be_judged():
    ok, reasons = passes(held([-1] * 3, [2] * 3))
    assert not ok and "too few held-out trades" in reasons[0]


def test_a_gain_below_the_threshold_is_refused():
    ok, reasons = passes(held([-1.0] * 6, [-1.0] * 5 + [-0.8]))          # +0.033R
    assert not ok and "at least +0.05R is needed" in reasons[0]


def test_a_regime_made_clearly_worse_is_refused_even_with_a_held_out_gain():
    ok, reasons = passes(held([-1] * 6, [1] * 6, late_before=[0.5] * 5, late_after=[-0.5] * 5))
    assert not ok and "regime high_volatility got worse by -1.000R" in reasons[0]
    assert passes(held([-1] * 6, [1] * 6, late_before=[0.5] * 2, late_after=[-0.5] * 2))[0]   # too few there to count


def test_sessions_are_labelled_only_once_there_is_enough_history():
    days = [{"day": date(2026, 1, 1 + i) if i < 31 else date(2026, 2, i - 30), "move_pct": 0.05 if i % 2 else -0.05,
             "level": 100.0} for i in range(40)]
    labels = label_sessions(days)
    assert len(labels) == 40 - (MIN_SESSIONS - 1) and days[0]["day"] not in labels and set(labels.values()) == {"sideways"}


def test_a_tested_change_is_described_with_its_numbers_and_the_verdict():
    result = {"change": {"variable_id": "swing.target_r", "new_value": 2.5}, "period": {"from": "2026-09-01", "to": "2026-10-30"},
              "comparison": held([-1] * 6, [-1, -1, -1, -1, 1, 1])}
    text = describe(result)
    assert text.startswith("Measured by backtest, 2026-09-01 to 2026-10-30: changing swing.target_r to 2.5.")
    assert "held-out (before the review window): -1.00R over 6 trades before, -0.33R over 6 after (+0.67R)" in text
    assert text.endswith("It passed the test rule.")
    refused = describe({**result, "comparison": held([-1] * 3, [2] * 3)})
    assert "It was refused: too few held-out trades" in refused
