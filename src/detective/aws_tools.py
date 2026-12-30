"""Read-only AWS tools for an EKS cluster. This is guardrail layer 1 for AWS.

Each function makes fixed API calls from OPERATIONS. The agent picks a view or
gives a name, never an API call. Layer 2 is the IAM role in infra/eks/reader.tf,
which allows exactly the calls in OPERATIONS (a test compares the two).

The tools always act as that role. If it can't be assumed they fail. They never
fall back to the signed-in person's own access.
"""

from __future__ import annotations

import json
import re
import threading
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, get_args

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from detective.config import AwsTarget, aws_target
from detective.tools import RejectedInput, _truncate

# boto3 service name -> the only API operations these tools can call.
OPERATIONS: dict[str, frozenset[str]] = {
    "iam": frozenset(
        {
            "GetPolicy",
            "GetPolicyVersion",
            "GetRole",
            "GetRolePolicy",
            "ListAttachedRolePolicies",
            "ListOpenIDConnectProviders",
            "ListRolePolicies",
            "ListRoles",
        }
    ),
    "ec2": frozenset(
        {
            "DescribeNetworkInterfaces",
            "DescribeRouteTables",
            "DescribeSecurityGroups",
            "DescribeSubnets",
        }
    ),
    "elbv2": frozenset(
        {
            "DescribeListeners",
            "DescribeLoadBalancers",
            "DescribeTargetGroups",
            "DescribeTargetHealth",
        }
    ),
    "eks": frozenset(
        {
            "DescribeAccessEntry",
            "DescribeAddon",
            "DescribeCluster",
            "DescribeNodegroup",
            "DescribePodIdentityAssociation",
            "ListAccessEntries",
            "ListAddons",
            "ListAssociatedAccessPolicies",
            "ListNodegroups",
            "ListPodIdentityAssociations",
        }
    ),
    "route53": frozenset({"ListHostedZones", "ListResourceRecordSets"}),
    "cloudtrail": frozenset({"LookupEvents"}),
}

NetworkView = Literal[
    "subnets", "route_tables", "security_groups", "network_interfaces", "load_balancers"
]
EksView = Literal["cluster", "nodegroups", "addons", "access_entries", "pod_identity"]
EventSource = Literal[
    "ec2", "ecr", "eks", "elasticloadbalancing", "iam", "kms", "route53", "s3", "sts"
]

MAX_ITEMS = 200
MAX_LOAD_BALANCERS = 10
MAX_EVENTS_SCANNED = 500
MAX_EVENTS_SHOWN = 30
MAX_MINUTES = 24 * 60

# These services are global, and CloudTrail records their events in one region.
GLOBAL_EVENT_REGION = "us-east-1"
GLOBAL_EVENT_SOURCES = frozenset({"iam", "route53"})

_ROLE_NAME = re.compile(r"[A-Za-z0-9_+=,.@-]{1,64}")
_ZONE_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?\.?")


class AwsError(RuntimeError):
    """An AWS call failed."""


# --- Access: every call goes through the read-only role ---

_lock = threading.Lock()
_cached: tuple[AwsTarget, datetime, boto3.Session] | None = None


def _target() -> AwsTarget:
    target = aws_target()
    if target is None:
        raise AwsError("no AWS cluster is configured. Run ./scripts/aws-up.sh first.")
    return target


def _session() -> boto3.Session:
    """A session that acts as the read-only role, renewed before it expires."""
    global _cached
    target = _target()
    with _lock:
        if _cached:
            cached_target, expires, session = _cached
            if cached_target == target and expires - datetime.now(UTC) > timedelta(minutes=5):
                return session
        granted = boto3.client("sts", region_name=target.region).assume_role(
            RoleArn=target.reader_role_arn, RoleSessionName="k8s-detective", DurationSeconds=3600
        )["Credentials"]
        session = boto3.Session(
            aws_access_key_id=granted["AccessKeyId"],
            aws_secret_access_key=granted["SecretAccessKey"],
            aws_session_token=granted["SessionToken"],
            region_name=target.region,
        )
        _cached = (target, granted["Expiration"], session)
        return session


def _client(service: str, region: str | None = None) -> Any:
    config = Config(
        connect_timeout=5, read_timeout=15, retries={"mode": "standard", "total_max_attempts": 4}
    )
    return _session().client(service, region_name=region, config=config)


def _method(service: str, operation: str, region: str | None = None) -> tuple[Any, str]:
    if operation not in OPERATIONS.get(service, ()):
        raise RejectedInput(f"{service} {operation} is not an allowed AWS call")
    client = _client(service, region)
    names = client.meta.method_to_api_mapping
    return client, next(name for name, api in names.items() if api == operation)


def _wrap(operation: str, exc: Exception) -> AwsError:
    if isinstance(exc, ClientError):
        error = exc.response.get("Error", {})
        return AwsError(f"{operation} failed: {error.get('Code')}: {error.get('Message')}")
    return AwsError(f"{operation} failed: {exc}")


def _call(service: str, operation: str, **params: Any) -> dict[str, Any]:
    try:
        client, method = _method(service, operation)
        return getattr(client, method)(**params)
    except (ClientError, BotoCoreError) as exc:
        raise _wrap(operation, exc) from exc


def _list(
    service: str,
    operation: str,
    key: str,
    *,
    limit: int = MAX_ITEMS,
    region: str | None = None,
    **params: Any,
) -> list[Any]:
    """Read every page up to a limit. Says so in the list when there is more."""
    try:
        client, method = _method(service, operation, region)
        if not client.can_paginate(method):
            return getattr(client, method)(**params)[key]
        pages = client.get_paginator(method).paginate(
            **params, PaginationConfig={"MaxItems": limit}
        )
        result = pages.build_full_result()
    except (ClientError, BotoCoreError) as exc:
        raise _wrap(operation, exc) from exc
    items = result.get(key, [])
    return [*items, f"(only the first {limit} are shown)"] if result.get("NextToken") else items


# --- Output ---


def _show(data: Any) -> str:
    return _truncate(json.dumps(data, indent=1, default=str)) if data else "(none found)"


def _pick(item: Any, *fields: str) -> Any:
    """Keep only the named fields that have a value. Notes pass through as they are."""
    if not isinstance(item, dict):
        return item
    return {field: item[field] for field in fields if item.get(field) not in (None, "", [], {})}


def _tags(item: dict[str, Any]) -> dict[str, str]:
    return {tag["Key"]: tag["Value"] for tag in item.get("Tags") or item.get("TagSet") or []}


def _choice(value: str, choices: Any, field: str) -> str:
    if value not in get_args(choices):
        raise RejectedInput(f"{field} must be one of: {', '.join(get_args(choices))}")
    return value


# --- Tools ---


def aws_iam(role_name: str | None = None) -> str:
    """Show one IAM role: who can assume it (trust policy) and what it allows.

    Without role_name, list the account's roles and its OIDC identity providers.
    role_name is the last part of a role ARN.
    """
    if role_name is None:
        roles = _list("iam", "ListRoles", "Roles")
        providers = _call("iam", "ListOpenIDConnectProviders")["OpenIDConnectProviderList"]
        return _show(
            {
                "roles": [
                    role["RoleName"] if isinstance(role, dict) else role
                    for role in roles
                    if not (isinstance(role, dict) and role["Path"].startswith("/aws-service-role"))
                ],
                "oidc_providers": [provider["Arn"] for provider in providers],
            }
        )
    if not _ROLE_NAME.fullmatch(role_name):
        raise RejectedInput(f"role_name {role_name!r} is not a valid IAM role name")

    role = _call("iam", "GetRole", RoleName=role_name)["Role"]
    attached: list[Any] = []
    for policy in _list("iam", "ListAttachedRolePolicies", "AttachedPolicies", RoleName=role_name):
        if not isinstance(policy, dict):
            attached.append(policy)
            continue
        arn = policy["PolicyArn"]
        entry: dict[str, Any] = {"arn": arn}
        # AWS's own policies are long and publicly documented. The name is enough.
        if ":iam::aws:policy/" not in arn:
            version = _call("iam", "GetPolicy", PolicyArn=arn)["Policy"]["DefaultVersionId"]
            entry["document"] = _call("iam", "GetPolicyVersion", PolicyArn=arn, VersionId=version)[
                "PolicyVersion"
            ]["Document"]
        attached.append(entry)
    inline = {
        name: _call("iam", "GetRolePolicy", RoleName=role_name, PolicyName=name)["PolicyDocument"]
        for name in _list("iam", "ListRolePolicies", "PolicyNames", RoleName=role_name)
    }
    return _show(
        {
            "arn": role["Arn"],
            "trust_policy": role["AssumeRolePolicyDocument"],
            "permissions_boundary": role.get("PermissionsBoundary"),
            "attached_policies": attached,
            "inline_policies": inline,
        }
    )


def _security_group(group: Any) -> Any:
    if not isinstance(group, dict):
        return group

    def rules(permissions: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "protocol": "all" if rule["IpProtocol"] == "-1" else rule["IpProtocol"],
                "ports": f"{rule['FromPort']}-{rule['ToPort']}" if "FromPort" in rule else "all",
                "peers": [
                    *(peer["CidrIp"] for peer in rule.get("IpRanges", [])),
                    *(peer["CidrIpv6"] for peer in rule.get("Ipv6Ranges", [])),
                    *(peer["GroupId"] for peer in rule.get("UserIdGroupPairs", [])),
                    *(peer["PrefixListId"] for peer in rule.get("PrefixListIds", [])),
                ],
            }
            for rule in permissions
        ]

    return {
        **_pick(group, "GroupId", "GroupName", "Description"),
        "inbound": rules(group["IpPermissions"]),
        "outbound": rules(group["IpPermissionsEgress"]),
        "tags": _tags(group),
    }


def _load_balancer(balancer: dict[str, Any]) -> dict[str, Any]:
    arn = balancer["LoadBalancerArn"]
    groups = []
    for group in _list("elbv2", "DescribeTargetGroups", "TargetGroups", LoadBalancerArn=arn):
        health = _call("elbv2", "DescribeTargetHealth", TargetGroupArn=group["TargetGroupArn"])
        groups.append(
            {
                **_pick(
                    group, "TargetGroupName", "TargetType", "Protocol", "Port",
                    "HealthCheckProtocol", "HealthCheckPort", "HealthCheckPath",
                ),
                "targets": [
                    {**_pick(target["Target"], "Id", "Port"), **target["TargetHealth"]}
                    for target in health["TargetHealthDescriptions"]
                ],
            }
        )  # fmt: skip
    listeners = _list("elbv2", "DescribeListeners", "Listeners", LoadBalancerArn=arn)
    return {
        **_pick(
            balancer, "LoadBalancerName", "DNSName", "Type", "Scheme", "State", "SecurityGroups"
        ),
        "subnets": [zone["SubnetId"] for zone in balancer.get("AvailabilityZones", [])],
        "listeners": [_pick(listener, "Protocol", "Port") for listener in listeners],
        "target_groups": groups,
    }


def aws_network(view: NetworkView) -> str:
    """Show one part of the cluster's AWS network, limited to the cluster's own VPC.

    load_balancers includes listeners and the health of each target.
    network_interfaces shows which security groups apply to which IP addresses.
    """
    _choice(view, NetworkView, "view")
    vpc = _describe_cluster()["resourcesVpcConfig"]["vpcId"]
    if view == "load_balancers":
        found = [
            balancer
            for balancer in _list("elbv2", "DescribeLoadBalancers", "LoadBalancers")
            if isinstance(balancer, dict) and balancer.get("VpcId") == vpc
        ]
        shown: list[Any] = [_load_balancer(balancer) for balancer in found[:MAX_LOAD_BALANCERS]]
        if len(found) > MAX_LOAD_BALANCERS:
            shown.append(f"(only the first {MAX_LOAD_BALANCERS} are shown)")
        return _show(shown)

    in_vpc = {"Filters": [{"Name": "vpc-id", "Values": [vpc]}]}
    if view == "security_groups":
        groups = _list("ec2", "DescribeSecurityGroups", "SecurityGroups", **in_vpc)
        return _show([_security_group(group) for group in groups])
    if view == "route_tables":
        tables = _list("ec2", "DescribeRouteTables", "RouteTables", **in_vpc)
        return _show([_pick(t, "RouteTableId", "Associations", "Routes") for t in tables])
    if view == "network_interfaces":
        interfaces = _list("ec2", "DescribeNetworkInterfaces", "NetworkInterfaces", **in_vpc)
        return _show(
            [
                {
                    **_pick(item, "NetworkInterfaceId", "Description", "SubnetId", "Status"),
                    "ips": [ip["PrivateIpAddress"] for ip in item.get("PrivateIpAddresses", [])],
                    "security_groups": [group["GroupId"] for group in item.get("Groups", [])],
                }
                if isinstance(item, dict)
                else item
                for item in interfaces
            ]
        )
    subnets = _list("ec2", "DescribeSubnets", "Subnets", **in_vpc)
    fields = (
        "SubnetId", "AvailabilityZone", "CidrBlock", "AvailableIpAddressCount",
        "MapPublicIpOnLaunch",
    )  # fmt: skip
    return _show(
        [{**_pick(s, *fields), "tags": _tags(s)} if isinstance(s, dict) else s for s in subnets]
    )


def _describe_cluster() -> dict[str, Any]:
    return _call("eks", "DescribeCluster", name=_target().cluster_name)["cluster"]


def aws_eks(view: EksView) -> str:
    """Show one part of the EKS cluster's own configuration.

    access_entries lists which IAM identities can use the Kubernetes API.
    pod_identity lists which service accounts are given an IAM role that way.
    """
    _choice(view, EksView, "view")
    if view == "cluster":
        return _show(
            _pick(
                _describe_cluster(), "name", "version", "status", "health", "roleArn",
                "resourcesVpcConfig", "accessConfig", "identity", "tags",
            )
        )  # fmt: skip

    name = _target().cluster_name
    if view == "nodegroups":
        return _show(
            [
                _pick(
                    _call("eks", "DescribeNodegroup", clusterName=name, nodegroupName=group)[
                        "nodegroup"
                    ],
                    "nodegroupName", "status", "health", "nodeRole", "subnets", "instanceTypes",
                    "amiType", "scalingConfig", "labels", "taints",
                )
                for group in _list("eks", "ListNodegroups", "nodegroups", clusterName=name)
            ]
        )  # fmt: skip
    if view == "addons":
        return _show(
            [
                _pick(
                    _call("eks", "DescribeAddon", clusterName=name, addonName=addon)["addon"],
                    "addonName", "addonVersion", "status", "health", "serviceAccountRoleArn",
                    "podIdentityAssociations", "configurationValues",
                )
                for addon in _list("eks", "ListAddons", "addons", clusterName=name)
            ]
        )  # fmt: skip
    if view == "access_entries":
        entries = []
        for arn in _list("eks", "ListAccessEntries", "accessEntries", clusterName=name):
            who = {"clusterName": name, "principalArn": arn}
            entry = _call("eks", "DescribeAccessEntry", **who)["accessEntry"]
            policies = _list(
                "eks", "ListAssociatedAccessPolicies", "associatedAccessPolicies", **who
            )
            entries.append(
                {
                    **_pick(entry, "principalArn", "type", "username", "kubernetesGroups"),
                    "policies": [_pick(p, "policyArn", "accessScope") for p in policies],
                }
            )
        return _show(entries)
    found = _list("eks", "ListPodIdentityAssociations", "associations", clusterName=name)
    return _show(
        [
            _pick(
                _call(
                    "eks",
                    "DescribePodIdentityAssociation",
                    clusterName=name,
                    associationId=item["associationId"],
                )["association"],
                "namespace",
                "serviceAccount",
                "roleArn",
            )
            for item in found
        ]
    )


def aws_route53(zone_name: str | None = None) -> str:
    """List the account's Route 53 hosted zones, or the records in one zone.

    zone_name looks like example.com.
    """
    zones = [
        zone
        for zone in _list("route53", "ListHostedZones", "HostedZones")
        if isinstance(zone, dict)
    ]
    if zone_name is None:
        return _show(
            [
                {
                    **_pick(zone, "Id", "Name", "ResourceRecordSetCount"),
                    "private": zone.get("Config", {}).get("PrivateZone", False),
                }
                for zone in zones
            ]
        )
    if not _ZONE_NAME.fullmatch(zone_name):
        raise RejectedInput(f"zone_name {zone_name!r} is not a valid DNS name")
    matches = [zone for zone in zones if zone["Name"].rstrip(".") == zone_name.rstrip(".")]
    if not matches:
        return f"(no hosted zone named {zone_name})"
    # A public and a private zone can share a name.
    return _show(
        {
            zone["Id"]: [
                _pick(record, "Name", "Type", "TTL", "ResourceRecords", "AliasTarget")
                for record in _list(
                    "route53", "ListResourceRecordSets", "ResourceRecordSets",
                    HostedZoneId=zone["Id"],
                )
            ]
            for zone in matches
        }
    )  # fmt: skip


def aws_cloudtrail(source: EventSource, minutes: int = 60) -> str:
    """List recent failed AWS API calls to one service, newest first, with who made them.

    Events can take several minutes to appear. Reads and writes of S3 objects
    are not recorded here.
    """
    _choice(source, EventSource, "source")
    if not 1 <= minutes <= MAX_MINUTES:
        raise RejectedInput(f"minutes must be between 1 and {MAX_MINUTES}")
    now = datetime.now(UTC)
    events = _list(
        "cloudtrail",
        "LookupEvents",
        "Events",
        limit=MAX_EVENTS_SCANNED,
        region=GLOBAL_EVENT_REGION if source in GLOBAL_EVENT_SOURCES else None,
        LookupAttributes=[
            {"AttributeKey": "EventSource", "AttributeValue": f"{source}.amazonaws.com"}
        ],
        StartTime=now - timedelta(minutes=minutes),
        EndTime=now,
    )
    own_role = _target().reader_role_arn.rpartition("/")[2]
    failures: list[Any] = []
    for event in events:
        if not isinstance(event, dict):
            continue
        detail = json.loads(event["CloudTrailEvent"])
        caller = detail.get("userIdentity", {})
        who = caller.get("arn") or caller.get("userName") or caller.get("principalId")
        error = detail.get("errorCode")
        # Leave out successes, dry runs, and errors caused by these tools themselves.
        if (
            not error
            or error.endswith("DryRunOperation")
            or f":assumed-role/{own_role}/" in (who or "")
        ):
            continue
        failures.append(
            {**_pick(detail, "eventTime", "eventName", "errorCode", "errorMessage"), "caller": who}
        )
    scanned = sum(isinstance(event, dict) for event in events)
    if not failures:
        return f"(no failed {source} calls among the latest {scanned} in {minutes} minutes)"
    shown = failures[:MAX_EVENTS_SHOWN]
    if len(failures) > len(shown):
        shown.append(f"({len(failures) - len(shown)} older failures not shown)")
    if scanned < len(events):
        shown.append(f"(only the latest {scanned} calls were checked)")
    return _show(shown)


ALL_TOOLS = (aws_iam, aws_network, aws_eks, aws_route53, aws_cloudtrail)
