"""Guardrail layer 2, and the tools end to end, against the chosen cluster."""

from __future__ import annotations

import asyncio
import subprocess
import sys

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from detective import kubectl, tools
from detective.config import DEFAULT_READER_KUBECONFIG, aws_config_path
from detective.mcp_server import available_tools

pytestmark = [pytest.mark.cluster, pytest.mark.usefixtures("cluster")]


@pytest.mark.parametrize(
    ("verb", "resource"),
    [
        ("get", "secrets"),
        ("list", "secrets"),
        ("get", "configmaps"),
        ("create", "pods"),
        ("create", "pods/exec"),
        ("delete", "pods"),
        ("patch", "deployments"),
        ("update", "services"),
        ("create", "serviceaccounts/token"),
    ],
)
def test_cluster_denies_the_reader(verb, resource):
    result = subprocess.run(
        ["kubectl", "--kubeconfig", str(DEFAULT_READER_KUBECONFIG),
         "auth", "can-i", verb, resource, "-n", "shop"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert result.stdout.strip() == "no"


def test_cluster_rejects_a_real_write():
    with pytest.raises(kubectl.KubectlError, match="[Ff]orbidden"):
        kubectl.run(
            DEFAULT_READER_KUBECONFIG,
            ["scale", "deployment/storefront", "-n", "shop", "--replicas=1"],
        )


@pytest.mark.parametrize("kind", sorted(tools.ALLOWED_KINDS))
def test_reader_can_list_every_allowed_kind(kind):
    assert tools.k8s_get(kind, "shop")


def test_dns_tools_work():
    assert "NOERROR" in tools.dns_lookup("checkout.shop.svc.cluster.local")
    assert "Corefile" in tools.dns_config()


def test_reader_can_exec_only_in_the_debug_pod():
    args = ["exec", "deployment/storefront", "-n", "shop", "--", "true"]
    with pytest.raises(kubectl.KubectlError, match="[Ff]orbidden"):
        kubectl.run(DEFAULT_READER_KUBECONFIG, args)


def test_tools_work_through_the_mcp_server():
    async def go():
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "detective.mcp_server"],
            env={
                "DETECTIVE_KUBECONFIG": str(DEFAULT_READER_KUBECONFIG),
                "DETECTIVE_AWS_CONFIG": str(aws_config_path() or ""),
            },
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            listed = await session.list_tools()
            good = await session.call_tool("k8s_get", {"kind": "services", "namespace": "shop"})
            bad = await session.call_tool("k8s_get", {"kind": "secrets", "namespace": "shop"})
            return [tool.name for tool in listed.tools], good, bad

    names, good, bad = asyncio.run(go())
    assert names == [tool.__name__ for tool in available_tools()]
    assert not good.is_error and "checkout" in good.content[0].text
    assert bad.is_error
