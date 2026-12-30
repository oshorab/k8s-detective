from __future__ import annotations

import pytest

from detective import kubectl
from detective.config import DEFAULT_READER_KUBECONFIG
from detective.report import Diagnosis


@pytest.fixture(scope="session")
def cluster() -> None:
    try:
        kubectl.run(DEFAULT_READER_KUBECONFIG, ["get", "namespace", "shop"], timeout=10)
    except kubectl.KubectlError as exc:
        pytest.skip(f"local cluster not available: {exc}")


@pytest.fixture
def make_diagnosis():
    def resource(kind: str, name: str, namespace: str = "shop") -> dict:
        return {"kind": kind, "name": name, "namespace": namespace}

    def make(
        category: str, kind: str | None, name: str = "", namespace: str = "shop", others=()
    ) -> Diagnosis:
        return Diagnosis.model_validate(
            {
                "root_cause": "x",
                "category": category,
                "resource": kind and resource(kind, name, namespace),
                "other_causes": [
                    {"category": other, "resource": resource(*where), "explanation": "x"}
                    for other, *where in others
                ],
                "evidence": [{"source": "k8s_get", "finding": "x"}],
                "confidence": "high",
                "proposed_fix": {"summary": "x", "patch": None, "manual_steps": "x"},
            }
        )

    return make
