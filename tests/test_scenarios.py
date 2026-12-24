from __future__ import annotations

import pytest
import yaml

from detective import scenarios
from detective.config import SCENARIOS_DIR

ALL = scenarios.load_all()


@pytest.mark.parametrize("scenario", ALL.values(), ids=ALL.keys())
def test_scenario_files_are_consistent(scenario):
    assert (SCENARIOS_DIR / f"{scenario.name}.yaml").exists()
    assert scenario.break_.patches or scenario.break_.create
    for step in scenario.break_.patches:
        scenarios.healthy_manifest(step.target)
    assert scenario.expected.category != "unknown"
    # The symptom must not name the answer.
    assert str(scenario.expected.category).split("_")[0] not in scenario.symptom.lower()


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
    ],
)
def test_grading(make_diagnosis, name, category, kind, resource, namespace, passed):
    diagnosis = make_diagnosis(category, kind, resource, namespace)
    assert scenarios.grade(ALL[name], diagnosis).passed is passed


@pytest.mark.breaks_cluster
@pytest.mark.parametrize("scenario", ALL.values(), ids=ALL.keys())
def test_break_is_visible_and_reset_restores_health(cluster, scenario):
    scenarios.reset()
    try:
        scenarios.apply_break(scenario)
        assert scenarios.request_succeeds() is not scenario.broken_when.request_fails
    finally:
        scenarios.reset()
    assert scenarios.request_succeeds()
