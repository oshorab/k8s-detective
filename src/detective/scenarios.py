"""Load failure scenarios, and break and reset the sample app.

This is the only code that writes to the cluster. It uses the admin kubeconfig
that setup-cluster.sh creates for the local kind cluster, and nothing else.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field

from detective import kubectl
from detective.config import ADMIN_KUBECONFIG, SAMPLE_APP, SCENARIOS_DIR
from detective.report import Category, Diagnosis, Resource


class ScenarioError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResourceRef(_Strict):
    kind: str
    name: str


class Break(_Strict):
    target: ResourceRef
    patch: dict[str, Any]


class BrokenWhen(_Strict):
    """How to tell the failure is visible, so the agent never sees a healthy app."""

    get: str
    selector: str | None = None
    jsonpath: str
    matches: str


class Expected(_Strict):
    category: Category
    resource: ResourceRef


class Scenario(_Strict):
    name: str
    title: str
    symptom: str
    namespace: str
    break_: Break = Field(alias="break")
    broken_when: BrokenWhen
    expected: Expected


class Grade(BaseModel):
    category_correct: bool
    resource_correct: bool

    @property
    def passed(self) -> bool:
        return self.category_correct and self.resource_correct


def load(path: Path) -> Scenario:
    return Scenario.model_validate(yaml.safe_load(path.read_text()))


def load_all(directory: Path = SCENARIOS_DIR) -> dict[str, Scenario]:
    scenarios = [load(path) for path in sorted(directory.glob("*.yaml"))]
    return {scenario.name: scenario for scenario in scenarios}


def healthy_manifest(target: ResourceRef, namespace: str) -> dict[str, Any]:
    for doc in yaml.safe_load_all(SAMPLE_APP.read_text()):
        meta = doc["metadata"]
        if (doc["kind"], meta["name"], meta.get("namespace")) == (
            target.kind,
            target.name,
            namespace,
        ):
            return doc
    raise ScenarioError(f"{target.kind}/{target.name} is not in {SAMPLE_APP.name}")


def _admin(args: list[str], **kwargs: Any) -> str:
    return kubectl.run(ADMIN_KUBECONFIG, args, **kwargs)


def broken_manifest(scenario: Scenario) -> str:
    """Patch the healthy manifest locally. This does not touch the cluster."""
    healthy = healthy_manifest(scenario.break_.target, scenario.namespace)
    patch = json.dumps(scenario.break_.patch)
    return _admin(
        ["patch", "--local", "-f", "-", "--type=strategic", "-p", patch, "-o", "yaml"],
        stdin=json.dumps(healthy),
    )


def is_serving(service: str, namespace: str = "shop") -> bool:
    """True when the service has at least one ready endpoint."""
    selector = f"kubernetes.io/service-name={service}"
    output = _admin(
        ["get", "endpointslices", "--namespace", namespace, "--selector", selector, "-o", "json"]
    )
    return any(
        endpoint.get("conditions", {}).get("ready")
        for piece in json.loads(output)["items"]
        for endpoint in piece.get("endpoints") or []
    )


def reset(namespace: str = "shop", *, timeout: float = 30) -> None:
    """Return the sample app to healthy and clear old events."""
    _admin(["apply", "-f", str(SAMPLE_APP)])
    _admin(
        ["rollout", "status", "deployment", "--namespace", namespace, "--timeout=120s"],
        timeout=130,
    )
    # Endpoints update a moment after the pods and Service do.
    deadline = time.monotonic() + timeout
    while not is_serving("checkout", namespace):
        if time.monotonic() > deadline:
            raise ScenarioError("the checkout service still has no ready endpoints after a reset")
        time.sleep(0.5)
    _admin(["delete", "events", "--all", "--namespace", namespace])


def apply_break(scenario: Scenario, *, timeout: float = 90) -> None:
    """Apply the broken manifest and wait until the failure is visible."""
    _admin(["apply", "-f", "-"], stdin=broken_manifest(scenario))
    check = scenario.broken_when
    args = ["get", check.get, "--namespace", scenario.namespace, "-o", f"jsonpath={check.jsonpath}"]
    if check.selector:
        args += ["--selector", check.selector]
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if re.search(check.matches, _admin(args)):
            return
        time.sleep(1)
    raise ScenarioError(f"{scenario.name}: the failure did not appear within {timeout:g}s")


def _same_resource(expected: ResourceRef, actual: Resource) -> bool:
    kind, name = actual.kind.lower(), actual.name.lower()
    if (kind, name) == (expected.kind.lower(), expected.name):
        return True
    # A Deployment's own pods and ReplicaSets carry its config, so they count.
    return (
        expected.kind == "Deployment"
        and kind in {"pod", "replicaset"}
        and re.fullmatch(rf"{re.escape(expected.name)}-[a-z0-9-]+", name) is not None
    )


def grade(scenario: Scenario, diagnosis: Diagnosis) -> Grade:
    return Grade(
        category_correct=diagnosis.category == scenario.expected.category,
        resource_correct=diagnosis.resource.namespace == scenario.namespace
        and _same_resource(scenario.expected.resource, diagnosis.resource),
    )
