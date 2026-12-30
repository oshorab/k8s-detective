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
from itertools import permutations
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from detective import aws_failures, aws_tools, kubectl
from detective.config import (
    ADMIN_KUBECONFIG,
    DEPLOYER_KUBECONFIG,
    HEALTHY_MANIFESTS,
    SCENARIO_VALUES,
    SCENARIOS_DIR,
    TARGET,
)
from detective.report import Category, Diagnosis, Resource

APP_NAMESPACE = "shop"

# These hold AWS permissions or settings in memory and slow down after errors.
# Fresh pods pick a repaired setting up at once, and their logs start empty.
AWS_CONTROLLERS = (
    ("kube-system", "app.kubernetes.io/name=aws-load-balancer-controller"),
    ("kube-system", "app=ebs-csi-controller"),
    ("external-dns", "app.kubernetes.io/name=external-dns"),
)
DNS_ZONE = "shop.internal"
STORE_HOST = f"store.{DNS_ZONE}"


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
    """What to change. AWS settings change first, then the cluster."""

    aws: str | None = None  # a failure in aws_failures.CHANGES
    patches: list[PatchStep] = []  # to the healthy manifests
    create: list[dict[str, Any]] = []
    restart: str | None = None  # a deployment that only meets the failure when it starts


class ClusterCheck(_Strict):
    get: str
    selector: str | None = None
    jsonpath: str
    matches: str


class LogCheck(_Strict):
    selector: str
    namespace: str = APP_NAMESPACE
    matches: str


class AwsCheck(_Strict):
    """Run one of the agent's own AWS tools, so the evidence is there for it to find."""

    tool: Literal["aws_network", "aws_route53"]
    argument: str
    matches: str


class Checks(_Strict):
    """Everything listed has to be true at the same time."""

    cluster: ClusterCheck | None = None
    logs: LogCheck | None = None
    aws: AwsCheck | None = None
    deployer: Literal["accepted", "rejected"] | None = None
    request_fails: bool = False
    timeout: float = 90


class AwsResourceRef(_Strict):
    """An AWS resource. Any of its names or IDs counts."""

    aws_kind: Literal["IAMRole", "SecurityGroup", "Subnet", "EKSAccessEntry"]
    names: list[str]

    @property
    def kind(self) -> str:
        return self.aws_kind

    @property
    def name(self) -> str:
        return self.names[0]


class Cause(_Strict):
    category: Category
    resource: ResourceRef | AwsResourceRef | None = None

    @model_validator(mode="after")
    def _only_no_fault_has_no_resource(self) -> Cause:
        if (self.resource is None) != (self.category == Category.no_fault):
            raise ValueError("every category except no_fault needs a resource")
        return self

    def __str__(self) -> str:
        if self.resource is None:
            return str(self.category)
        return f"{self.category} on {self.resource.kind}/{self.resource.name}"


class Expected(Cause):
    also: list[Cause] = []  # further faults that have to be found too

    @property
    def causes(self) -> list[Cause]:
        return [self, *self.also]


class Scenario(_Strict):
    name: str
    title: str
    symptom: str
    targets: list[Literal["local", "eks"]] = ["local", "eks"]
    break_: Break = Field(alias="break")
    broken_when: Checks
    # AWS scenarios only: true once the AWS setting alone is put back. It proves
    # that the setting was the cause.
    repaired_when: Checks | None = None
    expected: Expected


class Grade(BaseModel):
    category_correct: bool
    resource_correct: bool
    count_correct: bool  # no cause is missing, and none is made up

    @property
    def passed(self) -> bool:
        return self.category_correct and self.resource_correct and self.count_correct


def render(text: str) -> str:
    """Fill in ${name} with what Terraform created. Left as it is without a cluster."""
    if not SCENARIO_VALUES.exists():
        return text
    values = json.loads(SCENARIO_VALUES.read_text())

    def value(match: re.Match[str]) -> str:
        if match[1] not in values:
            raise ScenarioError(f"{match[0]} is not in {SCENARIO_VALUES.name}")
        return values[match[1]]

    return re.sub(r"\$\{(\w+)\}", value, text)


def load(path: Path) -> Scenario:
    return Scenario.model_validate(yaml.safe_load(render(path.read_text())))


def load_all(directory: Path = SCENARIOS_DIR, target: str = TARGET) -> dict[str, Scenario]:
    scenarios = [load(path) for path in sorted(directory.glob("*.yaml"))]
    return {scenario.name: scenario for scenario in scenarios if target in scenario.targets}


def healthy_manifest(target: ResourceRef) -> dict[str, Any]:
    wanted = (target.kind, target.name, target.namespace)
    for path in HEALTHY_MANIFESTS:
        for doc in yaml.safe_load_all(render(path.read_text())):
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
    _admin([*args, "--timeout=180s"], timeout=190)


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


def restore_aws() -> None:
    """Put a broken AWS setting back, and nothing else."""
    if aws_failures.restore():
        _restart_aws_controllers()


def _restart_aws_controllers(only: str | None = None) -> None:
    chosen = [item for item in AWS_CONTROLLERS if only in (None, item[0])]
    for namespace, selector in chosen:
        _admin(["delete", "pods", "-n", namespace, "-l", selector], timeout=90)
    for namespace in sorted({namespace for namespace, _ in chosen}):
        _rollout(namespace)


def _restart(deployment: str) -> None:
    """Fresh pods, and no events from before."""
    _admin(["delete", "events", "--all", "--namespace", APP_NAMESPACE])
    args = ["delete", "pods", "--namespace", APP_NAMESPACE, "-l", f"app={deployment}"]
    _admin(args, timeout=60)


def reset() -> None:
    """Return the cluster to healthy and remove traces of earlier scenarios."""
    if TARGET == "eks":
        restore_aws()
    for path in HEALTHY_MANIFESTS:
        output = _admin(["apply", "-f", "-"], stdin=render(path.read_text()))
        if "configmap/coredns configured" in output:
            _restart_dns()
    # Before the pods restart, or new ones start under an old policy or quota.
    extras = [doc for scenario in load_all().values() for doc in scenario.break_.create]
    if extras:
        _admin(
            ["delete", "--ignore-not-found", "--cascade=foreground", "-f", "-"],
            stdin=yaml.safe_dump_all(extras),
            # Deleting an ingress waits for AWS to delete its load balancer.
            timeout=300 if TARGET == "eks" else 60,
        )
    # Fresh pods, so old logs give nothing away.
    _admin(["delete", "pods", "--all", "--namespace", APP_NAMESPACE], timeout=60)
    _rollout(APP_NAMESPACE)
    _wait_for(lambda: _requests_all(True, 5), 90, "the sample app did not become healthy")
    if TARGET == "eks":
        saved = LogCheck(selector="app=receipts", matches="saved receipt")
        _wait_for(lambda: _in_logs(saved), 120, "the receipts service did not become healthy")
        no_record = "the old DNS record was not removed"
        _wait_for(lambda: STORE_HOST not in aws_tools.aws_route53(DNS_ZONE), 180, no_record)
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


def _in_logs(check: LogCheck) -> bool:
    args = ["logs", "--namespace", check.namespace, "--selector", check.selector]
    try:
        output = _admin([*args, "--all-containers", "--since=60s", "--tail=200"])
    except kubectl.SignInError:
        raise
    except kubectl.KubectlError:
        return False  # the container hasn't started
    return re.search(check.matches, output) is not None


def _deployer_accepted() -> bool:
    """Whether the cluster recognizes the deploy pipeline's role."""
    try:
        kubectl.run(DEPLOYER_KUBECONFIG, ["get", "deployments", "--namespace", APP_NAMESPACE])
    except kubectl.SignInError:
        raise
    except kubectl.KubectlError as exc:
        if re.search(r"Unauthorized|must be logged in|provide credentials", str(exc)):
            return False
        raise
    return True


def _all_true(checks: Checks) -> bool:
    # First, because the failed requests are what puts errors in the app's logs.
    if checks.request_fails and not _requests_all(False, 3):
        return False
    if checks.cluster is not None and not _is_visible(checks.cluster):
        return False
    if checks.logs is not None and not _in_logs(checks.logs):
        return False
    if (aws := checks.aws) is not None and not re.search(
        aws.matches, getattr(aws_tools, aws.tool)(aws.argument)
    ):
        return False
    return checks.deployer is None or _deployer_accepted() == (checks.deployer == "accepted")


def wait_until(checks: Checks, message: str) -> None:
    _wait_for(lambda: _all_true(checks), checks.timeout, message)


def _wait_until_broken(scenario: Scenario) -> None:
    message = f"{scenario.name}: the failure did not appear"
    if (deployment := scenario.break_.restart) is None:
        return wait_until(scenario.broken_when, message)
    # AWS permission changes take a while to reach every server. Until then a new
    # pod can still start normally, so keep starting new ones.
    deadline = time.monotonic() + scenario.broken_when.timeout
    while True:
        _restart(deployment)
        try:
            return _wait_for(lambda: _all_true(scenario.broken_when), 30, message)
        except ScenarioError:
            if time.monotonic() > deadline:
                raise


def apply_break(scenario: Scenario) -> None:
    """Apply the failure and wait until it is visible."""
    if scenario.break_.aws is not None:
        aws_failures.break_setting(scenario.break_.aws)
        # The disk driver can't start without its permission, so leave that running.
        _restart_aws_controllers(only="external-dns")
    _apply(scenario.break_.create)
    _apply([broken_manifest(step) for step in scenario.break_.patches])
    if any(step.target.name == "coredns" for step in scenario.break_.patches):
        _restart_dns()
    _wait_until_broken(scenario)


_AWS_KIND_ALIASES = {
    "IAMRole": {"iamrole", "role"},
    "SecurityGroup": {"securitygroup", "ec2securitygroup", "sg"},
    "Subnet": {"subnet", "subnets", "ec2subnet", "ec2subnets"},
    "EKSAccessEntry": {"eksaccessentry", "accessentry"},
}


def _same_aws_resource(expected: AwsResourceRef, actual: Resource) -> bool:
    """Namespace is ignored. An ARN counts as the name at its end."""
    kind = re.sub(r"[^a-z0-9]", "", actual.kind.lower()).removeprefix("aws")
    if kind not in _AWS_KIND_ALIASES[expected.aws_kind]:
        return False
    given = [part.rpartition("/")[2] for part in re.split(r"[\s,()]+", actual.name.lower())]
    given = [part for part in given if part and part != "and"]
    # Several can be named, such as both subnets, but every one has to be right.
    return bool(given) and set(given) <= {name.lower() for name in expected.names}


def _same_resource(expected: ResourceRef | AwsResourceRef | None, actual: Resource | None) -> bool:
    if expected is None:
        return True  # Nothing is wrong, so whatever it names doesn't matter.
    if actual is None:
        return False
    if isinstance(expected, AwsResourceRef):
        return _same_aws_resource(expected, actual)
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
    """Compare every cause, in any order, and keep the best way to pair them up."""
    expected = scenario.expected.causes
    found = [diagnosis, *diagnosis.other_causes]
    size = min(len(expected), len(found))
    grades = [
        Grade(
            category_correct=all(a.category == b.category for a, b in pairs),
            resource_correct=all(_same_resource(a.resource, b.resource) for a, b in pairs),
            count_correct=len(expected) == len(found),
        )
        for some_expected in permutations(expected, size)
        for some_found in permutations(found, size)
        for pairs in [list(zip(some_expected, some_found, strict=True))]
    ]
    return max(grades, key=lambda g: (g.passed, g.category_correct + g.resource_correct))
