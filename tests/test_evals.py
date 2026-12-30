from __future__ import annotations

from detective import evals, scenarios
from detective.agent import Investigation, InvestigationError

ALL = scenarios.load_all()
PAIR = [ALL["selector-mismatch"], ALL["crash-loop-env"]]


def run_eval(investigate, *, trials=2, max_total_usd=10.0):
    order: list[str] = []
    result = evals.run(
        PAIR,
        model="m",
        trials=trials,
        max_total_usd=max_total_usd,
        prepare=lambda scenario: order.append(scenario.name),
        investigate=investigate,
    )
    return result, order


def answer(diagnosis, cost=0.5):
    return Investigation(diagnosis=diagnosis, model="m", turns=4, seconds=2.0, cost_usd=cost)


def test_results_are_graded_and_summarized(make_diagnosis):
    diagnosis = make_diagnosis("selector_mismatch", "Service", "checkout")
    result, order = run_eval(lambda scenario: answer(diagnosis))
    assert order == ["selector-mismatch", "crash-loop-env"] * 2
    rows, total = evals.summarize(result)
    assert [(row.scenario, row.passed, row.trials) for row in rows] == [
        ("selector-mismatch", 2, 2),
        ("crash-loop-env", 0, 2),
    ]
    assert (total.passed, total.trials, total.turns, total.cost_usd) == (2, 4, 4, 0.5)


def test_a_run_without_an_answer_counts_as_wrong_and_the_eval_continues():
    def fail(scenario):
        raise InvestigationError("ran out of turns", 0.25)

    result, _ = run_eval(fail, trials=1)
    assert [trial.passed for trial in result.trials] == [False, False]
    assert result.cost_usd == 0.5


def test_every_cause_is_recorded(make_diagnosis):
    other = ("network_policy", "NetworkPolicy", "x")
    several = make_diagnosis("env_config", "Deployment", "checkout", others=[other])
    trial = evals.record(ALL["two-faults"], 1, answer(several))
    assert (trial.resource, trial.other_causes, trial.passed) == (
        "Deployment/checkout",
        ["network_policy on NetworkPolicy/x"],
        False,
    )
    nothing = evals.record(ALL["nothing-wrong"], 1, answer(make_diagnosis("no_fault", None)))
    assert nothing.passed and nothing.resource is None


def test_the_total_spend_cap_stops_the_eval(make_diagnosis):
    diagnosis = make_diagnosis("selector_mismatch", "Service", "checkout")
    result, order = run_eval(lambda scenario: answer(diagnosis), max_total_usd=1.0)
    assert len(order) == len(result.trials) == 2
    assert result.stopped_early


def test_results_round_trip_through_json(tmp_path, make_diagnosis):
    result, _ = run_eval(lambda s: answer(make_diagnosis("dns", "ConfigMap", "coredns")))
    path = tmp_path / "out" / "eval.json"
    result.save(path)
    assert evals.EvalResult.model_validate_json(path.read_text()) == result
