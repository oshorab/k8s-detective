"""Run scenarios, record every trial, and summarize the results."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from pathlib import Path
from statistics import mean

from pydantic import BaseModel

from detective.agent import Investigation, InvestigationError
from detective.report import Category
from detective.scenarios import Scenario, grade


class Trial(BaseModel):
    scenario: str
    trial: int
    passed: bool
    expected_category: Category
    category: Category | None = None
    resource: str | None = None
    other_causes: list[str] = []
    confidence: str | None = None
    turns: int | None = None
    seconds: float | None = None
    cost_usd: float | None = None
    error: str | None = None


class EvalResult(BaseModel):
    started: str
    model: str
    trials_per_scenario: int
    stopped_early: bool = False
    trials: list[Trial] = []

    @property
    def cost_usd(self) -> float:
        return sum(trial.cost_usd or 0 for trial in self.trials)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(self.model_dump_json(indent=2) + "\n")


def record(scenario: Scenario, number: int, outcome: Investigation | InvestigationError) -> Trial:
    base = {
        "scenario": scenario.name,
        "trial": number,
        "expected_category": scenario.expected.category,
    }
    if isinstance(outcome, InvestigationError):
        # A run that ends without an answer counts as wrong, not as missing.
        return Trial(**base, passed=False, cost_usd=outcome.cost_usd, error=str(outcome))
    found = outcome.diagnosis
    return Trial(
        **base,
        passed=grade(scenario, found).passed,
        category=found.category,
        resource=found.resource and f"{found.resource.kind}/{found.resource.name}",
        other_causes=[
            f"{cause.category} on {cause.resource.kind}/{cause.resource.name}"
            for cause in found.other_causes
        ],
        confidence=found.confidence,
        turns=outcome.turns,
        seconds=outcome.seconds,
        cost_usd=outcome.cost_usd,
    )


def run(
    scenarios: Iterable[Scenario],
    *,
    model: str,
    trials: int,
    max_total_usd: float,
    prepare: Callable[[Scenario], None],
    investigate: Callable[[Scenario], Investigation],
    on_trial: Callable[[Trial, EvalResult], None] = lambda trial, result: None,
) -> EvalResult:
    """Run each scenario once per round, so stopping early still covers them evenly."""
    chosen = list(scenarios)
    result = EvalResult(
        started=datetime.now(UTC).isoformat(timespec="seconds"),
        model=model,
        trials_per_scenario=trials,
    )
    for number in range(1, trials + 1):
        for scenario in chosen:
            if result.cost_usd >= max_total_usd:
                result.stopped_early = True
                return result
            prepare(scenario)
            try:
                outcome: Investigation | InvestigationError = investigate(scenario)
            except InvestigationError as exc:
                outcome = exc
            trial = record(scenario, number, outcome)
            result.trials.append(trial)
            on_trial(trial, result)
    return result


class Row(BaseModel):
    scenario: str
    passed: int
    trials: int
    turns: float | None
    seconds: float | None
    cost_usd: float | None


def _average(values: Iterable[float | None]) -> float | None:
    known = [value for value in values if value is not None]
    return mean(known) if known else None


def _row(name: str, trials: list[Trial]) -> Row:
    return Row(
        scenario=name,
        passed=sum(trial.passed for trial in trials),
        trials=len(trials),
        turns=_average(trial.turns for trial in trials),
        seconds=_average(trial.seconds for trial in trials),
        cost_usd=_average(trial.cost_usd for trial in trials),
    )


def summarize(result: EvalResult) -> tuple[list[Row], Row]:
    names = dict.fromkeys(trial.scenario for trial in result.trials)
    rows = [_row(name, [t for t in result.trials if t.scenario == name]) for name in names]
    return rows, _row("Total", result.trials)
