"""Load failure scenarios, break and reset the sample app, and grade answers.

This is the only code that writes to the cluster without asking. It uses the
admin kubeconfig that the setup scripts create for the chosen test cluster (see
DETECTIVE_TARGET), and nothing else.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field

from detective import kubectl
from detective.config import ADMIN_KUBECONFIG, HEALTHY_MANIFESTS, SCENARIOS_DIR, TARGET
from detective.report import Category, Diagnosis, Resource

APP_NAMESPACE = "shop"


class ScenarioError(RuntimeError):
    pass


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ResourceRef(_Strict):
    kind: str
    name: str
    namespace: str = APP_NAMESPACE


class PatchStep(_Strict):
    target: ResourceRef
    patch: dict[str, Any]


class Break(_Strict):
    """Patches to the healthy manifests, plus any extra resources to create."""

    patches: list[PatchStep] = []
    create: list[dict[str, Any]] = []


class ClusterCheck(_Strict):
    get: str
    selector: str | None = None
    jsonpath: str
    matches: str


class BrokenWhen(_Strict):
    """How to tell the failure is visible, so the agent never sees a healthy app."""

    cluster: ClusterCheck | None = None
    request_fails: bool = False


class Expected(_Strict):
    category: Category
    resource: ResourceRef


class Scenario(_Strict):
    name: str
    title: str
    symptom: str
    targets: list[Literal["local", "eks"]] = ["local", "eks"]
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
    return {scenario.name: scenario for scenario in scenarios if TARGET in scenario.targets}


def healthy_manifest(target: ResourceRef) -> dict[str, Any]:
    wanted = (target.kind, target.name, target.namespace)
    for path in HEALTHY_MANIFESTS:
        for doc in yaml.safe_load_all(path.read_text()):
            meta = doc["metadata"]
            if (doc["kind"], meta["name"], meta.get("namespace")) == wanted:
                return doc
    raise ScenarioError(f"{target.kind}/{target.name} is not in the healthy manifests")


def _admin(args: list[str], **kwargs: Any) -> str:
    return kubectl.run(ADMIN_KUBECONFIG, args, **kwargs)


def _wait_for(check: Callable[[], bool], timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() > deadline:
            raise ScenarioError(f"{message} within {timeout:g}s")
        time.sleep(0.5)


def _apply(manifests: list[dict[str, Any]]) -> None:
    if manifests:
        _admin(["apply", "-f", "-"], stdin=yaml.safe_dump_all(manifests))


def _rollout(namespace: str, *names: str) -> None:
    args = ["rollout", "status", "deployment", *names, "--namespace", namespace]
    _admin([*args, "--timeout=120s"], timeout=130)


def _restart_dns() -> None:
    """Restart CoreDNS so a config change applies now instead of in a minute or two."""
    _admin(["delete", "pods", "-n", "kube-system", "-l", "k8s-app=kube-dns"], timeout=60)
    _rollout("kube-system", "coredns")


def request_succeeds() -> bool:
    """Make the request a customer would: storefront calling checkout."""
    url = "http://localhost:8080/checkout"
    code = f"import urllib.request; urllib.request.urlopen({url!r}, timeout=5)"
    args = ["exec", "deployment/storefront", "--namespace", APP_NAMESPACE, "--"]
    try:
        _admin([*args, "python", "-c", code])
    except kubectl.SignInError:
        raise  # This says nothing about the app.
    except kubectl.KubectlError:
        return False
    return True


def _requests_all(succeed: bool, count: int) -> bool:
    """Checkout has two pods, and a change can reach one before the other."""
    return all(request_succeeds() is succeed for _ in range(count))


def reset() -> None:
    """Return the cluster to healthy and remove traces of earlier scenarios."""
    for path in HEALTHY_MANIFESTS:
        output = _admin(["apply", "-f", str(path)])
        if "configmap/coredns configured" in output:
            _restart_dns()
    # Before the pods restart, or new ones start under an old policy or quota.
    extras = [doc for scenario in load_all().values() for doc in scenario.break_.create]
    if extras:
        _admin(
            ["delete", "--ignore-not-found", "-f", "-"],
            stdin=yaml.safe_dump_all(extras),
            timeout=60,
        )
    # Fresh pods, so old logs give nothing away.
    _admin(["delete", "pods", "--all", "--namespace", APP_NAMESPACE], timeout=60)
    _rollout(APP_NAMESPACE)
    _wait_for(lambda: _requests_all(True, 5), 90, "the sample app did not become healthy")
    _admin(["delete", "events", "--all", "--namespace", APP_NAMESPACE])


def broken_manifest(step: PatchStep) -> dict[str, Any]:
    """Patch a healthy manifest locally. This does not touch the cluster."""
    output = _admin(
        ["patch", "--local", "-f", "-", "--type=strategic", "-p", json.dumps(step.patch)]
        + ["-o", "json"],
        stdin=json.dumps(healthy_manifest(step.target)),
    )
    return json.loads(output)


def _is_visible(check: ClusterCheck) -> bool:
    args = ["get", check.get, "--namespace", APP_NAMESPACE, "-o", f"jsonpath={check.jsonpath}"]
    if check.selector:
        args += ["--selector", check.selector]
    return re.search(check.matches, _admin(args)) is not None


def apply_break(scenario: Scenario) -> None:
    """Apply the failure and wait until it is visible."""
    _apply(scenario.break_.create)
    _apply([broken_manifest(step) for step in scenario.break_.patches])
    if any(step.target.name == "coredns" for step in scenario.break_.patches):
        _restart_dns()
    message = f"{scenario.name}: the failure did not appear"
    if (check := scenario.broken_when.cluster) is not None:
        _wait_for(lambda: _is_visible(check), 90, message)
    if scenario.broken_when.request_fails:
        _wait_for(lambda: _requests_all(False, 3), 60, message)


def _same_resource(expected: ResourceRef, actual: Resource) -> bool:
    if actual.namespace != expected.namespace:
        return False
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
        resource_correct=_same_resource(scenario.expected.resource, diagnosis.resource),
    )
