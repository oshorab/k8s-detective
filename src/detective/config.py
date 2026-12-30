"""Paths and run limits."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
RUNS_DIR = ROOT / "runs"
SCENARIOS_DIR = ROOT / "scenarios"

# Which cluster to use: "local" (kind) or "eks". Each has its own credentials.
TARGET = os.environ.get("DETECTIVE_TARGET") or "local"
if TARGET not in ("local", "eks"):
    raise SystemExit(f"error: DETECTIVE_TARGET must be 'local' or 'eks', not {TARGET!r}")
STATE_DIR = ROOT / ".detective" / ("eks" if TARGET == "eks" else "")

# AWS manages the DNS config on EKS, so only the local cluster's is ours to reset.
_MANIFESTS = {
    "local": ("sample-app.yaml", "coredns.yaml"),
    "eks": ("sample-app.yaml", "aws-app.yaml"),
}
HEALTHY_MANIFESTS = tuple(ROOT / "cluster" / name for name in _MANIFESTS[TARGET])

# Three credentials on purpose. The investigation tools only ever use the reader.
# `detective apply` uses the fixer, after a person approves. The scenario runner
# uses the admin one to break and reset the sample app.
ADMIN_KUBECONFIG = STATE_DIR / "admin.kubeconfig"
FIXER_KUBECONFIG = STATE_DIR / "fixer.kubeconfig"
DEFAULT_READER_KUBECONFIG = STATE_DIR / "reader.kubeconfig"
# EKS only: the deploy pipeline in the access-entry scenario.
DEPLOYER_KUBECONFIG = STATE_DIR / "deployer.kubeconfig"
# EKS only: the names and IDs that Terraform chose, for ${name} in YAML files.
SCENARIO_VALUES = STATE_DIR / "scenario.json"

DEFAULT_MODEL = "claude-sonnet-5-6"


def reader_kubeconfig() -> Path:
    return Path(os.environ.get("DETECTIVE_KUBECONFIG") or DEFAULT_READER_KUBECONFIG)


@dataclass(frozen=True)
class AwsTarget:
    """The EKS cluster being investigated, and the read-only role to use."""

    region: str
    cluster_name: str
    reader_role_arn: str


def aws_config_path() -> Path | None:
    """The file aws-up.sh writes, or None when the target isn't an EKS cluster."""
    if path := os.environ.get("DETECTIVE_AWS_CONFIG"):
        return Path(path).absolute()
    return STATE_DIR / "aws.json" if TARGET == "eks" else None


def aws_target() -> AwsTarget | None:
    """The configured EKS cluster. None means there are no AWS tools."""
    path = aws_config_path()
    if path is None:
        return None
    if not path.exists():
        raise SystemExit("error: no EKS cluster here. Run ./scripts/aws-up.sh first.")
    return AwsTarget(**json.loads(path.read_text()))


@dataclass(frozen=True)
class Limits:
    max_turns: int = 25
    max_budget_usd: float = 0.50
