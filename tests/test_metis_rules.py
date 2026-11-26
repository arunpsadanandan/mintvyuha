"""Metis's coded rules: the retrieval order, pruning of diagnoses, and the checks on every change
(FSD KB-007, AGT-060 to AGT-066, AGT-070). No database and no model."""
from mintvyuha.agents.metis import Change, Diagnosis, Level1, check_changes, prune_diagnoses, retrieval_plan
from mintvyuha.engine.variables import Variable

KNOWN = {"FND-001", "OUT-001", "OUT-004"}


def variable(id="swing.target_r", tier="T2", low=1.5, high=4.0, step=0.5, current=2.0):
    return Variable(id, "framework", id.split(".")[1], "swing", "Initial target", "Entry", "R", tier, low, high,
                    step, 0, current, current)


REGISTRY = {"swing.target_r": variable(), "swing.capital": variable("swing.capital", "LOCK", None, None, None, 1e6)}


def diagnosis(name, score, evidence=("FND-001",)):
    return Diagnosis(name=name, claim="c", evidence=list(evidence), score=score)


def change(**kw):
    base = {"diagnosis": "regime_shift", "variable_id": "swing.target_r", "new_value": 2.5, "applies_when": "high volatility",
            "revert_when": "volatility back to normal", "claim": "c", "evidence": ["OUT-001"], "score": 0.6}
    return Change(**{**base, **kw})


KEPT = [{"name": "regime_shift"}, {"name": "random_variance"}]


def test_retrieval_follows_the_fixed_order_and_asks_once_per_variable():
    plan = retrieval_plan({"strategy_key": "any_strategy", "summary": "stops hit"}, "high_volatility",
                          [{"id": "a.x", "label": "X"}, {"id": "a.y", "label": "Y"}])
    assert [p["step"][:1] for p in plan] == ["1", "2", "3", "4", "4"]
    assert [p.get("record_type") for p in plan] == ["incident", "market_event", "research_finding", None, None]
    assert plan[2]["regime"] == "high_volatility" and plan[3]["variable_id"] == "a.x" and "regime" not in plan[3]


def test_the_two_fixed_diagnoses_are_always_in_the_tree_and_the_best_two_survive():
    nodes, kept = prune_diagnoses([diagnosis("Stop Too Tight", 0.8), diagnosis("regime shift", 0.6),
                                   diagnosis("threshold_too_low", 0.3)], KNOWN)
    assert {n["name"] for n in nodes} >= {"regime_shift", "random_variance", "stop_too_tight"}
    assert [d["name"] for d in kept] == ["stop_too_tight", "regime_shift"]
    assert {n["name"]: n["status"] for n in nodes}["threshold_too_low"] == "pruned"


def test_a_diagnosis_citing_nothing_real_is_pruned_and_invented_ids_are_dropped():
    nodes, kept = prune_diagnoses([diagnosis("regime_shift", 0.9, ["FND-001", "FND-999"]),
                                   diagnosis("market_event", 0.95, ["EVT-777"]),
                                   diagnosis("random_variance", 0.2, [])], KNOWN)
    by = {n["name"]: n for n in nodes}
    assert by["regime_shift"]["evidence"] == ["FND-001"] and by["regime_shift"]["ids_dropped"] == 1
    assert by["market_event"]["status"] == "pruned" and "no record" in by["market_event"]["reason"]
    assert [d["name"] for d in kept] == ["regime_shift", "random_variance"]      # needs no evidence, leads to Hold


def test_the_beam_widens_once_when_the_top_two_are_too_close():
    close = [diagnosis("a", 0.80), diagnosis("b", 0.78), diagnosis("regime_shift", 0.5), diagnosis("random_variance", 0.1, [])]
    assert len(prune_diagnoses(close, KNOWN)[1]) == 3
    apart = [diagnosis("a", 0.80), diagnosis("b", 0.60), diagnosis("regime_shift", 0.5), diagnosis("random_variance", 0.1, [])]
    assert len(prune_diagnoses(apart, KNOWN)[1]) == 2


def test_a_change_within_every_rule_survives_and_hold_is_always_a_leaf():
    leaves = check_changes([change()], KEPT, REGISTRY, KNOWN)
    good = leaves[0]
    assert good["status"] == "kept" and (good["current"], good["tier"], good["max_step"]) == (2.0, "T2", 0.5)
    assert [(l["kind"], l["diagnosis"]) for l in leaves[1:]] == [("hold", "regime_shift"), ("hold", "random_variance")]


def test_each_broken_rule_prunes_the_change_with_its_reason():
    cases = {"larger than the allowed step": change(new_value=3.5),
             "outside the allowed range": change(new_value=9.0),
             "not a variable an agent may propose": change(variable_id="swing.capital"),
             "not a variable": change(variable_id="made.up"),
             "current value": change(new_value=2.0),
             "no record": change(evidence=["OUT-999"]),
             "when it applies": change(revert_when=""),
             "did not survive": change(diagnosis="threshold_too_low"),
             "never to a change": change(diagnosis="random_variance")}
    for words, c in cases.items():
        leaf = check_changes([c], KEPT, {"swing.target_r": variable()}, KNOWN)[0]
        assert leaf["status"] == "pruned" and words in leaf["reason"], (words, leaf["reason"])


def test_no_more_than_three_changes_per_diagnosis():
    leaves = check_changes([change(new_value=v) for v in (2.5, 1.5, 2.25, 1.75)], KEPT, REGISTRY, KNOWN)
    assert [l["status"] for l in leaves[:4]] == ["kept", "kept", "kept", "pruned"]


def test_scores_and_names_from_a_model_are_tidied_not_refused():
    out = Level1(diagnoses=[{"name": "Regime-Shift", "claim": "c", "score": "1.4"}])
    assert out.diagnoses[0].name == "regime_shift" and out.diagnoses[0].score == 1.0
