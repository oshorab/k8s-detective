"""Run kubectl with an explicit kubeconfig and no shell."""

from __future__ import annotations

import subprocess
from pathlib import Path


class KubectlError(RuntimeError):
    """kubectl failed. The message is safe to show to the agent or a person."""


def run(kubeconfig: Path, args: list[str], *, stdin: str | None = None, timeout: float = 30) -> str:
    if not kubeconfig.exists():
        raise KubectlError(f"{kubeconfig.name} not found. Run ./scripts/setup-cluster.sh first.")
    command = ["kubectl", "--kubeconfig", str(kubeconfig), *args]
    try:
        result = subprocess.run(
            command, input=stdin, capture_output=True, text=True, timeout=timeout, check=False
        )
    except FileNotFoundError as exc:
        raise KubectlError("kubectl is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise KubectlError(f"kubectl timed out after {timeout:g}s") from exc
    if result.returncode != 0:
        raise KubectlError(result.stderr.strip() or f"kubectl exited with {result.returncode}")
    return result.stdout
