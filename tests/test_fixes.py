from __future__ import annotations

import json
import subprocess

import pytest

from detective import cli, fixes, kubectl, scenarios
from detective.config import FIXER_KUBECONFIG
from detective.report import ProposedFix

ALL = scenarios.load_all()


def make_fix(kind="Service", name="checkout", body="spec: {selector: {app: checkout}}"):
    target = {"kind": kind, "name": name, "namespace": "shop"}
    return ProposedFix.model_validate(
        {"summary": "x", "patch": {"target": target, "yaml": body}, "manual_steps": None}
    )


@pytest.mark.parametrize(
    "fix",
    [
        make_fix(kind="Role"),
        make_fix(kind="ConfigMap"),
        make_fix(kind="Secret"),
        make_fix(name="--all"),
        make_fix(body="metadata: {labels: {a: b}}"),
        make_fix(body="{spec: {}, metadata: {namespace: kube-system}}"),
        make_fix(body="not a mapping"),
        make_fix(body="{unclosed"),
        ProposedFix(summary="x", patch=None, manual_steps="Ask the storage team"),
    ],
)
def test_unsupported_fixes_never_reach_the_cluster(monkeypatch, fix):
    monkeypatch.setattr(fixes.kubectl, "run", lambda *a, **k: pytest.fail("called kubectl"))
    with pytest.raises(fixes.FixError):
        fixes.plan(fix)


def test_verify_reports_what_is_still_wrong(monkeypatch):
    monkeypatch.setattr(fixes, "problems", lambda namespace: ["Service/checkout: x"])
    assert fixes.verify("shop", timeout=0, interval=0) == ["Service/checkout: x"]


def test_verify_checks_the_original_symptom(monkeypatch):
    monkeypatch.setattr(fixes, "problems", lambda namespace: [])
    assert fixes.verify("shop", lambda: False, timeout=0, interval=0)
    assert fixes.verify("shop", lambda: True, timeout=0, interval=0) == []


@pytest.fixture
def saved_run(tmp_path, make_diagnosis):
    diagnosis = make_diagnosis("selector_mismatch", "Service", "checkout")
    record = {
        "diagnosis": diagnosis.model_dump(mode="json") | {"proposed_fix": make_fix().model_dump()}
    }
    (tmp_path / "result.json").write_text(json.dumps(record))
    return tmp_path


def test_runs_from_before_several_causes_still_load(saved_run):
    record = json.loads((saved_run / "result.json").read_text())
    del record["diagnosis"]["other_causes"]
    (saved_run / "result.json").write_text(json.dumps(record))
    assert cli._load_run(saved_run)[1].other_causes == []


def test_a_run_that_found_nothing_has_nothing_to_apply(tmp_path, make_diagnosis):
    diagnosis = make_diagnosis("no_fault", None).model_dump(mode="json")
    (tmp_path / "result.json").write_text(json.dumps({"diagnosis": diagnosis}))
    args = cli.build_parser().parse_args(["apply", str(tmp_path)])
    with pytest.raises(cli.UsageError, match="nothing wrong"):
        args.func(args)


@pytest.mark.parametrize("typed", ["", "n", "yes", "Y"])
def test_only_an_exact_y_applies(monkeypatch, saved_run, typed):
    monkeypatch.setattr(fixes, "plan", lambda fix: fixes.Plan("services/checkout", "shop", {}, ""))
    monkeypatch.setattr(fixes, "apply", lambda plan: pytest.fail("applied without approval"))
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: True, raising=False)
    monkeypatch.setattr(cli.console, "input", lambda prompt: typed)
    args = cli.build_parser().parse_args(["apply", str(saved_run)])
    assert args.func(args) == 1


def test_a_piped_answer_cannot_approve(monkeypatch):
    monkeypatch.setattr(cli.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(cli.UsageError):
        cli._approved()


@pytest.mark.cluster
@pytest.mark.parametrize(
    ("verb", "resource", "namespace", "allowed"),
    [
        ("patch", "deployments", "shop", "yes"),
        ("patch", "deployments", "kube-system", "no"),
        ("delete", "deployments", "shop", "no"),
        ("create", "pods", "shop", "no"),
        ("patch", "roles", "shop", "no"),
        ("get", "secrets", "shop", "no"),
    ],
)
def test_fixer_credential_is_narrow(cluster, verb, resource, namespace, allowed):
    command = ["kubectl", "--kubeconfig", str(FIXER_KUBECONFIG), "auth", "can-i", verb, resource]
    result = subprocess.run(
        [*command, "-n", namespace], capture_output=True, text=True, check=False
    )
    assert result.stdout.strip() == allowed


@pytest.mark.breaks_cluster
def test_fix_is_previewed_applied_and_verified(cluster):
    scenarios.reset()
    try:
        scenarios.apply_break(ALL["selector-mismatch"])
        assert "Service/checkout: no ready endpoints" in fixes.problems("shop")
        plan = fixes.plan(make_fix())
        assert "-  app: checkout-api" in plan.diff and "+  app: checkout" in plan.diff
        assert not scenarios.request_succeeds(), "the preview must not change anything"

        fixes.apply(plan)
        assert fixes.verify("shop", scenarios.request_succeeds) == []
        with pytest.raises(fixes.FixError, match="changes nothing"):
            fixes.plan(make_fix())
        with pytest.raises(kubectl.KubectlError, match="modified"):
            fixes.apply(plan)  # the previewed version is gone
    finally:
        scenarios.reset()


@pytest.mark.breaks_cluster
def test_a_wrong_fix_is_reported_and_not_retried(cluster):
    scenarios.reset()
    try:
        scenarios.apply_break(ALL["selector-mismatch"])
        fixes.apply(fixes.plan(make_fix(body="spec: {selector: {app: nope}}")))
        remaining = fixes.verify("shop", scenarios.request_succeeds, timeout=5)
        assert remaining == ["Service/checkout: no ready endpoints"]
    finally:
        scenarios.reset()
