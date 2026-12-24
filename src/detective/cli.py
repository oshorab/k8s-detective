"""The detective command."""

from __future__ import annotations

import argparse
import asyncio
import os
import sys

from dotenv import load_dotenv
from rich.console import Console
from rich.markup import escape
from rich.panel import Panel
from rich.table import Table

from detective import scenarios
from detective.agent import Event, Investigation, InvestigationError, investigate
from detective.config import DEFAULT_MODEL, ROOT, Limits
from detective.kubectl import KubectlError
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


def _show_diagnosis(result: Investigation) -> None:
    found = result.diagnosis
    where = f"{found.resource.kind}/{found.resource.name} in {found.resource.namespace}"
    evidence = "\n".join(
        f"  - {escape(item.finding)} [dim]({escape(item.source)})[/]" for item in found.evidence
    )
    console.print(
        Panel(
            f"{escape(found.root_cause)}\n\n"
            f"[bold]Category[/]    {found.category}\n"
            f"[bold]Resource[/]    {escape(where)}\n"
            f"[bold]Confidence[/]  {found.confidence}\n\n"
            f"[bold]Evidence[/]\n{evidence}\n\n"
            f"[bold]Proposed fix (not applied)[/]\n{escape(found.proposed_fix.summary)}\n\n"
            f"{escape(found.proposed_fix.change)}",
            title="Diagnosis",
            expand=False,
        )
    )
    cost = "unknown" if result.cost_usd is None else f"${result.cost_usd:.4f}"
    console.print(
        f"{result.turns} turns, {result.seconds:.0f}s, estimated cost {cost}, {result.model}"
    )


def _show_grade(scenario: Scenario, grade: Grade) -> None:
    def mark(ok: bool) -> str:
        return "[green]correct[/]" if ok else "[red]wrong[/]"

    expected = scenario.expected
    console.print(
        f"Category: {mark(grade.category_correct)} (expected {expected.category})\n"
        f"Resource: {mark(grade.resource_correct)} "
        f"(expected {expected.resource.kind}/{expected.resource.name})"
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
    table = Table("Scenario", "Failure", "Expected category")
    for scenario in scenarios.load_all().values():
        table.add_row(scenario.name, scenario.title, scenario.expected.category)
    console.print(table)
    return 0


def _break(scenario: Scenario) -> None:
    with console.status("Resetting the sample app to healthy"):
        scenarios.reset(scenario.namespace)
    with console.status("Applying the failure"):
        scenarios.apply_break(scenario)


def cmd_run(args: argparse.Namespace) -> int:
    scenario = _get_scenario(args.name)
    _require_api_key()
    _break(scenario)
    log = RunLog(scenario.name)
    try:
        result = _investigate(args, scenario.symptom, scenario.namespace, log)
    except InvestigationError as exc:
        log.failure(str(exc), scenario=scenario.name)
        raise
    grade = scenarios.grade(scenario, result.diagnosis)
    log.result(result, scenario=scenario.name, passed=grade.passed, grade=grade.model_dump())
    _show_diagnosis(result)
    _show_grade(scenario, grade)
    console.print(
        f"[dim]Run saved to {log.directory.relative_to(ROOT)}. The app is still broken; "
        "restore it with: uv run detective scenario reset[/]"
    )
    return 0 if grade.passed else 1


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

    commands.add_parser("mcp", help="serve the read-only tools over MCP").set_defaults(func=cmd_mcp)
    return parser


def main() -> None:
    load_dotenv(ROOT / ".env")
    args = build_parser().parse_args()
    try:
        sys.exit(args.func(args))
    except (UsageError, KubectlError, ScenarioError, InvestigationError) as exc:
        Console(stderr=True).print(f"[red]error:[/] {escape(str(exc))}")
        sys.exit(2)
    except KeyboardInterrupt:
        sys.exit(130)
