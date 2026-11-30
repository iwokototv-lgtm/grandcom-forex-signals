"""Auth on POST /api/signals/trigger (fail closed without TRIGGER_API_KEY)."""

import pytest
from unittest.mock import patch
from fastapi.testclient import TestClient

import gold_server_v3


@pytest.fixture
def client():
    # No `with` block: lifespan (DB, scheduler) is not started.
    return TestClient(gold_server_v3.app)


@pytest.fixture
def scans():
    with patch.object(gold_server_v3, "run_all_signals", return_value=None) as ra, \
         patch.object(gold_server_v3, "generate_signal", return_value=None) as gs:
        yield ra, gs


def test_refused_when_key_unset(client, scans, monkeypatch):
    monkeypatch.delenv("TRIGGER_API_KEY", raising=False)
    r = client.post("/api/signals/trigger", headers={"X-Trigger-Key": "anything"})
    assert r.status_code == 403


def test_refused_without_header(client, scans, monkeypatch):
    monkeypatch.setenv("TRIGGER_API_KEY", "k-123")
    assert client.post("/api/signals/trigger").status_code == 403


def test_refused_with_wrong_key(client, scans, monkeypatch):
    monkeypatch.setenv("TRIGGER_API_KEY", "k-123")
    r = client.post("/api/signals/trigger", headers={"X-Trigger-Key": "nope"})
    assert r.status_code == 403


def test_accepted_with_right_key(client, scans, monkeypatch):
    monkeypatch.setenv("TRIGGER_API_KEY", "k-123")
    r = client.post("/api/signals/trigger", headers={"X-Trigger-Key": "k-123"})
    assert r.status_code == 200
