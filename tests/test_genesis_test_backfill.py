"""Confirmed TEST intakes are (re)enqueued for Genesis only when GENESIS_FORCE_TEST=1; real intakes never. Synthetic, no network.
Usage: .venv/bin/python -m pytest -q --tb=no tests/test_genesis_test_backfill.py"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from cred_app import genesis, milestone, projects  # noqa: E402


def _run(monkeypatch, it, force):
    calls = []
    monkeypatch.setattr(milestone, "ensure_schema", lambda: None)
    monkeypatch.setattr(projects, "flow_v2", lambda *a, **k: False)
    monkeypatch.setattr(genesis, "enqueue", lambda x: calls.append(x["id"]) or True)
    monkeypatch.setenv("GENESIS_FORCE_TEST", "1" if force else "0")
    milestone.maybe_confirm(it, {"gate_ready": True})
    return calls


def test_confirmed_test_intake_enqueued_only_with_force(monkeypatch):
    it = {"id": 9001, "is_test": 1, "customer_confirmed_at": "2026-12-11T10:00:00"}
    assert _run(monkeypatch, it, True) == [9001]
    assert _run(monkeypatch, it, False) == []


def test_confirmed_real_intake_never_backfilled(monkeypatch):
    it = {"id": 9002, "is_test": 0, "customer_confirmed_at": "2026-12-11T10:00:00"}
    assert _run(monkeypatch, it, True) == []
