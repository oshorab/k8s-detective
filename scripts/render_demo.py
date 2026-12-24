"""Draw docs/demo.svg from a real saved run.

uv run scripts/render_demo.py runs/<run folder>
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

from rich.console import Console

from detective import cli, scenarios
from detective.agent import Event, Investigation
from detective.config import ROOT


def main() -> None:
    directory = Path(sys.argv[1])
    record, diagnosis = cli._load_run(directory)
    scenario = scenarios.load_all()[record["scenario"]]
    cli.console = Console(record=True, width=104, file=open("/dev/null", "w"))  # noqa: SIM115

    cli.console.print(f"$ uv run detective scenario run {scenario.name}", style="bold")
    cli.console.print(f"[bold]Symptom:[/] {scenario.symptom}")
    for line in (directory / "events.jsonl").read_text().splitlines():
        data = json.loads(line)
        cli._show_event(Event(data.pop("type"), data))
    cli._show_diagnosis(
        Investigation(
            diagnosis=diagnosis,
            model=record["model"],
            turns=record["turns"],
            seconds=record["seconds"],
            cost_usd=record["cost_usd"],
        )
    )
    cli._show_grade(scenario, scenarios.grade(scenario, diagnosis))
    cli.console.save_svg(str(ROOT / "docs" / "demo.svg"), title="k8s-detective")


if __name__ == "__main__":
    main()
