from __future__ import annotations

import subprocess

import pytest

from detective import kubectl, scenarios

SIGN_IN = "Unable to connect: getting credentials: exec: executable aws failed with exit code 254"


@pytest.fixture
def replies(monkeypatch, tmp_path):
    """Queue (exit code, stderr) replies. Returns the queue and a kubeconfig."""
    queue: list[tuple[int, str]] = []

    def fake_run(command, **kwargs):
        code, stderr = queue.pop(0)
        return subprocess.CompletedProcess(command, code, stdout="ok", stderr=stderr)

    monkeypatch.setattr(kubectl.subprocess, "run", fake_run)
    monkeypatch.setattr(kubectl.time, "sleep", lambda seconds: None)
    config = tmp_path / "config"
    config.touch()
    return queue, config


def test_a_sign_in_renewal_is_waited_out(replies):
    queue, config = replies
    queue += [(1, SIGN_IN), (1, SIGN_IN), (0, "")]
    assert kubectl.run(config, ["get", "pods"]) == "ok"


def test_other_errors_are_not_retried(replies):
    queue, config = replies
    queue += [(1, "Error from server (Forbidden)"), (0, "")]
    with pytest.raises(kubectl.KubectlError, match="Forbidden"):
        kubectl.run(config, ["get", "pods"])
    assert len(queue) == 1


def test_a_lost_sign_in_is_not_mistaken_for_a_broken_app(replies, monkeypatch):
    queue, config = replies
    queue += [(1, SIGN_IN)] * 6
    monkeypatch.setattr(scenarios, "ADMIN_KUBECONFIG", config)
    with pytest.raises(kubectl.SignInError, match="aws login"):
        scenarios.request_succeeds()
