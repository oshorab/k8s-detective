"""Paths and run limits."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATE_DIR = ROOT / ".detective"
RUNS_DIR = ROOT / "runs"
SCENARIOS_DIR = ROOT / "scenarios"
SAMPLE_APP = ROOT / "cluster" / "sample-app.yaml"

# Two credentials on purpose. The investigation tools only ever use the reader.
# The scenario runner uses the admin one to break and reset the sample app.
ADMIN_KUBECONFIG = STATE_DIR / "admin.kubeconfig"
DEFAULT_READER_KUBECONFIG = STATE_DIR / "reader.kubeconfig"

DEFAULT_MODEL = "claude-sonnet-5-6"


def reader_kubeconfig() -> Path:
    return Path(os.environ.get("DETECTIVE_KUBECONFIG") or DEFAULT_READER_KUBECONFIG)


@dataclass(frozen=True)
class Limits:
    max_turns: int = 25
    max_budget_usd: float = 0.50
