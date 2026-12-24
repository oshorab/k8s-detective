"""Guardrail layer 1: what the tools will and won't run."""

from __future__ import annotations

import pytest

from detective import tools


@pytest.fixture
def calls(monkeypatch):
    recorded: list[list[str]] = []

    def fake_run(kubeconfig, args, **kwargs):
        recorded.append(args)
        return "ok"

    monkeypatch.setattr(tools.kubectl, "run", fake_run)
    return recorded


def test_commands_are_built_from_fixed_verbs(calls):
    tools.k8s_get("pods", "shop", label_selector="app=checkout")
    tools.k8s_describe("services", "checkout", "shop")
    tools.k8s_logs("checkout-abc", "shop", previous=True, tail=50)
    tools.k8s_events("shop")
    assert [call[1] for call in calls] == ["get", "describe", "logs", "get"]
    assert calls[0][2:] == [
        "pods", "--selector", "app=checkout", "--namespace", "shop",
        "--output", "wide", "--show-labels",
    ]  # fmt: skip
    assert calls[2][2:] == ["checkout-abc", "--namespace", "shop", "--tail=50", "--previous"]


def test_cluster_scoped_kinds_have_no_namespace(calls):
    tools.k8s_get("nodes")
    assert "--namespace" not in calls[0]


@pytest.mark.parametrize("kind", ["secrets", "secret", "configmaps", "pods,secrets", "Pods", "all"])
def test_kinds_outside_the_allowlist_are_rejected(calls, kind):
    with pytest.raises(tools.RejectedInput):
        tools.k8s_get(kind, "shop")
    with pytest.raises(tools.RejectedInput):
        tools.k8s_describe(kind, "x", "shop")
    assert calls == []


@pytest.mark.parametrize(
    "bad", ["--all-namespaces", "-A", "", "a b", "x;rm", "$(id)", "a\nb", "pod/x", "../x", "web\n"]
)
def test_names_cannot_smuggle_flags_or_commands(calls, bad):
    attempts = [
        lambda: tools.k8s_get("pods", bad),
        lambda: tools.k8s_get("pods", "shop", name=bad),
        lambda: tools.k8s_get("pods", "shop", label_selector=bad),
        lambda: tools.k8s_describe("pods", bad, "shop"),
        lambda: tools.k8s_logs(bad, "shop"),
        lambda: tools.k8s_logs("web", "shop", container=bad),
        lambda: tools.k8s_events(bad),
        lambda: tools.dns_lookup(bad),
    ]
    for attempt in attempts:
        with pytest.raises(tools.RejectedInput):
            attempt()
    assert calls == []


@pytest.mark.parametrize("tail", [0, -1, 201])
def test_log_length_is_capped(calls, tail):
    with pytest.raises(tools.RejectedInput):
        tools.k8s_logs("web", "shop", tail=tail)


def test_output_format_is_limited(calls):
    with pytest.raises(tools.RejectedInput):
        tools.k8s_get("pods", "shop", output="jsonpath={.items}")


def test_long_output_is_truncated_and_logs_keep_the_end(monkeypatch):
    text = "start" + "x" * tools.MAX_OUTPUT_CHARS + "end"
    monkeypatch.setattr(tools.kubectl, "run", lambda *a, **k: text)
    listing = tools.k8s_get("pods", "shop")
    logs = tools.k8s_logs("web", "shop")
    assert listing.startswith("start") and "truncated" in listing
    assert logs.endswith("end") and "truncated" in logs
