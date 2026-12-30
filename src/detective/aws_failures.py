"""Break and restore one AWS setting, for the AWS scenarios.

The breaks live in infra/eks, behind one Terraform variable. This runs Terraform
with the signed-in person's own access, so it checks every plan first: only the
settings the scenarios use can change. Anything else stops it.
"""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import boto3
from botocore import UNSIGNED
from botocore.config import Config
from botocore.exceptions import ClientError

from detective import kubectl
from detective.config import ADMIN_KUBECONFIG, ROOT, SCENARIO_VALUES, STATE_DIR, aws_target

TERRAFORM_DIR = ROOT / "infra" / "eks"
# Written before a break and removed after a restore, so an interrupted run is
# still repaired by the next reset.
MARKER = STATE_DIR / "aws-failure"

_UPDATE = frozenset({"update"})
_COUNT = frozenset({"create", "delete"})
# Failure -> the resources it may change, and how.
CHANGES: dict[str, dict[str, frozenset[str]]] = {
    "external-dns": {"aws_iam_role_policy.external_dns": _UPDATE},
    "irsa-trust": {'aws_iam_role.pod["receipts"]': _UPDATE},
    "subnet-tags": {"aws_subnet.public[0]": _UPDATE, "aws_subnet.public[1]": _UPDATE},
    "security-group": {"aws_vpc_security_group_ingress_rule.pods_from_web[0]": _COUNT},
    "ecr-pull": {
        'aws_iam_role_policy_attachment.node["AmazonEC2ContainerRegistryPullOnly"]': _COUNT
    },
    "ebs-csi": {"aws_iam_role_policy_attachment.ebs_csi[0]": _COUNT},
    "access-entry": {
        "aws_eks_access_entry.deployer[0]": _COUNT,
        "aws_eks_access_policy_association.deployer[0]": _COUNT,
    },
}


class TerraformError(RuntimeError):
    pass


def _terraform(*args: str) -> str:
    command = ["terraform", f"-chdir={TERRAFORM_DIR}", *args]
    env = os.environ | {"TF_IN_AUTOMATION": "1"}
    try:
        result = subprocess.run(
            command, capture_output=True, text=True, timeout=600, check=False, env=env
        )
    except FileNotFoundError as exc:
        raise TerraformError("terraform is not installed") from exc
    except subprocess.TimeoutExpired as exc:
        raise TerraformError(f"terraform {args[0]} timed out") from exc
    if result.returncode != 0:
        raise TerraformError(f"terraform {args[0]} failed:\n{result.stderr.strip()[-2000:]}")
    return result.stdout


def unexpected_changes(plan: dict[str, Any]) -> list[str]:
    """Everything in a plan that no scenario is allowed to do."""
    allowed = {address: how for group in CHANGES.values() for address, how in group.items()}
    found = []
    for change in plan.get("resource_changes", []):
        actions = set(change["change"]["actions"]) - {"no-op", "read"}
        if not actions:
            continue
        # A replacement is both create and delete, and is never expected.
        if len(actions) > 1 or not actions <= allowed.get(change["address"], frozenset()):
            found.append(f"{'+'.join(sorted(actions))} {change['address']}")
    return found


def _apply(failure: str) -> None:
    with tempfile.TemporaryDirectory(prefix="detective-tf-") as folder:
        path = str(Path(folder) / "plan")
        quiet = ("-input=false", "-no-color")
        _terraform("plan", *quiet, f"-var=failure={failure}", f"-out={path}")
        plan = json.loads(_terraform("show", "-json", path))
        if unexpected := unexpected_changes(plan):
            raise TerraformError(
                "Terraform wants to change more than a scenario may, so nothing was changed: "
                + ", ".join(unexpected)
            )
        _terraform("apply", *quiet, path)


# --- Waiting for AWS to enforce a changed permission ---
#
# A removed permission can keep working for minutes, and a restored one can stay
# refused. So ask as the pod would, with requests that can never change anything.


def _pod_session(namespace: str, service_account: str, role_arn: str) -> boto3.Session:
    args = ["create", "token", service_account, "--namespace", namespace]
    token = kubectl.run(ADMIN_KUBECONFIG, [*args, "--audience=sts.amazonaws.com"]).strip()
    region = aws_target().region
    sts = boto3.client("sts", region_name=region, config=Config(signature_version=UNSIGNED))
    granted = sts.assume_role_with_web_identity(
        RoleArn=role_arn, RoleSessionName="permission-check", WebIdentityToken=token
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=granted["AccessKeyId"],
        aws_secret_access_key=granted["SecretAccessKey"],
        aws_session_token=granted["SessionToken"],
        region_name=region,
    )


def _can_change_dns(values: dict[str, str]) -> bool:
    """Delete a record that doesn't exist. Route 53 refuses it either way."""
    record = {
        "Name": "permission-check.shop.internal",
        "Type": "A",
        "TTL": 60,
        "ResourceRecords": [{"Value": "192.0.2.1"}],
    }
    route53 = _pod_session("external-dns", "external-dns", values["external_dns_role_arn"]).client(
        "route53"
    )
    return _allowed(
        "InvalidChangeBatch",
        "AccessDenied",
        lambda: route53.change_resource_record_sets(
            HostedZoneId=values["zone_id"],
            ChangeBatch={"Changes": [{"Action": "DELETE", "ResourceRecordSet": record}]},
        ),
    )


def _can_create_disks(values: dict[str, str]) -> bool:
    ec2 = _pod_session("kube-system", "ebs-csi-controller-sa", values["ebs_csi_role_arn"]).client(
        "ec2"
    )
    tags = [
        {"Key": "ebs.csi.aws.com/cluster", "Value": "true"},
        {"Key": "CSIVolumeName", "Value": "permission-check"},
    ]
    return _allowed(
        "DryRunOperation",
        "UnauthorizedOperation",
        lambda: ec2.create_volume(
            DryRun=True,
            AvailabilityZone=f"{aws_target().region}a",
            Size=1,
            VolumeType="gp3",
            TagSpecifications=[{"ResourceType": "volume", "Tags": tags}],
        ),
    )


def _allowed(yes: str, no: str, request: Callable[[], Any]) -> bool:
    try:
        request()
    except ClientError as exc:
        if (code := exc.response["Error"]["Code"]) in (yes, no):
            return code == yes
        raise TerraformError(f"unexpected answer to a permission check: {exc}") from exc
    raise TerraformError("a permission check was accepted, but should never be")


PERMISSION_CHECKS: dict[str, Callable[[dict[str, str]], bool]] = {
    "external-dns": _can_change_dns,
    "ebs-csi": _can_create_disks,
}
STEADY_ANSWERS = 8  # in a row, because AWS's servers don't all change at once


def _wait_for_permission(failure: str, allowed: bool, timeout: float = 900) -> None:
    if (check := PERMISSION_CHECKS.get(failure)) is None:
        return
    values = json.loads(SCENARIO_VALUES.read_text())
    deadline, steady = time.monotonic() + timeout, 0
    while steady < STEADY_ANSWERS:
        if time.monotonic() > deadline:
            raise TerraformError(f"{failure}: AWS did not apply the change within {timeout:g}s")
        steady = steady + 1 if check(values) is allowed else 0
        time.sleep(4)


def break_setting(failure: str) -> None:
    if failure not in CHANGES:
        raise TerraformError(f"unknown AWS failure {failure!r}")
    MARKER.write_text(failure)
    _apply(failure)
    _wait_for_permission(failure, allowed=False)


def restore() -> bool:
    """Undo a break. Returns False, quickly, when nothing is broken."""
    if not MARKER.exists():
        return False
    failure = MARKER.read_text()
    _apply("")
    _wait_for_permission(failure, allowed=True)
    MARKER.unlink()
    return True
