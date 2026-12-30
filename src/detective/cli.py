"""The detective command."""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

from dotenv import load_dotenv
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from detective import evals, fixes, scenarios
from detective.agent import Event, Investigation, InvestigationError, investigate
from detective.aws_failures import TerraformError
from detective.aws_tools import AwsError
from detective.config import DEFAULT_MODEL, ROOT, RUNS_DIR, Limits
from detective.fixes import FixError
from detective.kubectl import KubectlError
from detective.report import Category, Diagnosis, ProposedFix
from detective.runlog import RunLog
from detective.scenarios import Grade, Scenario, ScenarioError

console = Console()


class UsageError(RuntimeError):
    pass


def _require_api_key() -> None:
    # Without this check the SDK could fall back to a personal Claude login.
    if not os.environ.get("ANTHROPIC_API_KEY"):
        raise UsageError(
            "ANTHROPIC_API_KEY is not set. Copy .env.example to .env and add your key "
            "from the Claude Console."
        )


def _get_scenario(name: str) -> Scenario:
    available = scenarios.load_all()
    if name not in available:
        raise UsageError(f"unknown scenario {name!r}. Choose from: {', '.join(available)}")
    return available[name]


def _show_event(event: Event) -> None:
    if event.type == "tool_call":
        args = " ".join(f"{key}={value}" for key, value in event.data["input"].items())
        console.print(f"  [cyan]{event.data['tool']}[/] {escape(args)}")
    elif event.data["is_error"]:
        console.print(f"  [yellow]tool error:[/] {escape(event.data['output'][:200])}")


def _fix_text(fix: ProposedFix) -> str:
    if fix.patch is None:
        return fix.manual_steps or "No patch proposed."
    return f"# patch {fix.patch.target.kind}/{fix.patch.target.name}\n{fix.patch.yaml.strip()}"


def _show_diagnosis(result: Investigation) -> None:
    found = result.diagnosis
    where = "none"
    if found.resource is not None:
        where = f"{found.resource.kind}/{found.resource.name} in {found.resource.namespace}"
    others = "".join(
        f"\n  - {cause.category} on {escape(f'{cause.resource.kind}/{cause.resource.name}')}: "
        f"{escape(cause.explanation)}"
        for cause in found.other_causes
    )
    if others:
        others = f"[bold]Also has to be fixed[/]{others}\n\n"
    evidence = "\n".join(
        f"  - {escape(item.finding)} [dim]({escape(item.source)})[/]" for item in found.evidence
    )
    console.print(
        Panel(
            f"{escape(found.root_cause)}\n\n"
            f"[bold]Category[/]    {found.category}\n"
            f"[bold]Resource[/]    {escape(where)}\n"
            f"[bold]Confidence[/]  {found.confidence}\n\n"
            f"{others}"
            f"[bold]Evidence[/]\n{evidence}\n\n"
            f"[bold]Proposed fix (not applied)[/]\n{escape(found.proposed_fix.summary)}\n\n"
            f"{escape(_fix_text(found.proposed_fix))}",
            title="Diagnosis",
            expand=False,
        )
    )
    cost = "unknown" if result.cost_usd is None else f"${result.cost_usd:.4f}"
    console.print(
        f"{result.turns} turns, {result.seconds:.0f}s, estimated cost {cost}, {result.model}"
    )


def _expected_text(scenario: Scenario) -> str:
    return ", and ".join(str(cause) for cause in scenario.expected.causes)


def _show_grade(scenario: Scenario, grade: Grade) -> None:
    def mark(ok: bool) -> str:
        return "[green]correct[/]" if ok else "[red]wrong[/]"

    console.print(
        f"Category: {mark(grade.category_correct)}\n"
        f"Resource: {mark(grade.resource_correct)}\n"
        f"Number of causes: {mark(grade.count_correct)}\n"
        f"Expected: {_expected_text(scenario)}"
    )


def _investigate(args: argparse.Namespace, symptom: str, namespace: str, log: RunLog):
    def on_event(event: Event) -> None:
        log.event(event)
        _show_event(event)

    console.print(f"[bold]Symptom:[/] {escape(symptom)}")
    limits = Limits(max_turns=args.max_turns, max_budget_usd=args.max_budget)
    return asyncio.run(
        investigate(symptom, namespace, model=args.model, limits=limits, on_event=on_event)
    )


def cmd_investigate(args: argparse.Namespace) -> int:
    _require_api_key()
    log = RunLog("investigate")
    try:
        result = _investigate(args, args.symptom, args.namespace, log)
    except InvestigationError as exc:
        log.failure(str(exc), symptom=args.symptom)
        raise
    log.result(result, symptom=args.symptom)
    _show_diagnosis(result)
    console.print(f"[dim]Run saved to {log.directory.relative_to(ROOT)}[/]")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    table = Table("Scenario", "Failure", "Expected answer")
    for scenario in scenarios.load_all().values():
        table.add_row(scenario.name, scenario.title, _expected_text(scenario))
    console.print(table)
    return 0


def _break(scenario: Scenario) -> None:
    with console.status("Resetting the sample app to healthy"):
        scenarios.reset()
    with console.status("Applying the failure"):
        scenarios.apply_break(scenario)


def _run_scenario(args: argparse.Namespace, scenario: Scenario) -> tuple[Investigation, RunLog]:
    """Investigate a scenario that is already broken, and save the graded result."""
    log = RunLog(scenario.name)
    try:
        result = _investigate(args, scenario.symptom, scenarios.APP_NAMESPACE, log)
    except InvestigationError as exc:
        log.failure(str(exc), scenario=scenario.name)
        raise
    grade = scenarios.grade(scenario, result.diagnosis)
    log.result(result, scenario=scenario.name, passed=grade.passed, grade=grade.model_dump())
    return result, log


def cmd_run(args: argparse.Namespace) -> int:
    scenario = _get_scenario(args.name)
    _require_api_key()
    _break(scenario)
    result, log = _run_scenario(args, scenario)
    grade = scenarios.grade(scenario, result.diagnosis)
    _show_diagnosis(result)
    _show_grade(scenario, grade)
    console.print(
        f"[dim]Run saved to {log.directory.relative_to(ROOT)}. The app is still broken; "
        "restore it with: uv run detective scenario reset[/]"
    )
    return 0 if grade.passed else 1


def _show_results(result: evals.EvalResult) -> None:
    def cells(row: evals.Row) -> list[str]:
        return [
            row.scenario,
            f"{row.passed}/{row.trials}",
            "-" if row.turns is None else f"{row.turns:.1f}",
            "-" if row.seconds is None else f"{row.seconds:.0f}s",
            "-" if row.cost_usd is None else f"${row.cost_usd:.3f}",
        ]

    rows, total = evals.summarize(result)
    table = Table("Scenario", "Correct", "Avg turns", "Avg time", "Avg cost", show_footer=True)
    for column, footer in zip(table.columns, cells(total), strict=True):
        column.footer = footer
    for row in rows:
        table.add_row(*cells(row))
    console.print(table)
    console.print(f"{result.model}, estimated total cost ${result.cost_usd:.2f}")
    for trial in result.trials:
        if not trial.passed:
            causes = [f"{trial.category} on {trial.resource}", *trial.other_causes]
            answer = trial.error or f"answered {', and '.join(causes)}"
            console.print(f"[red]wrong:[/] {trial.scenario} #{trial.trial}: {escape(answer)}")
    if result.stopped_early:
        console.print("[yellow]Stopped early: reached --max-total.[/]")


def cmd_eval(args: argparse.Namespace) -> int:
    chosen = [_get_scenario(name) for name in args.scenario or scenarios.load_all()]
    _require_api_key()
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    path = args.output or RUNS_DIR / f"eval-{stamp}.json"

    def on_trial(trial: evals.Trial, so_far: evals.EvalResult) -> None:
        so_far.save(path)
        mark = "[green]correct[/]" if trial.passed else "[red]wrong[/]"
        console.print(f"{trial.scenario} #{trial.trial}: {mark}\n")

    result = evals.run(
        chosen,
        model=args.model,
        trials=args.trials,
        max_total_usd=args.max_total,
        prepare=_break,
        investigate=lambda scenario: _run_scenario(args, scenario)[0],
        on_trial=on_trial,
    )
    with console.status("Resetting the sample app to healthy"):
        scenarios.reset()
    result.save(path)
    _show_results(result)
    console.print(f"[dim]Results saved to {path}[/]")
    return 0 if result.trials and all(trial.passed for trial in result.trials) else 1


def cmd_break(args: argparse.Namespace) -> int:
    scenario = _get_scenario(args.name)
    _break(scenario)
    console.print(f"Applied {scenario.name}. Symptom: {escape(scenario.symptom)}")
    return 0


def cmd_reset(args: argparse.Namespace) -> int:
    with console.status("Resetting the sample app to healthy"):
        scenarios.reset()
    console.print("The sample app is healthy.")
    return 0


def _latest_run() -> Path:
    runs = sorted(path.parent for path in RUNS_DIR.glob("*/result.json"))
    if not runs:
        raise UsageError("no saved runs yet. Start with: uv run detective scenario run NAME")
    return runs[-1]


def _load_run(directory: Path) -> tuple[dict, Diagnosis]:
    try:
        record = json.loads((directory / "result.json").read_text())
        # Runs saved before there could be several causes don't have the field.
        return record, Diagnosis.model_validate({"other_causes": [], **record["diagnosis"]})
    except FileNotFoundError as exc:
        raise UsageError(f"{directory} has no result.json") from exc
    except (KeyError, ValueError) as exc:
        raise UsageError(f"{directory} has no usable diagnosis") from exc


def _approved() -> bool:
    # Only a person at a terminal can approve. A piped "y" does not count.
    if not sys.stdin.isatty():
        raise UsageError("apply needs a person at an interactive terminal")
    return console.input("Type [bold]y[/] to apply this change: ").strip() == "y"


def _show_diff(diff: str) -> None:
    colors = {"+": "green", "-": "red"}
    for line in diff.splitlines()[2:]:
        console.print(f"  {line}", style=colors.get(line[:1]), markup=False, highlight=False)


def cmd_apply(args: argparse.Namespace) -> int:
    directory = args.run or _latest_run()
    record, diagnosis = _load_run(directory)
    if diagnosis.category == Category.no_fault:
        raise UsageError("that run found nothing wrong, so there is nothing to apply")
    console.print(f"[bold]Root cause:[/] {escape(diagnosis.root_cause)}")
    console.print(f"[bold]Fix:[/] {escape(diagnosis.proposed_fix.summary)}\n")
    plan = fixes.plan(diagnosis.proposed_fix)
    console.print(f"[bold]{escape(plan.resource)}[/] in {escape(plan.namespace)}")
    _show_diff(plan.diff)
    if not _approved():
        console.print("Nothing was changed.")
        return 1
    fixes.apply(plan)
    # For a seeded scenario, also repeat the request that was failing.
    symptom_gone = scenarios.request_succeeds if record.get("scenario") else None
    with console.status("Applied. Checking that the problem is gone"):
        remaining = fixes.verify(plan.namespace, symptom_gone)
    outcome = {"resource": plan.resource, "diff": plan.diff, "remaining_problems": remaining}
    (directory / "fix.json").write_text(json.dumps(outcome, indent=2) + "\n")
    if remaining:
        console.print("[red]Applied, but the problem is not fixed:[/]")
        for problem in remaining:
            console.print(f"  - {escape(problem)}")
        console.print("Stopping here. Nothing else will be changed.")
        return 1
    console.print("[green]Fixed.[/] Pods are ready, services have endpoints, requests succeed.")
    return 0


def cmd_mcp(args: argparse.Namespace) -> int:
    from detective.mcp_server import main as serve

    serve()
    return 0


def build_parser() -> argparse.ArgumentParser:
    defaults = Limits()
    agent = argparse.ArgumentParser(add_help=False)
    agent.add_argument("--model", default=os.environ.get("DETECTIVE_MODEL") or DEFAULT_MODEL)
    agent.add_argument("--max-turns", type=int, default=defaults.max_turns)
    agent.add_argument("--max-budget", type=float, default=defaults.max_budget_usd, metavar="USD")

    parser = argparse.ArgumentParser(prog="detective", description=__doc__)
    commands = parser.add_subparsers(required=True, metavar="command")

    ask = commands.add_parser("investigate", parents=[agent], help="diagnose a symptom")
    ask.add_argument("symptom")
    ask.add_argument("--namespace", default="shop")
    ask.set_defaults(func=cmd_investigate)

    group = commands.add_parser("scenario", help="run seeded failures").add_subparsers(
        required=True, metavar="action"
    )
    group.add_parser("list", help="list scenarios").set_defaults(func=cmd_list)
    run = group.add_parser("run", parents=[agent], help="break the app, diagnose and grade")
    run.add_argument("name")
    run.set_defaults(func=cmd_run)
    brk = group.add_parser("break", help="break the app without calling Claude")
    brk.add_argument("name")
    brk.set_defaults(func=cmd_break)
    group.add_parser("reset", help="make the app healthy again").set_defaults(func=cmd_reset)

    evaluate = commands.add_parser("eval", parents=[agent], help="run and grade every scenario")
    evaluate.add_argument("--scenario", action="append", help="only this one (repeatable)")
    evaluate.add_argument("--trials", type=int, default=1, help="runs per scenario")
    evaluate.add_argument("--max-total", type=float, default=5.0, metavar="USD")
    evaluate.add_argument("--output", type=Path, help="where to save the results JSON")
    evaluate.set_defaults(func=cmd_eval)

    fix = commands.add_parser("apply", help="review and apply the fix from a saved run")
    fix.add_argument("run", nargs="?", type=Path, help="a folder in runs/ (default: the latest)")
    fix.set_defaults(func=cmd_apply)

    commands.add_parser("mcp", help="serve the read-only tools over MCP").set_defaults(func=cmd_mcp)
    return parser


def main() -> None:
    load_dotenv(ROOT / ".env")
    args = build_parser().parse_args()
    try:
        sys.exit(args.func(args))
    except (
        UsageError,
        KubectlError,
        ScenarioError,
        InvestigationError,
        FixError,
        AwsError,
        TerraformError,
    ) as exc:
        Console(stderr=True).print(f"[red]error:[/] {escape(str(exc))}")
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
