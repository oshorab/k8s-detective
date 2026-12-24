"""Write each run to disk so it can be replayed and reviewed."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from detective.agent import Event, Investigation
from detective.config import RUNS_DIR


class RunLog:
    """events.jsonl holds every tool call as it happens. result.json is the outcome."""

    def __init__(self, label: str, root: Path = RUNS_DIR) -> None:
        stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        self.directory = root / f"{stamp}-{label}"
        self.directory.mkdir(parents=True)

    def event(self, event: Event) -> None:
        record = {"time": datetime.now(UTC).isoformat(), "type": event.type, **event.data}
        with (self.directory / "events.jsonl").open("a") as file:
            file.write(json.dumps(record) + "\n")

    def result(self, investigation: Investigation, **extra: Any) -> None:
        self._write(
            {
                **extra,
                "model": investigation.model,
                "turns": investigation.turns,
                "seconds": investigation.seconds,
                "cost_usd": investigation.cost_usd,
                "usage": investigation.usage,
                "diagnosis": investigation.diagnosis.model_dump(mode="json"),
            }
        )

    def failure(self, error: str, **extra: Any) -> None:
        self._write({**extra, "error": error})

    def _write(self, data: dict[str, Any]) -> None:
        (self.directory / "result.json").write_text(json.dumps(data, indent=2) + "\n")
