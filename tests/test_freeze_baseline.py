"""Fase 0: el congelamiento de baseline es aditivo, verificable y en solo lectura."""
import json
import sqlite3
import stat
from datetime import datetime, timezone
from pathlib import Path

from storage.db import Database
from tools.freeze_baseline import freeze_baseline
from utils.model_identity import model_fingerprint


def _snapshot_row(db_path, snapshot_id):
    conn = sqlite3.connect(str(db_path))
    try:
        return conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?", (snapshot_id,)
        ).fetchone()
    finally:
        conn.close()


def test_freeze_baseline_creates_seed_backup_and_manifest(tmp_path):
    db_path = tmp_path / "source.sqlite"
    db = Database(str(db_path))
    db.save_snapshot("picks", {"existing": "kept"})
    backups = tmp_path / "backups"
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    manifest = freeze_baseline(db_path=db_path, backup_dir=backups, label="baseline", now=now)
    assert manifest["model_fingerprint"] == model_fingerprint()
    assert manifest["created_at"] == now.isoformat()
    assert manifest["label"] == "baseline"
    assert manifest["read_only"] is True
    snapshot = _snapshot_row(db_path, manifest["data_snapshot_id"])
    assert snapshot is not None and snapshot[0] == "baseline_seed"
    payload = json.loads(snapshot[1])
    assert payload["model_fingerprint"] == manifest["model_fingerprint"]
    backup_path = Path(manifest["backup_path"])
    assert backup_path.exists()
    assert backup_path.parent == backups
    # La copia contiene el snapshot semilla y no pierde datos previos.
    copied = _snapshot_row(backup_path, manifest["data_snapshot_id"])
    assert copied is not None and json.loads(copied[1])["model_fingerprint"] == manifest["model_fingerprint"]
    conn = sqlite3.connect(str(backup_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE kind='picks'").fetchone()[0] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert stat.S_IMODE(backup_path.stat().st_mode) & stat.S_IWUSR == 0
    manifest_path = Path(manifest["manifest_path"])
    assert manifest_path.exists() and manifest_path.parent == backups
    assert stat.S_IMODE(manifest_path.stat().st_mode) & stat.S_IWUSR == 0
    assert json.loads(manifest_path.read_text(encoding="utf-8"))["backup_sha256"] == manifest["backup_sha256"]


def test_freeze_baseline_never_overwrites_previous_backups(tmp_path):
    db_path = tmp_path / "source.sqlite"
    Database(str(db_path))
    backups = tmp_path / "backups"
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    first = freeze_baseline(db_path=db_path, backup_dir=backups, label="baseline", now=now, fingerprint="a" * 64)
    second = freeze_baseline(db_path=db_path, backup_dir=backups, label="baseline", now=now, fingerprint="b" * 64)
    assert first["backup_path"] != second["backup_path"]
    assert first["manifest_path"] != second["manifest_path"]
    assert len(list(backups.glob("*.sqlite"))) == 2
    assert len(list(backups.glob("*.json"))) == 2
    assert json.loads(Path(first["manifest_path"]).read_text(encoding="utf-8"))["model_fingerprint"] == "a" * 64
    assert first["data_snapshot_id"] != second["data_snapshot_id"]
