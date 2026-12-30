from __future__ import annotations

import re

import pytest
import yaml

from detective import aws_failures, scenarios
from detective.config import ROOT, SCENARIOS_DIR

ALL = scenarios.load_all()  # the ones for the chosen cluster
EVERY = scenarios.load_all(target="local") | scenarios.load_all(target="eks")
AWS = {name: scenario for name, scenario in EVERY.items() if scenario.break_.aws}
# The symptom points at something other than the cause. The words would give it away.
MISLEADING = {
    "rolebinding-subject": ("permission", "forbidden", "role", "account", "access"),
    "wrong-checkout-url": ("url", "port", "env", "config", "storefront"),
    "egress-blocks-dns": ("polic", "egress", "block", "network", "firewall"),
    "service-target-port": ("port", "target", "service", "config"),
    "renamed-setting": ("config", "setting", "key", "currency", "rename"),
}
MANIFESTS = tuple(ROOT / "cluster" / f for f in ("sample-app.yaml", "coredns.yaml", "aws-app.yaml"))


@pytest.mark.parametrize("scenario", EVERY.values(), ids=EVERY.keys())
def test_scenario_files_are_consistent(scenario, monkeypatch):
    monkeypatch.setattr(scenarios, "HEALTHY_MANIFESTS", MANIFESTS)
    assert (SCENARIOS_DIR / f"{scenario.name}.yaml").exists()
    assert scenario.break_.patches or scenario.break_.create or scenario.break_.aws
    for step in scenario.break_.patches:
        scenarios.healthy_manifest(step.target)
    assert scenario.expected.category != "unknown"
    # The symptom must not name the answer.
    assert str(scenario.expected.category).split("_")[0] not in scenario.symptom.lower()


@pytest.mark.parametrize("name", MISLEADING)
def test_misleading_symptoms_do_not_give_the_answer_away(name):
    symptom = ALL[name].symptom.lower()
    assert [word for word in MISLEADING[name] if word in symptom] == []
    # Every pod looks healthy, and the evidence is in the logs for the agent to find.
    assert ALL[name].broken_when.cluster.matches == "^true true true$"
    assert ALL[name].broken_when.logs is not None


def test_each_aws_failure_has_a_scenario_that_checks_the_repair():
    assert len(AWS) == 7
    assert {scenario.break_.aws for scenario in AWS.values()} == set(aws_failures.CHANGES)
    for scenario in AWS.values():
        assert scenario.targets == ["eks"]
        assert scenario.repaired_when is not None


def test_names_from_terraform_are_filled_in(tmp_path, monkeypatch):
    path = tmp_path / "scenario.json"
    monkeypatch.setattr(scenarios, "SCENARIO_VALUES", path)
    assert scenarios.render("a: ${x}") == "a: ${x}"  # no cluster yet
    path.write_text('{"x": "sg-1"}')
    assert scenarios.render("a: ${x}") == "a: sg-1"
    with pytest.raises(scenarios.ScenarioError):
        scenarios.render("a: ${typo}")


def test_every_filled_in_name_is_a_terraform_output():
    outputs = (ROOT / "infra/eks/outputs.tf").read_text()
    for path in [*SCENARIOS_DIR.glob("*.yaml"), ROOT / "cluster/aws-app.yaml"]:
        for name in re.findall(r"\$\{(\w+)\}", path.read_text()):
            assert re.search(rf"^    {name} +=", outputs, re.MULTILINE), name


@pytest.mark.parametrize(
    ("name", "kind", "resource", "passed"),
    [
        ("irsa-trust-policy", "IAMRole", "k8s-detective-receipts", True),
        ("irsa-trust-policy", "IAM Role", "arn:aws:iam::1:role/k8s-detective-receipts", True),
        ("irsa-trust-policy", "AWS::IAM::Role", "k8s-detective-receipts", True),
        ("irsa-trust-policy", "IAMRole", "k8s-detective-node", False),
        ("irsa-trust-policy", "ServiceAccount", "receipts", False),
        ("irsa-trust-policy", "IAMRole", "", False),
        ("subnet-tags", "Subnet", "k8s-detective-public-0", True),
        ("subnet-tags", "Subnets", "k8s-detective-public-0, k8s-detective-public-1", True),
        ("subnet-tags", "Subnet", "k8s-detective-public-0 and other", False),
        ("missing-access-entry", "EKSAccessEntry", "k8s-detective-deployer", True),
        ("missing-access-entry", "IAMRole", "k8s-detective-deployer", False),
    ],
)
def test_grading_aws_resources(make_diagnosis, name, kind, resource, passed):
    scenario = AWS[name]
    diagnosis = make_diagnosis(scenario.expected.category, kind, resource, "")
    assert scenarios.grade(scenario, diagnosis).passed is passed


def test_unknown_fields_are_rejected(tmp_path):
    data = yaml.safe_load((SCENARIOS_DIR / "selector-mismatch.yaml").read_text())
    path = tmp_path / "x.yaml"
    path.write_text(yaml.safe_dump(data | {"typo": 1}))
    with pytest.raises(ValueError):
        scenarios.load(path)


@pytest.mark.parametrize(
    ("name", "category", "kind", "resource", "namespace", "passed"),
    [
        ("selector-mismatch", "selector_mismatch", "Service", "checkout", "shop", True),
        ("selector-mismatch", "selector_mismatch", "service", "checkout", "shop", True),
        ("selector-mismatch", "dns", "Service", "checkout", "shop", False),
        ("selector-mismatch", "selector_mismatch", "Service", "storefront", "shop", False),
        ("selector-mismatch", "selector_mismatch", "Service", "checkout", "default", False),
        ("selector-mismatch", "selector_mismatch", "Pod", "checkout-7d9f-abc", "shop", False),
        ("crash-loop-env", "env_config", "Deployment", "checkout", "shop", True),
        ("crash-loop-env", "env_config", "Pod", "checkout-7d9f-abc", "shop", True),
        ("crash-loop-env", "env_config", "Pod", "storefront-7d9f-abc", "shop", False),
        ("rolebinding-subject", "rbac", "RoleBinding", "checkout", "shop", True),
        ("rolebinding-subject", "rbac", "Role", "checkout", "shop", False),
        ("wrong-checkout-url", "env_config", "Deployment", "storefront", "shop", True),
        ("wrong-checkout-url", "env_config", "Deployment", "checkout", "shop", False),
        ("egress-blocks-dns", "network_policy", "NetworkPolicy", "storefront-egress", "shop", True),
        ("egress-blocks-dns", "dns", "ConfigMap", "coredns", "kube-system", False),
        ("service-target-port", "service_port", "Service", "checkout", "shop", True),
        ("service-target-port", "selector_mismatch", "Service", "checkout", "shop", False),
        ("renamed-setting", "config_key", "ConfigMap", "store-settings", "shop", True),
        ("renamed-setting", "config_key", "Deployment", "checkout", "shop", False),
    ],
)
def test_grading(make_diagnosis, name, category, kind, resource, namespace, passed):
    diagnosis = make_diagnosis(category, kind, resource, namespace)
    assert scenarios.grade(ALL[name], diagnosis).passed is passed


@pytest.mark.breaks_cluster
@pytest.mark.parametrize("scenario", ALL.values(), ids=ALL.keys())
def test_break_is_visible_and_reset_restores_health(cluster, scenario):
    scenarios.reset()
    try:
        scenarios.apply_break(scenario)
        assert scenarios.request_succeeds() is not scenario.broken_when.request_fails
        if scenario.repaired_when is not None:
            # Put back the AWS setting alone. If the symptom goes, it was the cause.
            scenarios.restore_aws()
            scenarios.wait_until(scenario.repaired_when, f"{scenario.name}: still broken")
    finally:
        scenarios.reset()
    assert scenarios.request_succeeds()
