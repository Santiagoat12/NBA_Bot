"""Explicit auditable closure/archive of a legacy trial row without identity.

The historical ``trial_run`` row has no ``experiment_id`` and no seed snapshot.
This tool preserves the original row verbatim (immutable snapshot +
``legacy_trial_archive`` row), marks it closed as ``legacy_unidentified`` and
never invents an ``experiment_id`` or attributes legacy predictions to a new
experiment. It refuses open/identified modern experiments; use
``close_experiment`` / the activation flow for those.

Usage:
    python tools/close_legacy_trial.py --db <db> --reason "..." --confirm
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from storage.db import Database
from storage.trial import is_legacy_unidentified, trial_identity_status


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _preview(db_path: Path) -> dict:
    if not db_path.is_file():
        raise ValueError("Base de datos inexistente")
    conn = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "trial_run" not in tables:
            raise ValueError("Esquema sin trial_run")
        row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        if row is None:
            raise ValueError("No existe fila trial_run")
        record = dict(row)
        columns = [r[1] for r in conn.execute("PRAGMA table_info(trial_run)").fetchall()]
        legacy = is_legacy_unidentified(record)
        integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
        return {
            "columns": columns,
            "record": record,
            "identity_status": trial_identity_status(record),
            "is_legacy_unidentified": bool(legacy),
            "original_row_sha256": hashlib.sha256(
                json.dumps(record, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8")
            ).hexdigest(),
            "integrity_check": integrity,
            "predictions_total": int(conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]),
            "predictions_without_experiment_id": int(
                conn.execute("SELECT COUNT(*) FROM predictions WHERE experiment_id IS NULL").fetchone()[0]
            ),
        }
    finally:
        conn.close()


def close_legacy(db_path: Path, reason: str, *, now=None) -> dict:
    db_path = Path(db_path).resolve()
    if not db_path.is_file():
        raise ValueError("Base de datos inexistente")
    before = _preview(db_path)
    before_hash = _sha256(db_path)
    if not before["is_legacy_unidentified"] and not (
        before["record"].get("status") == "closed"
        and before["record"].get("close_kind") == "legacy_unidentified"
    ):
        raise ValueError(
            "La fila no es un trial legacy sin identidad suficiente; "
            "no se archiva con este procedimiento"
        )
    db = Database(str(db_path))
    status = db.close_legacy_trial(reason, now=now)
    after = _preview(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        archive = conn.execute(
            "SELECT * FROM legacy_trial_archive WHERE source_table='trial_run' AND source_row_id=1"
        ).fetchone()
        snapshot = None
        if archive is not None and archive["closure_snapshot_id"]:
            snap = conn.execute(
                "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
                (archive["closure_snapshot_id"],),
            ).fetchone()
            if snap is not None:
                snapshot = {
                    "id": snap["id"], "kind": snap["kind"], "created_at": snap["created_at"],
                    "payload_sha256": hashlib.sha256(snap["payload_json"].encode("utf-8")).hexdigest(),
                }
        post_integrity = str(conn.execute("PRAGMA integrity_check").fetchone()[0])
    finally:
        conn.close()
    return {
        "ok": True,
        "db_path": str(db_path),
        "before": {
            "sha256": before_hash,
            "integrity_check": before["integrity_check"],
            "identity_status": before["identity_status"],
            "record": before["record"],
            "original_row_sha256": before["original_row_sha256"],
            "predictions_total": before["predictions_total"],
            "predictions_without_experiment_id": before["predictions_without_experiment_id"],
        },
        "after": {
            "sha256": _sha256(db_path),
            "integrity_check": post_integrity,
            "legacy_closed": status.get("legacy_closed"),
            "identity_status": status.get("identity_status"),
            "record_kind": status.get("record_kind"),
            "state": status.get("state"),
            "status": status.get("status"),
            "experiment_id": status.get("experiment_id"),
            "closed_at": status.get("closed_at"),
            "close_reason": status.get("close_reason"),
            "legacy_archive": status.get("legacy_archive"),
            "predictions_total": after["predictions_total"],
            "predictions_without_experiment_id": after["predictions_without_experiment_id"],
        },
        "legacy_trial_archive": dict(archive) if archive is not None else None,
        "closure_snapshot": snapshot,
        "secrets_included": False,
    }


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="Ruta SQLite explícita")
    parser.add_argument("--reason", required=True, help="Motivo auditable del cierre legacy")
    parser.add_argument("--confirm", action="store_true", help="Confirma escribir el cierre/archivo")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO para pruebas reproducibles")
    args = parser.parse_args(argv)
    if not args.confirm:
        parser.error("--confirm requerido: el cierre modifica trial_run y añade archivo inmutable")
    now = None
    if args.now:
        try:
            now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
            if now.tzinfo is None:
                now = now.replace(tzinfo=timezone.utc)
            now = now.astimezone(timezone.utc)
        except ValueError:
            parser.error("--now inválido")
    try:
        result = close_legacy(Path(args.db), args.reason, now=now)
    except (ValueError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
