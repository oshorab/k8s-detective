"""The AWS break and restore code, with Terraform replaced by a stand-in."""

from __future__ import annotations

import json
import re

import pytest

from detective import aws_failures
from detective.aws_failures import TerraformError
from detective.config import ROOT


def plan(*changes):
    return {"resource_changes": [{"address": a, "change": {"actions": b}} for a, b in changes]}


@pytest.fixture
def terraform(monkeypatch, tmp_path):
    """Records the commands. Set .plan to choose what Terraform says it will do."""

    class Fake:
        def __init__(self):
            self.plan = plan()
            self.calls = []

    fake = Fake()

    def run(*args):
        fake.calls.append(args)
        return json.dumps(fake.plan) if args[0] == "show" else ""

    monkeypatch.setattr(aws_failures, "_terraform", run)
    monkeypatch.setattr(aws_failures, "MARKER", tmp_path / "aws-failure")
    monkeypatch.setattr(aws_failures, "PERMISSION_CHECKS", {})
    return fake


def test_expected_changes_are_allowed():
    assert not aws_failures.unexpected_changes(
        plan(
            ("aws_subnet.public[0]", ["update"]),
            ("aws_iam_role_policy_attachment.ebs_csi[0]", ["delete"]),
            ("aws_iam_role_policy_attachment.ebs_csi[0]", ["create"]),
            ("aws_eks_cluster.main", ["no-op"]),
            ("data.aws_security_group.cluster", ["read"]),
        )
    )


@pytest.mark.parametrize(
    ("address", "actions"),
    [
        ("aws_eks_cluster.main", ["update"]),
        ("aws_vpc.main", ["delete"]),
        ("aws_subnet.public[0]", ["delete", "create"]),  # a replacement
        ("aws_subnet.public[0]", ["delete"]),
        ('aws_iam_role.pod["ebs-csi"]', ["update"]),
        ("aws_iam_role_policy.reader", ["update"]),
    ],
)
def test_anything_else_stops_before_apply(terraform, address, actions):
    terraform.plan = plan((address, actions))
    with pytest.raises(TerraformError, match="nothing was changed"):
        aws_failures.break_setting("subnet-tags")
    assert [call[0] for call in terraform.calls] == ["plan", "show"]


def test_break_then_restore(terraform):
    assert aws_failures.restore() is False
    assert terraform.calls == []  # healthy, so no slow Terraform run
    aws_failures.break_setting("ebs-csi")
    assert "-var=failure=ebs-csi" in terraform.calls[0]
    assert aws_failures.restore() is True
    assert "-var=failure=" in terraform.calls[3]
    assert aws_failures.restore() is False


def test_an_interrupted_break_is_still_restored(terraform):
    terraform.plan = plan(("aws_vpc.main", ["delete"]))
    with pytest.raises(TerraformError):
        aws_failures.break_setting("ebs-csi")
    terraform.plan = plan()
    assert aws_failures.restore() is True


def test_waits_for_a_steady_answer(terraform, monkeypatch, tmp_path):
    values = tmp_path / "scenario.json"
    values.write_text("{}")
    monkeypatch.setattr(aws_failures, "SCENARIO_VALUES", values)
    monkeypatch.setattr(aws_failures.time, "sleep", lambda seconds: None)
    # Still allowed, refused, allowed again by a server that is behind, then refused.
    answers = iter([True, False, False, True] + [False] * aws_failures.STEADY_ANSWERS)
    monkeypatch.setattr(
        aws_failures, "PERMISSION_CHECKS", {"ebs-csi": lambda values: next(answers)}
    )
    aws_failures.break_setting("ebs-csi")
    assert next(answers, "used up") == "used up"


def test_unknown_failure_is_rejected(terraform):
    with pytest.raises(TerraformError):
        aws_failures.break_setting("typo")
    assert terraform.calls == []


def test_terraform_knows_the_same_failures():
    text = (ROOT / "infra/eks/variables.tf").read_text().split('variable "failure"')[1]
    listed = re.search(r"\[(.*?)\]", text, re.DOTALL)[1]
    assert set(re.findall(r'"([a-z-]+)"', listed)) == set(aws_failures.CHANGES)
