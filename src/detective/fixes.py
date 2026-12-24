"""Preview, apply and verify a fix that a person has approved.

The agent cannot reach this module. It uses its own credential, and it only
patches the few kinds listed here. Access control, cluster DNS and anything that
has to be created or deleted are left to a person.
"""

from __future__ import annotations

import difflib
import json
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import yaml

from detective import kubectl
from detective.config import FIXER_KUBECONFIG, reader_kubeconfig
from detective.report import ProposedFix

PATCHABLE_KINDS = {
    "DaemonSet": "daemonsets.apps",
    "Deployment": "deployments.apps",
    "NetworkPolicy": "networkpolicies.networking.k8s.io",
    "ResourceQuota": "resourcequotas",
    "Service": "services",
    "StatefulSet": "statefulsets.apps",
}


class FixError(RuntimeError):
    pass


@dataclass(frozen=True)
class Plan:
    resource: str  # for example "deployments.apps/checkout"
    namespace: str
    patch: dict[str, Any]
    diff: str


def _parse(fix: ProposedFix) -> tuple[str, str, dict[str, Any]]:
    if fix.patch is None:
        steps = fix.manual_steps or "None were given."
        raise FixError(f"This fix has to be made by a person. Suggested steps: {steps}")
    target = fix.patch.target
    if target.kind not in PATCHABLE_KINDS:
        raise FixError(f"Changes to a {target.kind} have to be made by a person")
    try:
        body = yaml.safe_load(fix.patch.yaml)
    except yaml.YAMLError as exc:
        raise FixError(f"The proposed patch is not valid YAML: {exc}") from exc
    if not isinstance(body, dict) or set(body) != {"spec"}:
        raise FixError("The proposed patch must change only the resource's spec")
    if target.name.startswith("-") or target.namespace.startswith("-"):
        raise FixError("The proposed patch has an invalid target")
    return f"{PATCHABLE_KINDS[target.kind]}/{target.name}", target.namespace, body


def _fixer(args: list[str]) -> dict[str, Any]:
    return json.loads(kubectl.run(FIXER_KUBECONFIG, [*args, "-o", "json"]))


def _patch_args(resource: str, namespace: str, patch: dict[str, Any]) -> list[str]:
    body = json.dumps(patch)
    return ["patch", resource, "--namespace", namespace, "--type=strategic", "-p", body]


def plan(fix: ProposedFix) -> Plan:
    """Ask the cluster what the patch would change, without changing it."""
    resource, namespace, patch = _parse(fix)
    before = _fixer(["get", resource, "--namespace", namespace])
    after = _fixer([*_patch_args(resource, namespace, patch), "--dry-run=server"])
    old, new = (yaml.safe_dump(doc["spec"]).splitlines() for doc in (before, after))
    diff = "\n".join(difflib.unified_diff(old, new, "current", "proposed", lineterm="", n=4))
    if not diff:
        raise FixError("The proposed patch changes nothing. The cluster may already be fixed.")
    # Pin the version that was previewed. If the resource changes before approval,
    # the cluster rejects the patch instead of applying something nobody saw.
    pinned = {"metadata": {"resourceVersion": before["metadata"]["resourceVersion"]}, **patch}
    return Plan(resource, namespace, pinned, diff)


def apply(approved: Plan) -> None:
    kubectl.run(
        FIXER_KUBECONFIG, _patch_args(approved.resource, approved.namespace, approved.patch)
    )


def _read(kind: str, namespace: str) -> list[dict[str, Any]]:
    args = ["get", kind, "--namespace", namespace, "-o", "json"]
    return json.loads(kubectl.run(reader_kubeconfig(), args))["items"]


def problems(namespace: str) -> list[str]:
    """List deployments that are not fully rolled out and services with no backends."""
    found = []
    for item in _read("deployments", namespace):
        want, status = item["spec"].get("replicas", 1), item.get("status", {})
        current = status.get("observedGeneration", 0) >= item["metadata"]["generation"]
        ready = min(status.get("updatedReplicas", 0), status.get("availableReplicas", 0))
        if not current or ready < want:
            found.append(f"Deployment/{item['metadata']['name']}: {ready} of {want} pods available")
    backed = {
        piece["metadata"]["labels"].get("kubernetes.io/service-name")
        for piece in _read("endpointslices", namespace)
        for endpoint in piece.get("endpoints") or []
        if endpoint.get("conditions", {}).get("ready")
    }
    for item in _read("services", namespace):
        name = item["metadata"]["name"]
        if item["spec"].get("selector") and name not in backed:
            found.append(f"Service/{name}: no ready endpoints")
    return found


def verify(
    namespace: str,
    symptom_gone: Callable[[], bool] | None = None,
    *,
    timeout: float = 90,
    interval: float = 2,
) -> list[str]:
    """Wait for the namespace to become healthy. Returns whatever is still wrong."""
    deadline = time.monotonic() + timeout
    while True:
        remaining = problems(namespace)
        if not remaining and symptom_gone is not None and not symptom_gone():
            remaining = ["The original request still fails"]
        if not remaining or time.monotonic() > deadline:
            return remaining
        time.sleep(interval)
