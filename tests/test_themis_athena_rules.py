"""Themis's scoring arithmetic and Athena's pick (FSD AGT-071 to AGT-075, AGT-080, AGT-081). No database, no model."""
from mintvyuha.agents.athena import decision_text, pick
from mintvyuha.agents.themis import PartScores, judge, only_other_regime, total

RECORDS = {"A": {"regime": "high_volatility"}, "B": {"regime": "trend_up"}, "C": {"regime": "any"}}


def parts(option, es=0.8, rf=0.8, contra=0.1, risk=0.3):
    return PartScores(option=option, evidence_support=es, regime_fit=rf, contradiction=contra, risk=risk)


def change(option, evidence=("A",), new=2.5):
    return {"option": option, "kind": "change", "variable_id": "swing.target_r", "current": 2.0, "new_value": new,
            "low": 1.5, "high": 4.0, "max_step": 0.5, "tier": "T2", "evidence": list(evidence), "claim": "c",
            "applies_when": "In high volatility.", "revert_when": "Volatility is normal."}


HOLD = {"option": "HOLD", "kind": "hold", "claim": "make no change", "evidence": []}


def test_the_weights_add_support_and_fit_and_subtract_contradiction_and_risk():
    assert total(parts("X")) == 0.8                                   # 0.28 + 0.20 + 0.18 + 0.14
    assert total(parts("X", 1, 1, 0, 0)) == 1.0 and total(parts("X", 0, 0, 1, 1)) == 0.0


def test_evidence_only_from_another_regime_caps_the_score():
    assert only_other_regime(["B"], RECORDS, "high_volatility") and not only_other_regime(["B", "C"], RECORDS, "high_volatility")
    judged = judge([change("C1", ["B"]), HOLD], {"C1": parts("C1"), "HOLD": parts("HOLD", 0.2, 0.5, 0.5, 0.2)},
                   RECORDS, "high_volatility")
    c1 = next(o for o in judged if o["option"] == "C1")
    assert c1["themis_score"] == 0.5 and "another regime" in c1["reason"] and c1["status"] == "kept"


def test_changes_below_half_are_pruned_and_an_unscored_option_counts_as_zero():
    judged = judge([change("C1"), change("C2"), HOLD], {"C1": parts("C1", 0.2, 0.2, 0.9, 0.9), "HOLD": parts("HOLD")},
                   RECORDS, "high_volatility")
    by = {o["option"]: o for o in judged}
    assert by["C1"]["status"] == "pruned" and by["C2"]["reason"] == "Themis gave no score" and by["HOLD"]["status"] == "kept"


def test_ties_go_to_hold_then_to_the_smaller_change():
    same = {"C1": parts("C1"), "C2": parts("C2"), "HOLD": parts("HOLD")}
    judged = judge([change("C1", new=2.5), change("C2", new=2.25), HOLD], same, RECORDS, "high_volatility")
    assert [o["option"] for o in judged] == ["HOLD", "C2", "C1"]


def test_athena_picks_the_best_change_only_if_it_beats_hold_by_the_margin():
    scored = lambda c, h: judge([change("C1"), HOLD], {"C1": parts("C1", es=c), "HOLD": parts("HOLD", es=h)}, RECORDS, "high_volatility")
    best, hold, margin, why = pick(scored(0.9, 0.3))
    assert best["option"] == "C1" and margin == 0.21 and why is None
    best, hold, margin, why = pick(scored(0.9, 0.7))
    assert best is None and margin == 0.07 and "below the 0.1 needed" in why
    best, _, _, why = pick(judge([change("C1"), HOLD], {"C1": parts("C1", 0.1, 0.1, 1, 1), "HOLD": parts("HOLD")}, RECORDS, "x"))
    assert best is None and "no change scored" in why


def test_the_decision_text_comes_from_the_template():
    c = {**change("C1"), "themis_score": 0.8}
    text = decision_text(c, "high_volatility", 0.31)
    assert text.startswith("Change swing.target_r from 2 to 2.5 (allowed 1.5 to 4, largest step 0.5, tier T2).")
    assert "Evidence: A." in text and "0.31 above Hold" in text and "open trades are not changed" in text
