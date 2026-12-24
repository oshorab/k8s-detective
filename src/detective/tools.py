"""Read-only Kubernetes tools. This is guardrail layer 1.

Each function builds one fixed kubectl command. Arguments are checked against
an allowlist or a strict pattern, so the agent can never supply a flag, a verb,
or a raw command. Layer 2 is the read-only ClusterRole in cluster/rbac.yaml.
"""

from __future__ import annotations

import re
from typing import Literal, get_args

from detective import kubectl
from detective.config import reader_kubeconfig

# The agent sees these choices in the tool schema. The functions check them again.
Kind = Literal[
    "daemonsets",
    "deployments",
    "endpointslices",
    "ingresses",
    "namespaces",
    "networkpolicies",
    "nodes",
    "persistentvolumeclaims",
    "persistentvolumes",
    "pods",
    "replicasets",
    "resourcequotas",
    "rolebindings",
    "roles",
    "serviceaccounts",
    "services",
    "statefulsets",
    "storageclasses",
]
Output = Literal["wide", "yaml"]
ALLOWED_KINDS = frozenset(get_args(Kind))
CLUSTER_SCOPED = frozenset({"namespaces", "nodes", "persistentvolumes", "storageclasses"})
OUTPUT_FORMATS = frozenset(get_args(Output))

MAX_LOG_LINES = 200
MAX_OUTPUT_CHARS = 12_000

_NAME = re.compile(r"[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?")
_LABEL_PART = r"[A-Za-z0-9]([-A-Za-z0-9_./]{0,200}[A-Za-z0-9])?"
_SELECTOR = re.compile(rf"{_LABEL_PART}={_LABEL_PART}(,{_LABEL_PART}={_LABEL_PART})*")


class RejectedInput(ValueError):
    """An argument was outside what the tools allow."""


def _kind(value: str) -> str:
    if value not in ALLOWED_KINDS:
        raise RejectedInput(
            f"kind {value!r} is not allowed. Use one of: {', '.join(sorted(ALLOWED_KINDS))}"
        )
    return value


def _name(value: str, field: str) -> str:
    if not _NAME.fullmatch(value):
        raise RejectedInput(f"{field} {value!r} is not a valid Kubernetes name")
    return value


def _scope(kind: str, namespace: str) -> list[str]:
    if kind in CLUSTER_SCOPED:
        return []
    return ["--namespace", _name(namespace, "namespace")]


def _truncate(text: str, *, keep_end: bool = False) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    dropped = len(text) - MAX_OUTPUT_CHARS
    if keep_end:
        return f"[{dropped} earlier characters truncated]\n{text[-MAX_OUTPUT_CHARS:]}"
    return f"{text[:MAX_OUTPUT_CHARS]}\n[{dropped} more characters truncated]"


def _read(args: list[str], *, keep_end: bool = False) -> str:
    output = kubectl.run(reader_kubeconfig(), ["--request-timeout=15s", *args])
    return _truncate(output, keep_end=keep_end) if output.strip() else "(no output)"


def k8s_get(
    kind: Kind,
    namespace: str = "default",
    name: str | None = None,
    label_selector: str | None = None,
    output: Output = "wide",
) -> str:
    """List resources of one kind, or get one by name.

    output is "wide" for a table or "yaml" for full detail.
    label_selector looks like app=web,tier=api. Cannot be combined with name.
    """
    args = ["get", _kind(kind)]
    if name is not None and label_selector is not None:
        raise RejectedInput("use either name or label_selector, not both")
    if name is not None:
        args.append(_name(name, "name"))
    if label_selector is not None:
        if not _SELECTOR.fullmatch(label_selector):
            raise RejectedInput(f"label_selector {label_selector!r} must look like key=value")
        args += ["--selector", label_selector]
    if output not in OUTPUT_FORMATS:
        raise RejectedInput("output must be 'wide' or 'yaml'")
    args += _scope(kind, namespace) + ["--output", output]
    if output == "wide":
        args.append("--show-labels")
    return _read(args)


def k8s_describe(kind: Kind, name: str, namespace: str = "default") -> str:
    """Show the detail, conditions and related events for one resource."""
    return _read(["describe", _kind(kind), _name(name, "name"), *_scope(kind, namespace)])


def k8s_logs(
    pod: str,
    namespace: str = "default",
    container: str | None = None,
    previous: bool = False,
    tail: int = 100,
) -> str:
    """Read a pod's recent logs. Set previous=true to see the last crashed container."""
    if not 1 <= tail <= MAX_LOG_LINES:
        raise RejectedInput(f"tail must be between 1 and {MAX_LOG_LINES}")
    args = ["logs", _name(pod, "pod"), *_scope("pods", namespace), f"--tail={tail}"]
    if container is not None:
        args += ["--container", _name(container, "container")]
    if previous:
        args.append("--previous")
    return _read(args, keep_end=True)


def k8s_events(namespace: str = "default") -> str:
    """List recent events in a namespace, oldest first."""
    return _read(
        ["get", "events", *_scope("events", namespace), "--sort-by=.lastTimestamp"],
        keep_end=True,
    )


def dns_lookup(hostname: str) -> str:
    """Resolve a hostname from inside the cluster and show the full DNS answer.

    Use the full name, such as web.default.svc.cluster.local.
    """
    if not _NAME.fullmatch(hostname):
        raise RejectedInput(f"hostname {hostname!r} is not a valid DNS name")
    dig = ["dig", "+time=2", "+tries=1", hostname, "A"]
    return _read(["exec", "dns-debug", "--namespace", "detective-system", "--", *dig])


def dns_config() -> str:
    """Show the cluster DNS (CoreDNS) configuration."""
    return _read(["get", "configmap", "coredns", "--namespace", "kube-system", "--output", "yaml"])


ALL_TOOLS = (k8s_get, k8s_describe, k8s_logs, k8s_events, dns_lookup, dns_config)
