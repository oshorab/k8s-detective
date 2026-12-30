"""The structured diagnosis the agent must return."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class Category(StrEnum):
    """Fixed list of root causes, so a diagnosis can be graded by exact match."""

    env_config = "env_config"
    config_key = "config_key"
    image_reference = "image_reference"
    memory_limit = "memory_limit"
    probe_misconfigured = "probe_misconfigured"
    selector_mismatch = "selector_mismatch"
    service_port = "service_port"
    network_policy = "network_policy"
    dns = "dns"
    storage_class = "storage_class"
    resource_quota = "resource_quota"
    rbac = "rbac"
    iam_permission = "iam_permission"
    subnet_tags = "subnet_tags"
    security_group = "security_group"
    cluster_access = "cluster_access"
    no_fault = "no_fault"
    unknown = "unknown"


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Resource(_Strict):
    kind: str = Field(
        description="Singular kind, for example Service or Deployment. For something in AWS: "
        "IAMRole, SecurityGroup, Subnet or EKSAccessEntry"
    )
    name: str = Field(
        description="For something in AWS, its name or ID. For an access entry, the IAM role's name"
    )
    namespace: str = Field(description="Empty for something in AWS")


class OtherCause(_Strict):
    category: Category
    resource: Resource
    explanation: str = Field(description="What is wrong with it, and what would fix it")


class Evidence(_Strict):
    source: str = Field(description="The tool call that showed this")
    finding: str = Field(description="What it showed, quoting the decisive values")


class Patch(_Strict):
    target: Resource
    yaml: str = Field(
        description="A strategic merge patch in YAML with only the fields that change. "
        "No apiVersion, kind or metadata, and no comments."
    )


class ProposedFix(_Strict):
    summary: str
    patch: Patch | None = Field(
        description="The fix as one patch to one existing resource, or null if that is not possible"
    )
    manual_steps: str | None = Field(
        description="What a person should do instead, when patch is null. Otherwise null. AWS "
        "changes are always made by a person: give the exact policy, setting or command."
    )


class Diagnosis(_Strict):
    root_cause: str = Field(description="One or two sentences")
    category: Category
    resource: Resource | None = Field(
        description="The resource whose configuration is wrong, not one that shows the symptom. "
        "Null only when the category is no_fault"
    )
    other_causes: list[OtherCause] = Field(
        description="Separate faults that also have to be fixed before the symptom goes away. "
        "Usually empty. Leave out problems that don't contribute to the symptom."
    )
    evidence: list[Evidence] = Field(min_length=1)
    confidence: Literal["low", "medium", "high"]
    proposed_fix: ProposedFix
