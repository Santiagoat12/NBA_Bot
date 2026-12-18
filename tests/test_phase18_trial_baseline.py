"""Fase 18: resumen ligero de baseline/identidad expuesto en /api/trial (solo lectura)."""
from __future__ import annotations

from fastapi.testclient import TestClient

import config
from api import server
from storage.db import Database
from utils.model_identity import model_fingerprint


def _client(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "api.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    client = TestClient(server.app, headers={"X-API-Token": "test-token", "Host": "127.0.0.1"})
    return client, db


def _snapshot_count(db):
    conn = db._connect()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0])
    finally:
        conn.close()


def test_api_trial_baseline_identity_summary_is_lightweight_and_read_only(tmp_path, monkeypatch):
    client, db = _client(tmp_path, monkeypatch)
    current = model_fingerprint()
    count_before = _snapshot_count(db)

    response = client.get("/api/trial")
    assert response.status_code == 200
    data = response.json()
    assert data["current_model_fingerprint"] == current
    assert data["baseline"]["available"] is False
    assert data["baseline"]["status"] == "no_baseline_snapshot"
    assert data["baseline"]["current_fingerprint"] == current
    assert _snapshot_count(db) == count_before

    matching_id = db.save_snapshot(
        "rebaseline_seed",
        {
            "model_fingerprint": current,
            "version": config.VERSION,
            "model_policy": config.MODEL_POLICY,
            "reason": "test matching baseline identity",
        },
    )
    data = client.get("/api/trial").json()
    baseline = data["baseline"]
    assert baseline["available"] is True
    assert baseline["snapshot_id"] == matching_id
    assert baseline["kind"] == "rebaseline_seed"
    assert baseline["fingerprint"] == current
    assert baseline["compatible"] is True
    assert baseline["mismatch_reasons"] == []
    assert baseline["backup_sha256_verified"] is None
    assert "solo lectura" in baseline["note"]

    count_before_incompatible = _snapshot_count(db)
    old_id = db.save_snapshot(
        "rebaseline_seed",
        {
            "model_fingerprint": "0" * 64,
            "version": config.VERSION,
            "model_policy": config.MODEL_POLICY,
            "reason": "test incompatible baseline identity",
        },
    )
    data = client.get("/api/trial").json()
    baseline = data["baseline"]
    assert baseline["available"] is True
    assert baseline["snapshot_id"] == old_id
    assert baseline["compatible"] is False
    assert baseline["mismatch_reasons"] == ["baseline_fingerprint_mismatch"]
    assert baseline["current_fingerprint"] == current
    assert _snapshot_count(db) == count_before_incompatible + 1

    # The endpoint performs no writes and does not modify the baseline snapshot.
    conn = db._connect()
    try:
        row = conn.execute("SELECT kind, payload_json FROM snapshots WHERE id=?", (old_id,)).fetchone()
        assert row["kind"] == "rebaseline_seed"
        assert "incompatible baseline identity" in row["payload_json"]
    finally:
        conn.close()
