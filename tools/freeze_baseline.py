"""Fase 0: congela la linea base antes de modificar logica.

Guarda el ``model_fingerprint`` actual, crea un snapshot semilla en la DB
(``kind='baseline_seed'``) cuyo ``id`` es el ``data_snapshot_id``, exporta una
copia consistente de la DB a ``data/backups/`` y la deja en solo lectura junto
con un manifiesto JSON. Es aditivo: no borra ni sobrescribe copias previas.

Uso:
    python tools/freeze_baseline.py [--db data/test_import.sqlite] [--label baseline]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import stat
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config
from utils.model_identity import model_fingerprint


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _readonly(path: Path) -> None:
    try:
        os.chmod(path, stat.S_IREAD | stat.S_IRGRP | stat.S_IROTH)
    except OSError:
        pass


def _unique_path(directory: Path, stem: str, suffix: str) -> Path:
    candidate = directory / f"{stem}{suffix}"
    counter = 1
    while candidate.exists():
        candidate = directory / f"{stem}-{counter}{suffix}"
        counter += 1
    return candidate


def _insert_seed_snapshot(db_path: Path, payload: dict, created_at: str, kind: str = "baseline_seed") -> int:
    from storage.db import Database

    Database(str(db_path))  # esquema actualizado de forma idempotente
    conn = sqlite3.connect(str(db_path), timeout=20, isolation_level=None)
    try:
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("BEGIN IMMEDIATE")
        cur = conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (created_at, kind, json.dumps(payload, sort_keys=True, ensure_ascii=False)),
        )
        snapshot_id = int(cur.lastrowid)
        conn.execute("COMMIT")
        return snapshot_id
    except Exception:
        try:
            conn.execute("ROLLBACK")
        except Exception:
            pass
        raise
    finally:
        conn.close()


def _assert_no_open_experiment(db_path: Path) -> None:
    """Un rebaseline exige que el experimento previo este formalmente cerrado."""
    if not db_path.exists():
        return
    conn = sqlite3.connect(str(db_path), timeout=20)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "trial_run" not in tables:
            return
        columns = [row[1] for row in conn.execute("PRAGMA table_info(trial_run)").fetchall()]
        row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        if not row:
            return
        record = dict(zip(columns, row))
        status = record.get("status")
        if status != "closed":
            raise ValueError(
                "No se puede rebaselinar con un experimento abierto; "
                "cierra el experimento formalmente (close_experiment) antes de crear un nuevo baseline"
            )
    finally:
        conn.close()


def _latest_seed_fingerprint(db_path: Path) -> str | None:
    if not db_path.exists():
        return None
    conn = sqlite3.connect(str(db_path), timeout=20)
    try:
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        if "snapshots" not in tables:
            return None
        row = conn.execute(
            """SELECT payload_json FROM snapshots
               WHERE kind IN ('baseline_seed', 'rebaseline_seed')
               ORDER BY id DESC LIMIT 1"""
        ).fetchone()
        if not row:
            row = conn.execute(
                """SELECT payload_json FROM snapshots
                   WHERE kind = 'experiment_seed' ORDER BY id DESC LIMIT 1"""
            ).fetchone()
        if not row and "trial_run" in tables:
            trial_row = conn.execute(
                "SELECT fingerprint FROM trial_run WHERE id=1"
            ).fetchone()
            if trial_row and str(trial_row[0] or "").strip():
                return str(trial_row[0])
        if not row:
            return None
        try:
            payload = json.loads(row[0])
        except (TypeError, ValueError):
            return None
        previous = payload.get("model_fingerprint")
        return str(previous) if previous else None
    finally:
        conn.close()


def _latest_manifest_fingerprint(backup_dir: Path) -> str | None:
    if not backup_dir.exists():
        return None
    manifests = sorted(
        backup_dir.glob("*.json"),
        key=lambda path: (path.stat().st_mtime, path.name),
        reverse=True,
    )
    for manifest_path in manifests:
        try:
            data = json.loads(manifest_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if data.get("model_fingerprint"):
            return str(data["model_fingerprint"])
    return None


def freeze_baseline(
    db_path=None,
    backup_dir=None,
    label: str | None = None,
    now=None,
    fingerprint=None,
    rebaseline: bool = False,
    reason: str | None = None,
):
    """Crea snapshot semilla + copia read-only + manifiesto; devuelve el manifiesto."""
    reason_text = str(reason).strip() if reason is not None else ""
    if rebaseline and not reason_text:
        raise ValueError("--rebaseline requiere un motivo explicito en --reason")
    if not rebaseline and reason_text:
        raise ValueError("--reason solo es valido junto con --rebaseline")
    now = now or datetime.now(timezone.utc)
    db_path = Path(db_path or config.DB_PATH)
    if not db_path.is_absolute():
        db_path = ROOT / db_path
    if rebaseline:
        _assert_no_open_experiment(db_path)
    backup_dir = Path(backup_dir or ROOT / "data" / "backups")
    backup_dir.mkdir(parents=True, exist_ok=True)
    fingerprint = fingerprint or model_fingerprint()
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    if not label:
        label = "rebaseline" if rebaseline else "baseline"
    seed_kind = "rebaseline_seed" if rebaseline else "baseline_seed"
    previous_fingerprint = None
    if rebaseline:
        previous_fingerprint = _latest_seed_fingerprint(db_path) or _latest_manifest_fingerprint(backup_dir)

    data_snapshot_id = None
    backup_path = None
    manifest_path = None
    backup_sha256 = None
    integrity_check = None
    foreign_key_check = None
    if db_path.exists():
        stem = f"{label}-{stamp}"
        counter = 0
        while True:
            candidate_stem = stem if counter == 0 else f"{stem}-{counter}"
            candidate_backup = backup_dir / f"{candidate_stem}.sqlite"
            candidate_manifest = backup_dir / f"{candidate_stem}.json"
            if not candidate_backup.exists() and not candidate_manifest.exists():
                backup_path = candidate_backup
                manifest_path = candidate_manifest
                break
            counter += 1
        seed_payload = {
            "kind": seed_kind,
            "label": label,
            "version": config.VERSION,
            "model_policy": config.MODEL_POLICY,
            "model_fingerprint": fingerprint,
            "created_at": now.isoformat(),
            "source_db": str(db_path),
            "backup_path": str(backup_path),
            "manifest_path": str(manifest_path),
        }
        if rebaseline:
            seed_payload["previous_fingerprint"] = previous_fingerprint
            seed_payload["reason"] = reason_text
            seed_payload["rebaseline_reason"] = reason_text
        data_snapshot_id = _insert_seed_snapshot(
            db_path, seed_payload, now.isoformat(), kind=seed_kind
        )

        source = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
        target = sqlite3.connect(str(backup_path))
        try:
            source.backup(target)
            # La copia debe abrirse en solo lectura sin intentar crear sidecars WAL.
            target.execute("PRAGMA journal_mode=DELETE")
            target.commit()
            integrity_row = target.execute("PRAGMA integrity_check").fetchone()
            integrity_check = str(integrity_row[0]) if integrity_row else "unknown"
            fk_rows = target.execute("PRAGMA foreign_key_check").fetchall()
            foreign_key_check = [list(row) for row in fk_rows]
        finally:
            target.close()
            source.close()
        backup_sha256 = _sha256(backup_path)
        _readonly(backup_path)

    manifest = {
        "label": label,
        "version": config.VERSION,
        "model_policy": config.MODEL_POLICY,
        "model_fingerprint": fingerprint,
        "previous_fingerprint": previous_fingerprint if rebaseline else None,
        "rebaseline": bool(rebaseline),
        "reason": reason_text or None,
        "rebaseline_reason": reason_text if rebaseline else None,
        "snapshot_kind": seed_kind,
        "data_snapshot_id": data_snapshot_id,
        "created_at": now.isoformat(),
        "source_db": str(db_path),
        "backup_path": str(backup_path) if backup_path else None,
        "backup_sha256": backup_sha256,
        "manifest_path": str(manifest_path) if manifest_path else None,
        "integrity_check": integrity_check,
        "foreign_key_check": foreign_key_check,
        "read_only": True,
    }
    if manifest_path is None:
        manifest_path = _unique_path(backup_dir, f"{label}-{stamp}", ".json")
        manifest["manifest_path"] = str(manifest_path)
    manifest_path.write_text(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    _readonly(manifest_path)
    manifest["manifest_path"] = str(manifest_path)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description="Congela fingerprint, snapshot semilla y backup read-only de la DB.")
    parser.add_argument("--db", default=config.DB_PATH, help="Ruta de la DB SQLite (default: config.DB_PATH)")
    parser.add_argument("--label", default=None, help="Etiqueta de la copia (default: baseline/rebaseline)")
    parser.add_argument("--backup-dir", default=None, help="Directorio destino (default: data/backups)")
    parser.add_argument(
        "--rebaseline", action="store_true",
        help="Crea un nuevo baseline explicito (requiere --reason y experimento previo cerrado)",
    )
    parser.add_argument("--reason", default=None, help="Motivo auditable del rebaseline")
    args = parser.parse_args(argv)
    if args.rebaseline and not str(args.reason or "").strip():
        parser.error("--rebaseline requiere --reason \"...\"")
    if args.reason and not args.rebaseline:
        parser.error("--reason solo es valido junto con --rebaseline")
    try:
        manifest = freeze_baseline(
            db_path=args.db,
            backup_dir=args.backup_dir,
            label=args.label,
            rebaseline=args.rebaseline,
            reason=args.reason,
        )
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(manifest, indent=2, sort_keys=True, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
