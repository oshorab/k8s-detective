from __future__ import annotations

import re
import time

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
    if scenario.expected.category == "no_fault":
        assert scenario.break_ == scenarios.Break()
        return
    assert scenario.break_.patches or scenario.break_.create or scenario.break_.aws
    for step in scenario.break_.patches:
        scenarios.healthy_manifest(step.target)
    for cause in scenario.expected.causes:
        assert cause.category not in ("unknown", "no_fault")
        # The symptom must not name the answer.
        assert str(cause.category).split("_")[0] not in scenario.symptom.lower()


@pytest.mark.parametrize("name", MISLEADING)
def test_misleading_symptoms_do_not_give_the_answer_away(name):
    symptom = ALL[name].symptom.lower()
    assert [word for word in MISLEADING[name] if word in symptom] == []
    # Every pod looks healthy, and the evidence is in the logs for the agent to find.
    assert ALL[name].broken_when.cluster.matches == "^true( true){2,3}$"
    assert ALL[name].broken_when.logs is not None


def test_the_new_kinds_of_failure_do_not_give_themselves_away():
    # It must not learn that there are two faults, that one is noise, or that all is well.
    hints = {
        "two-faults": ("two", "both", "also", "faults", "polic", "network", "config"),
        "red-herring": ("unrelated", "loyalty", "crash", "port", "service", "connection"),
        "nothing-wrong": ("false", "healthy", "fine", "maybe", "might", "if anything"),
    }
    for name, words in hints.items():
        assert [word for word in words if word in ALL[name].symptom.lower()] == []


def test_the_red_herring_only_adds_noise_to_a_failure_the_agent_can_solve():
    assert ALL["red-herring"].break_.patches == ALL["service-target-port"].break_.patches
    assert ALL["red-herring"].expected == ALL["service-target-port"].expected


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


ENV = ("env_config", "Deployment", "checkout")
POLICY = ("network_policy", "NetworkPolicy", "checkout-ingress")
PORT = ("service_port", "Service", "checkout")
NOISE = ("env_config", "Deployment", "loyalty-points")


@pytest.mark.parametrize(
    ("name", "answers", "passed"),
    [
        ("two-faults", [ENV, POLICY], True),
        ("two-faults", [POLICY, ENV], True),
        ("two-faults", [ENV], False),
        ("two-faults", [POLICY], False),
        ("two-faults", [ENV, ENV], False),
        ("two-faults", [ENV, POLICY, PORT], False),
        # The right categories, on each other's resources.
        ("two-faults", [(ENV[0], *POLICY[1:]), (POLICY[0], *ENV[1:])], False),
        ("red-herring", [PORT], True),
        ("red-herring", [NOISE], False),
        ("red-herring", [PORT, NOISE], False),
        ("nothing-wrong", [("no_fault", None)], True),
        ("nothing-wrong", [("no_fault", "Deployment", "checkout")], True),
        ("nothing-wrong", [("unknown", None)], False),
        ("nothing-wrong", [ENV], False),
        ("nothing-wrong", [("no_fault", None), ENV], False),
        ("service-target-port", [("no_fault", None)], False),
        ("service-target-port", [("service_port", None)], False),
    ],
)
def test_grading_several_causes_or_none(make_diagnosis, name, answers, passed):
    first, *others = answers
    diagnosis = make_diagnosis(*first, others=others)
    assert scenarios.grade(ALL[name], diagnosis).passed is passed


@pytest.mark.parametrize("cause", [{"category": "dns"}, {"category": "no_fault", "resource": {}}])
def test_expected_answers_name_a_resource_unless_nothing_is_wrong(cause):
    with pytest.raises(ValueError):
        scenarios.Expected.model_validate(cause)


@pytest.mark.breaks_cluster
@pytest.mark.parametrize("repaired_first", ["checkout", "policy"])
def test_repairing_one_of_two_faults_is_not_enough(cluster, repaired_first):
    scenario = ALL["two-faults"]
    [step], [policy] = scenario.break_.patches, scenario.break_.create

    def repair(fault):
        if fault == "checkout":
            scenarios._apply([scenarios.healthy_manifest(step.target)])
            scenarios._rollout("shop", "checkout")
        else:
            where = ["--namespace", "shop", policy["metadata"]["name"]]
            scenarios._admin(["delete", "networkpolicy", *where])

    scenarios.reset()
    try:
        scenarios.apply_break(scenario)
        repair(repaired_first)
        time.sleep(5)  # long enough for a change to a policy to take effect
        assert scenarios._requests_all(False, 3)
        repair("policy" if repaired_first == "checkout" else "checkout")
        working = scenarios.request_succeeds
        scenarios._wait_for(working, 60, "still broken with both faults repaired")
    finally:
        scenarios.reset()


@pytest.mark.breaks_cluster
def test_the_red_herring_really_is_unrelated(cluster):
    scenario = ALL["red-herring"]
    [step], [noise] = scenario.break_.patches, scenario.break_.create
    scenarios.reset()
    try:
        scenarios.apply_break(scenario)
        scenarios._apply([scenarios.healthy_manifest(step.target)])
        scenarios._wait_for(scenarios.request_succeeds, 60, "orders still fail")
        name = noise["metadata"]["name"]
        ready = "jsonpath={.status.readyReplicas}"
        args = ["get", "deployment", name, "--namespace", "shop", "-o", ready]
        assert scenarios._admin(args).strip() in ("", "0")  # still crashing
    finally:
        scenarios.reset()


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
