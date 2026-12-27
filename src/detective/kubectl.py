"""Run kubectl with an explicit kubeconfig and no shell."""

from __future__ import annotations

import subprocess
import time
from pathlib import Path


class KubectlError(RuntimeError):
    """kubectl failed. The message is safe to show to the agent or a person."""


class SignInError(KubectlError):
    """kubectl could not get credentials, so the request was never sent."""


# On EKS the admin credential comes from `aws login`, which renews every 15
# minutes. A call can fail for a few seconds while that happens.
_SIGN_IN_RETRY_DELAYS = (1, 2, 4, 8, 15)


def run(kubeconfig: Path, args: list[str], *, stdin: str | None = None, timeout: float = 30) -> str:
    for delay in _SIGN_IN_RETRY_DELAYS:
        try:
            return _run_once(kubeconfig, args, stdin, timeout)
        except SignInError:
            time.sleep(delay)
    return _run_once(kubeconfig, args, stdin, timeout)


def _run_once(kubeconfig: Path, args: list[str], stdin: str | None, timeout: float) -> str:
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
        if "getting credentials: exec" in result.stderr:
            raise SignInError(f"AWS sign-in failed. Run `aws login`.\n{result.stderr.strip()}")
        raise KubectlError(result.stderr.strip() or f"kubectl exited with {result.returncode}")
    return result.stdout
