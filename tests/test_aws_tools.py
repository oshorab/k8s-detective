"""The AWS tools, against AWS's own API definitions but never the real AWS.

botocore's Stubber checks every request and response against the service model,
so a wrong parameter or field name fails here.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.stub import ANY, Stubber

from detective import aws_tools
from detective.agent import build_options
from detective.config import ROOT, Limits
from detective.mcp_server import build_server
from detective.tools import RejectedInput

READER = "arn:aws:iam::123456789012:role/k8s-detective-reader"
APP_ROLE = "arn:aws:iam::123456789012:role/app"
IAM_PREFIX = {"elbv2": "elasticloadbalancing"}
FAKE_KEYS = {
    "region_name": "us-west-2",
    "aws_access_key_id": "x",
    "aws_secret_access_key": "x",
}


@pytest.fixture
def target(monkeypatch, tmp_path):
    path = tmp_path / "aws.json"
    path.write_text(
        json.dumps({"region": "us-west-2", "cluster_name": "c", "reader_role_arn": READER})
    )
    monkeypatch.setenv("DETECTIVE_AWS_CONFIG", str(path))
    monkeypatch.setattr(aws_tools, "_cached", None)


@pytest.fixture
def aws(monkeypatch, target):
    """aws("iam") gives a stub to queue responses on. Any other call fails."""
    stubs: dict[str, Stubber] = {}
    regions: list[tuple[str, str | None]] = []

    def stub(service: str) -> Stubber:
        if service not in stubs:
            stubs[service] = Stubber(boto3.client(service, **FAKE_KEYS))
            stubs[service].activate()
        return stubs[service]

    def client(service, region=None):
        regions.append((service, region))
        return stub(service).client

    monkeypatch.setattr(aws_tools, "_client", client)
    stub.regions = regions
    yield stub
    for used in stubs.values():
        used.assert_no_pending_responses()


def add_cluster(aws, **extra):
    cluster = {"name": "c", "resourcesVpcConfig": {"vpcId": "vpc-1"}, **extra}
    aws("eks").add_response("describe_cluster", {"cluster": cluster}, {"name": "c"})


# --- Guardrails ---


def test_iam_role_allows_exactly_the_calls_the_tools_make():
    policy = (ROOT / "infra/eks/reader.tf").read_text().split('"aws_iam_role_policy"')[1]
    allowed = set(re.findall(r'"([a-z0-9]+:[A-Za-z*]+)"', policy))
    used = {
        f"{IAM_PREFIX.get(service, service)}:{operation}"
        for service, operations in aws_tools.OPERATIONS.items()
        for operation in operations
    }
    assert allowed == used


def test_every_operation_only_reads():
    for operations in aws_tools.OPERATIONS.values():
        for operation in operations:
            assert operation.startswith(("Get", "List", "Describe", "Lookup"))


@pytest.mark.parametrize(
    ("service", "operation"),
    [("iam", "PutRolePolicy"), ("s3", "GetObject"), ("eks", "describe_cluster")],
)
def test_calls_outside_the_list_are_refused(aws, service, operation):
    with pytest.raises(RejectedInput):
        aws_tools._call(service, operation)


@pytest.mark.parametrize("bad", ["", "a b", "../x", "role/x", "arn:aws:iam::1:role/x", "x\n"])
def test_bad_input_is_refused_before_calling_aws(aws, bad):
    for attempt in (
        lambda: aws_tools.aws_iam(bad),
        lambda: aws_tools.aws_network(bad),
        lambda: aws_tools.aws_eks(bad),
        lambda: aws_tools.aws_cloudtrail(bad),
        lambda: aws_tools.aws_cloudtrail("sts", minutes=0),
        lambda: aws_tools.aws_cloudtrail("sts", minutes=aws_tools.MAX_MINUTES + 1),
    ):
        with pytest.raises(RejectedInput):
            attempt()
    assert aws.regions == []


def test_tools_always_act_as_the_reader_role(monkeypatch, target):
    sts = boto3.client("sts", **FAKE_KEYS)
    grant = {
        "AccessKeyId": "READERKEY1234567",
        "SecretAccessKey": "s",
        "SessionToken": "t",
        "Expiration": datetime.now(UTC) + timedelta(hours=1),
    }
    with Stubber(sts) as stub:
        stub.add_response(
            "assume_role",
            {"Credentials": grant},
            {"RoleArn": READER, "RoleSessionName": ANY, "DurationSeconds": 3600},
        )
        monkeypatch.setattr(aws_tools.boto3, "client", lambda *a, **k: sts)
        first, second = aws_tools._session(), aws_tools._session()  # one grant, reused
        stub.assert_no_pending_responses()
    assert first is second
    assert first.get_credentials().access_key == "READERKEY1234567"


def test_an_expiring_grant_is_renewed(monkeypatch, target):
    sts = boto3.client("sts", **FAKE_KEYS)
    with Stubber(sts) as stub:
        for minutes in (4, 60):
            grant = {
                "AccessKeyId": f"READERKEY{minutes:07}",
                "SecretAccessKey": "s",
                "SessionToken": "t",
                "Expiration": datetime.now(UTC) + timedelta(minutes=minutes),
            }
            stub.add_response("assume_role", {"Credentials": grant})
        monkeypatch.setattr(aws_tools.boto3, "client", lambda *a, **k: sts)
        aws_tools._session()
        assert aws_tools._session().get_credentials().access_key.endswith("60")


def test_no_fallback_when_the_role_cannot_be_assumed(monkeypatch, target):
    sts = boto3.client("sts", **FAKE_KEYS)
    with Stubber(sts) as stub:
        stub.add_client_error("assume_role", "AccessDenied", "not allowed")
        monkeypatch.setattr(aws_tools.boto3, "client", lambda *a, **k: sts)
        with pytest.raises(aws_tools.AwsError, match="AccessDenied"):
            aws_tools.aws_iam("app")


def test_aws_tools_exist_only_when_a_cluster_is_configured(monkeypatch, target):
    def names():
        served = {tool.name for tool in asyncio.run(build_server().list_tools())}
        options = build_options("m", Limits(), "/tmp")
        assert {f"mcp__k8s__{name}" for name in served} == set(options.allowed_tools)
        return {name for name in served if name.startswith("aws_")}

    assert names() == {"aws_iam", "aws_network", "aws_eks", "aws_route53", "aws_cloudtrail"}
    monkeypatch.delenv("DETECTIVE_AWS_CONFIG")
    monkeypatch.setattr("detective.config.TARGET", "local")
    assert names() == set()
    with pytest.raises(aws_tools.AwsError, match="aws-up.sh"):
        aws_tools.aws_eks("cluster")


# --- What each tool shows ---


def test_iam_role(aws):
    iam = aws("iam")
    trust = {"Statement": [{"Action": "sts:AssumeRoleWithWebIdentity"}]}
    custom = "arn:aws:iam::123456789012:policy/custom"
    managed = "arn:aws:iam::aws:policy/AmazonEKS_CNI_Policy"
    iam.add_response(
        "get_role",
        {
            "Role": {
                "Path": "/",
                "RoleName": "app",
                "RoleId": "AROAAAAAAAAAAAAAAAAA",
                "Arn": APP_ROLE,
                "CreateDate": datetime.now(UTC),
                "AssumeRolePolicyDocument": json.dumps(trust),
            }
        },
        {"RoleName": "app"},
    )
    iam.add_response(
        "list_attached_role_policies",
        {"AttachedPolicies": [{"PolicyArn": managed}, {"PolicyArn": custom}]},
        {"RoleName": "app"},
    )
    iam.add_response("get_policy", {"Policy": {"DefaultVersionId": "v3"}}, {"PolicyArn": custom})
    iam.add_response(
        "get_policy_version",
        {"PolicyVersion": {"Document": "CUSTOM-DOC"}},
        {"PolicyArn": custom, "VersionId": "v3"},
    )
    iam.add_response("list_role_policies", {"PolicyNames": ["inline"]}, {"RoleName": "app"})
    iam.add_response(
        "get_role_policy",
        {"RoleName": "app", "PolicyName": "inline", "PolicyDocument": "INLINE-DOC"},
        {"RoleName": "app", "PolicyName": "inline"},
    )
    shown = json.loads(aws_tools.aws_iam("app"))
    assert "AssumeRoleWithWebIdentity" in str(shown["trust_policy"])
    assert shown["attached_policies"] == [
        {"arn": managed},
        {"arn": custom, "document": "CUSTOM-DOC"},
    ]
    assert shown["inline_policies"] == {"inline": "INLINE-DOC"}


def test_iam_list_leaves_out_service_linked_roles(aws):
    def role(name, path):
        return {
            "Path": path,
            "RoleName": name,
            "RoleId": "AROAAAAAAAAAAAAAAAAA",
            "Arn": APP_ROLE,
            "CreateDate": datetime.now(UTC),
        }

    roles = [role("app", "/"), role("linked", "/aws-service-role/eks.amazonaws.com/")]
    aws("iam").add_response("list_roles", {"Roles": roles})
    aws("iam").add_response(
        "list_open_id_connect_providers", {"OpenIDConnectProviderList": [{"Arn": READER}]}
    )
    assert json.loads(aws_tools.aws_iam()) == {"roles": ["app"], "oidc_providers": [READER]}


def test_missing_role_is_a_readable_error(aws):
    aws("iam").add_client_error("get_role", "NoSuchEntity", "role not found")
    with pytest.raises(aws_tools.AwsError, match="GetRole failed: NoSuchEntity: role not found"):
        aws_tools.aws_iam("gone")


def in_vpc():
    return {"Filters": [{"Name": "vpc-id", "Values": ["vpc-1"]}]}


def test_subnets_show_tags(aws):
    add_cluster(aws)
    tags = [{"Key": "kubernetes.io/role/elb", "Value": "1"}]
    aws("ec2").add_response(
        "describe_subnets",
        {"Subnets": [{"SubnetId": "a", "Tags": tags}, {"SubnetId": "b"}]},
        in_vpc(),
    )
    shown = json.loads(aws_tools.aws_network("subnets"))
    assert [subnet["tags"] for subnet in shown] == [{"kubernetes.io/role/elb": "1"}, {}]


def test_security_groups_show_ports_and_peers(aws):
    add_cluster(aws)
    group = {
        "GroupId": "sg-1",
        "GroupName": "nodes",
        "IpPermissions": [
            {
                "IpProtocol": "tcp",
                "FromPort": 8080,
                "ToPort": 8080,
                "UserIdGroupPairs": [{"GroupId": "sg-2"}],
            }
        ],
        "IpPermissionsEgress": [{"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}],
    }
    aws("ec2").add_response("describe_security_groups", {"SecurityGroups": [group]}, in_vpc())
    [shown] = json.loads(aws_tools.aws_network("security_groups"))
    assert shown["inbound"] == [{"protocol": "tcp", "ports": "8080-8080", "peers": ["sg-2"]}]
    assert shown["outbound"] == [{"protocol": "all", "ports": "all", "peers": ["0.0.0.0/0"]}]


def test_route_tables_and_network_interfaces(aws):
    add_cluster(aws)
    route = {"DestinationCidrBlock": "0.0.0.0/0", "GatewayId": "igw-1", "State": "active"}
    aws("ec2").add_response(
        "describe_route_tables",
        {"RouteTables": [{"RouteTableId": "rtb-1", "Routes": [route]}]},
        in_vpc(),
    )
    assert json.loads(aws_tools.aws_network("route_tables"))[0]["Routes"] == [route]

    add_cluster(aws)
    interface = {
        "NetworkInterfaceId": "eni-1",
        "PrivateIpAddresses": [{"PrivateIpAddress": "10.42.0.9"}],
        "Groups": [{"GroupId": "sg-1", "GroupName": "nodes"}],
    }
    aws("ec2").add_response(
        "describe_network_interfaces", {"NetworkInterfaces": [interface]}, in_vpc()
    )
    [shown] = json.loads(aws_tools.aws_network("network_interfaces"))
    assert (shown["ips"], shown["security_groups"]) == (["10.42.0.9"], ["sg-1"])


def test_load_balancers_show_target_health_and_skip_other_networks(aws):
    add_cluster(aws)
    elb = aws("elbv2")
    elb.add_response(
        "describe_load_balancers",
        {
            "LoadBalancers": [
                {"LoadBalancerArn": "lb-1", "LoadBalancerName": "shop", "VpcId": "vpc-1"},
                {"LoadBalancerArn": "lb-2", "LoadBalancerName": "other", "VpcId": "vpc-2"},
            ]
        },
    )
    elb.add_response(
        "describe_target_groups",
        {"TargetGroups": [{"TargetGroupArn": "tg-1", "Port": 8080}]},
        {"LoadBalancerArn": "lb-1"},
    )
    health = {"State": "unhealthy", "Reason": "Target.Timeout"}
    elb.add_response(
        "describe_target_health",
        {"TargetHealthDescriptions": [{"Target": {"Id": "10.42.0.9"}, "TargetHealth": health}]},
        {"TargetGroupArn": "tg-1"},
    )
    elb.add_response(
        "describe_listeners",
        {"Listeners": [{"Port": 80, "Protocol": "HTTP"}]},
        {"LoadBalancerArn": "lb-1"},
    )
    [shown] = json.loads(aws_tools.aws_network("load_balancers"))
    assert shown["LoadBalancerName"] == "shop"
    assert shown["target_groups"][0]["targets"] == [{"Id": "10.42.0.9", **health}]


def test_eks_views(aws):
    eks = aws("eks")
    add_cluster(aws, version="1.36", certificateAuthority={"data": "CERT"})
    assert "CERT" not in aws_tools.aws_eks("cluster")

    eks.add_response("list_nodegroups", {"nodegroups": ["main"]}, {"clusterName": "c"})
    eks.add_response(
        "describe_nodegroup",
        {"nodegroup": {"nodegroupName": "main", "nodeRole": APP_ROLE}},
        {"clusterName": "c", "nodegroupName": "main"},
    )
    assert json.loads(aws_tools.aws_eks("nodegroups"))[0]["nodeRole"] == APP_ROLE

    eks.add_response("list_addons", {"addons": ["vpc-cni"]}, {"clusterName": "c"})
    eks.add_response(
        "describe_addon",
        {"addon": {"addonName": "vpc-cni", "status": "ACTIVE"}},
        {"clusterName": "c", "addonName": "vpc-cni"},
    )
    assert json.loads(aws_tools.aws_eks("addons"))[0]["status"] == "ACTIVE"

    who = {"clusterName": "c", "principalArn": APP_ROLE}
    eks.add_response("list_access_entries", {"accessEntries": [APP_ROLE]}, {"clusterName": "c"})
    eks.add_response("describe_access_entry", {"accessEntry": who}, who)
    eks.add_response(
        "list_associated_access_policies",
        {"associatedAccessPolicies": [{"policyArn": "view", "accessScope": {"type": "cluster"}}]},
        who,
    )
    [entry] = json.loads(aws_tools.aws_eks("access_entries"))
    assert entry["principalArn"] == APP_ROLE and entry["policies"][0]["policyArn"] == "view"

    eks.add_response(
        "list_pod_identity_associations",
        {"associations": [{"associationId": "a-1"}]},
        {"clusterName": "c"},
    )
    link = {"namespace": "shop", "serviceAccount": "checkout", "roleArn": APP_ROLE}
    eks.add_response(
        "describe_pod_identity_association",
        {"association": link},
        {"clusterName": "c", "associationId": "a-1"},
    )
    assert json.loads(aws_tools.aws_eks("pod_identity")) == [link]


def test_route53(aws):
    def zones():
        found = [
            {"Id": f"/hostedzone/{zone}", "Name": name, "CallerReference": "x"}
            for zone, name in (("Z1", "example.com."), ("Z2", "other.com."))
        ]
        aws("route53").add_response(
            "list_hosted_zones",
            {"HostedZones": found, "Marker": "", "IsTruncated": False, "MaxItems": "100"},
        )

    zones()
    assert [zone["Name"] for zone in json.loads(aws_tools.aws_route53())] == [
        "example.com.",
        "other.com.",
    ]
    zones()
    record = {"Name": "shop.example.com.", "Type": "A", "ResourceRecords": [{"Value": "192.0.2.1"}]}
    aws("route53").add_response(
        "list_resource_record_sets",
        {"ResourceRecordSets": [record], "IsTruncated": False, "MaxItems": "100"},
        {"HostedZoneId": "/hostedzone/Z1"},  # botocore shortens this before sending
    )
    assert json.loads(aws_tools.aws_route53("example.com")) == {"/hostedzone/Z1": [record]}
    zones()
    assert "no hosted zone" in aws_tools.aws_route53("missing.com")


def trail(name, arn, error=None):
    detail = {"eventTime": "t", "eventName": name, "userIdentity": {"arn": arn}}
    detail["requestParameters"] = {"private": "PARAMETER"}
    if error:
        detail |= {"errorCode": error, "errorMessage": "denied"}
    return {"CloudTrailEvent": json.dumps(detail)}


def test_cloudtrail_shows_only_other_callers_failures(aws):
    pod = "arn:aws:sts::123456789012:assumed-role/external-dns/pod"
    own = "arn:aws:sts::123456789012:assumed-role/k8s-detective-reader/k8s-detective"
    events = [
        trail("ChangeResourceRecordSets", pod, "AccessDenied"),
        trail("ListHostedZones", pod),
        trail("ListHostedZones", own, "AccessDenied"),
        trail("RunInstances", pod, "Client.DryRunOperation"),
    ]
    aws("cloudtrail").add_response(
        "lookup_events",
        {"Events": events},
        {
            "LookupAttributes": [
                {"AttributeKey": "EventSource", "AttributeValue": "route53.amazonaws.com"}
            ],
            "StartTime": ANY,
            "EndTime": ANY,
        },
    )
    text = aws_tools.aws_cloudtrail("route53")
    assert [failure["eventName"] for failure in json.loads(text)] == ["ChangeResourceRecordSets"]
    assert "PARAMETER" not in text
    assert aws.regions == [("cloudtrail", "us-east-1")]


def test_cloudtrail_uses_the_cluster_region_and_reports_no_failures(aws):
    aws("cloudtrail").add_response("lookup_events", {"Events": []})
    assert "no failed sts calls" in aws_tools.aws_cloudtrail("sts")
    assert aws.regions == [("cloudtrail", None)]


def test_every_page_is_read_and_a_cut_off_list_says_so(aws):
    iam = aws("iam")
    iam.add_response(
        "list_role_policies", {"PolicyNames": ["a"], "IsTruncated": True, "Marker": "m"}
    )
    iam.add_response(
        "list_role_policies", {"PolicyNames": ["b", "c"]}, {"RoleName": "app", "Marker": "m"}
    )
    names = aws_tools._list("iam", "ListRolePolicies", "PolicyNames", limit=2, RoleName="app")
    assert names == ["a", "b", "(only the first 2 are shown)"]
