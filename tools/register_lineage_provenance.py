"""Register durable population provenance from a verified historical DB copy.

Additive only: writes ``lineage_provenance_sets``/``lineage_provenance`` rows.
Never updates ``predictions``/``prediction_observations`` or the historical DB.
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

from storage.lineage_provenance import (  # noqa: E402
    PROVENANCE_POLICY,
    build_classification_context,
    canonical_json,
    classify_observation_row,
    classify_prediction_row,
    ensure_schema,
    register_provenance_rows,
    register_provenance_set,
    sha256_text,
)

LEGACY_PREDICTION_SET = "legacy_import_historical_copy_v1"
LEGACY_OBSERVATION_SET = "legacy_import_historical_copy_v1_observations"
DIAGNOSTIC_PREDICTION_SET = "diagnostic_pre_population_policy_v1"
DIAGNOSTIC_OBSERVATION_SET = "diagnostic_pre_population_policy_v1_observations"


def _open_ro(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(f"file:{path.resolve().as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _table_names(conn: sqlite3.Connection) -> set:
    return {
        str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _columns(conn: sqlite3.Connection, table: str) -> list:
    return [str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _ids_sha256(ids) -> str:
    return sha256_text(canonical_json(sorted(str(x) for x in ids)))


def register_from_historical_copy(
    *,
    db_path: Path,
    historical_db_path: Path,
    now: datetime | None = None,
) -> dict:
    db_path = Path(db_path).resolve()
    historical_db_path = Path(historical_db_path).resolve()
    if not db_path.is_file():
        raise ValueError("db_path inexistente")
    if not historical_db_path.is_file():
        raise ValueError("historical_db_path inexistente")
    if db_path == historical_db_path:
        raise ValueError("db_path y historical_db_path deben ser bases distintas")
    stamp = (now or datetime.now(timezone.utc))
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    stamp = stamp.astimezone(timezone.utc).isoformat()
    hist_sha = _sha256_file(historical_db_path)
    db_sha_before = _sha256_file(db_path)

    hist = _open_ro(historical_db_path)
    try:
        hist_tables = _table_names(hist)
        if "predictions" not in hist_tables:
            raise ValueError("historical_prediction_table_missing")
        hist_cols = _columns(hist, "predictions")
        hist_has_exp = "experiment_id" in hist_cols
        hist_has_snap = "data_snapshot_id" in hist_cols
        hist_has_obs = "prediction_observations" in hist_tables
        hist_has_lineage = "prediction_lineage" in hist_tables
        hist_rows = {
            str(row["id"]): dict(row)
            for row in hist.execute("SELECT * FROM predictions ORDER BY id").fetchall()
        }
        hist_trial_row = None
        if "trial_run" in hist_tables:
            r = hist.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if r is not None:
                hist_trial_row = dict(r)
        hist_snapshot_count = 0
        if "snapshots" in hist_tables:
            hist_snapshot_count = int(hist.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0])
    finally:
        hist.close()

    conn = sqlite3.connect(str(db_path), timeout=20, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    try:
        ensure_schema(conn)
        tables = _table_names(conn)
        if "predictions" not in tables:
            raise ValueError("staging_prediction_table_missing")
        staging_cols = _columns(conn, "predictions")
        missing_cols = [c for c in hist_cols if c not in staging_cols]
        if missing_cols:
            raise ValueError(f"staging_prediction_schema_incompatible:{missing_cols}")
        staging_rows = {
            str(row["id"]): dict(row)
            for row in conn.execute("SELECT * FROM predictions ORDER BY id").fetchall()
        }
        missing_in_staging = sorted(set(hist_rows) - set(staging_rows))
        mismatch_fields = []
        experiment_id_nonnull = []
        data_snapshot_nonnull = []
        for rid in sorted(hist_rows):
            if rid not in staging_rows:
                continue
            hr = hist_rows[rid]
            sr = staging_rows[rid]
            for col in hist_cols:
                if hr.get(col) != sr.get(col):
                    mismatch_fields.append({"id": rid, "field": col})
                    break
            if sr.get("experiment_id") not in (None, ""):
                experiment_id_nonnull.append(rid)
            if sr.get("data_snapshot_id") not in (None, ""):
                data_snapshot_nonnull.append(rid)
        if missing_in_staging or mismatch_fields:
            raise ValueError(
                "historical_copy_not_identical:"
                f"missing={len(missing_in_staging)},mismatch={len(mismatch_fields)}"
            )
        if experiment_id_nonnull:
            raise ValueError(
                f"historical_rows_have_experiment_id:{len(experiment_id_nonnull)}"
            )
        snapshot_ids = {
            int(r["id"]) for r in conn.execute("SELECT id FROM snapshots").fetchall()
        } if "snapshots" in tables else set()
        legacy_ids = sorted(hist_rows)
        legacy_evidence = {
            "policy": PROVENANCE_POLICY,
            "origin": "verified_historical_copy_import",
            "source_description": "protected historical installation SQLite (read-only source)",
            "source_db_sha256": hist_sha,
            "source_schema": {
                "prediction_columns": hist_cols,
                "has_experiment_id_column": hist_has_exp,
                "has_data_snapshot_id_column": hist_has_snap,
                "has_prediction_lineage_table": hist_has_lineage,
                "has_prediction_observations_table": hist_has_obs,
                "snapshot_count": hist_snapshot_count,
            },
            "source_trial_row_without_identity": bool(
                hist_trial_row
                and not hist_trial_row.get("experiment_id")
                and not hist_trial_row.get("data_snapshot_id")
            ),
            "source_prediction_count": len(hist_rows),
            "staging_predictions_matching_exact_core_fields_and_payload": len(legacy_ids),
            "missing_in_staging_count": len(missing_in_staging),
            "mismatched_rows_count": len(mismatch_fields),
            "experiment_id_nonnull_count": len(experiment_id_nonnull),
            "data_snapshot_id_nonnull_count": len(data_snapshot_nonnull),
            "ids_sha256": _ids_sha256(legacy_ids),
            "verification_rule": (
                "Exact original prediction IDs present in both SQLite copies with "
                "identical values for every historical column including payload_json; "
                "staging rows must not have experiment_id."
            ),
        }
        legacy_obs_evidence = {
            "policy": PROVENANCE_POLICY,
            "origin": "verified_historical_copy_import",
            "source_description": "protected historical installation SQLite (read-only source)",
            "source_db_sha256": hist_sha,
            "source_has_prediction_observations_table": hist_has_obs,
            "source_observation_count": 0,
            "staging_observations_registered_as_legacy": 0,
            "verification_rule": (
                "Historical schema has no prediction_observations table; all imported "
                "legacy rows are predictions only. Observations are not reclassified as legacy."
            ),
        }
        result = {
            "db_path": str(db_path),
            "historical_db_path": str(historical_db_path),
            "historical_db_sha256": hist_sha,
            "db_sha256_before": db_sha_before,
            "registered_at": stamp,
            "legacy_import": {},
            "diagnostic_backfill": {},
            "unclassified_remaining": {},
            "provenance_set_ids": [],
        }
        conn.execute("BEGIN IMMEDIATE")
        try:
            set_meta = register_provenance_set(
                conn, set_id=LEGACY_PREDICTION_SET, population="legacy_imported",
                row_type="prediction", evidence=legacy_evidence, registered_at=stamp,
            )
            row_meta = register_provenance_rows(
                conn, set_id=LEGACY_PREDICTION_SET, row_type="prediction",
                population="legacy_imported", row_ids=legacy_ids, registered_at=stamp,
            )
            obs_set_meta = register_provenance_set(
                conn, set_id=LEGACY_OBSERVATION_SET, population="legacy_imported",
                row_type="observation", evidence=legacy_obs_evidence, registered_at=stamp,
            )
            obs_row_meta = register_provenance_rows(
                conn, set_id=LEGACY_OBSERVATION_SET, row_type="observation",
                population="legacy_imported", row_ids=[], registered_at=stamp,
            )
            result["provenance_set_ids"].extend([LEGACY_PREDICTION_SET, LEGACY_OBSERVATION_SET])
            result["legacy_import"] = {
                "set_id": LEGACY_PREDICTION_SET,
                "prediction_rows": len(legacy_ids),
                "row_registration": row_meta,
                "evidence_sha256": set_meta.get("evidence_sha256"),
                "ids_sha256": legacy_evidence["ids_sha256"],
                "observation_set_id": LEGACY_OBSERVATION_SET,
                "observation_rows": 0,
                "observation_row_registration": obs_row_meta,
                "observation_evidence_sha256": obs_set_meta.get("evidence_sha256"),
            }
            # Backfill pre-existing diagnostic rows once. Future emissions are
            # tagged directly by record_predictions().
            existing_sets = {
                str(r["set_id"]) for r in conn.execute(
                    "SELECT set_id FROM lineage_provenance_sets"
                ).fetchall()
            }
            if DIAGNOSTIC_PREDICTION_SET not in existing_sets:
                ctx = build_classification_context(conn)
                diag_pred_ids = []
                manifest_matched = 0
                lineage_matched = 0
                unclassified_pred = 0
                for rid, row in staging_rows.items():
                    if rid in hist_rows:
                        continue
                    poprec = classify_prediction_row(row, ctx)
                    if poprec["population"] == "diagnostic":
                        diag_pred_ids.append(rid)
                        origin = (poprec.get("evidence") or {}).get("origin")
                        if origin == "analysis_run_manifest":
                            manifest_matched += 1
                        elif origin == "prediction_lineage":
                            lineage_matched += 1
                    elif poprec["population"] == "unclassified":
                        unclassified_pred += 1
                diag_pred_ids.sort()
                diag_evidence = {
                    "policy": PROVENANCE_POLICY,
                    "origin": "pre_existing_diagnostic_rows_verified_by_manifest_or_lineage",
                    "historical_schema_has_prediction_lineage_table": hist_has_lineage,
                    "historical_schema_has_prediction_observations_table": hist_has_obs,
                    "legacy_set_id": LEGACY_PREDICTION_SET,
                    "legacy_ids_sha256": legacy_evidence["ids_sha256"],
                    "diagnostic_prediction_count": len(diag_pred_ids),
                    "manifest_matched_count": manifest_matched,
                    "lineage_matched_count": lineage_matched,
                    "unclassified_remaining_count": unclassified_pred,
                    "manifest_snapshot_ids": sorted(
                        str(k) for k in (ctx.get("manifests") or {}).keys()
                    ),
                    "batch_snapshot_ids": sorted({
                        int(row.get("data_snapshot_id"))
                        for rid, row in staging_rows.items()
                        if rid in set(diag_pred_ids) and row.get("data_snapshot_id") is not None
                    }),
                    "ids_sha256": _ids_sha256(diag_pred_ids),
                    "verification_rule": (
                        "Rows absent from the verified historical import set with "
                        "experiment_id=NULL are diagnostic only when a complete "
                        "analysis_run_manifest or durable prediction_lineage references them; "
                        "otherwise they remain unclassified."
                    ),
                }
                dset = register_provenance_set(
                    conn, set_id=DIAGNOSTIC_PREDICTION_SET, population="diagnostic",
                    row_type="prediction", evidence=diag_evidence, registered_at=stamp,
                )
                drow = register_provenance_rows(
                    conn, set_id=DIAGNOSTIC_PREDICTION_SET, row_type="prediction",
                    population="diagnostic", row_ids=diag_pred_ids, registered_at=stamp,
                )
                result["provenance_set_ids"].append(DIAGNOSTIC_PREDICTION_SET)
                result["diagnostic_backfill"]["predictions"] = {
                    "count": len(diag_pred_ids), "row_registration": drow,
                    "evidence_sha256": dset.get("evidence_sha256"),
                    "manifest_matched": manifest_matched, "lineage_matched": lineage_matched,
                    "ids_sha256": diag_evidence["ids_sha256"],
                }
                result["unclassified_remaining"]["predictions"] = unclassified_pred
            else:
                result["diagnostic_backfill"]["predictions"] = {"already_registered": True}

            if DIAGNOSTIC_OBSERVATION_SET not in existing_sets:
                ctx = build_classification_context(conn)
                if "prediction_observations" in tables:
                    obs_rows = [
                        dict(r) for r in conn.execute(
                            "SELECT id, issued_at, model_fingerprint, data_snapshot_id, "
                            "experiment_id, payload_json FROM prediction_observations ORDER BY id"
                        ).fetchall()
                    ]
                else:
                    obs_rows = []
                diag_obs_ids = []
                obs_existing_snapshot = 0
                obs_unclassified = 0
                for row in obs_rows:
                    rid = str(row.get("id"))
                    poprec = classify_observation_row(row, ctx)
                    if poprec["population"] == "diagnostic":
                        diag_obs_ids.append(rid)
                        try:
                            if int(row.get("data_snapshot_id")) in snapshot_ids:
                                obs_existing_snapshot += 1
                        except (TypeError, ValueError):
                            pass
                    elif poprec["population"] == "unclassified":
                        obs_unclassified += 1
                diag_obs_ids.sort()
                diag_obs_evidence = {
                    "policy": PROVENANCE_POLICY,
                    "origin": "pre_existing_observation_rows_verified_by_snapshot_reference",
                    "historical_schema_has_prediction_observations_table": hist_has_obs,
                    "legacy_set_id": LEGACY_OBSERVATION_SET,
                    "diagnostic_observation_count": len(diag_obs_ids),
                    "existing_snapshot_reference_verified_count": obs_existing_snapshot,
                    "unclassified_remaining_count": obs_unclassified,
                    "referenced_snapshot_ids": sorted({
                        int(row.get("data_snapshot_id"))
                        for row in obs_rows
                        if str(row.get("id")) in set(diag_obs_ids) and row.get("data_snapshot_id") is not None
                    }),
                    "ids_sha256": _ids_sha256(diag_obs_ids),
                    "verification_rule": (
                        "Historical schema had no prediction_observations table and no "
                        "legacy observation IDs exist; new observation rows with "
                        "experiment_id=NULL and an existing data_snapshot_id are diagnostic."
                    ),
                }
                oset = register_provenance_set(
                    conn, set_id=DIAGNOSTIC_OBSERVATION_SET, population="diagnostic",
                    row_type="observation", evidence=diag_obs_evidence, registered_at=stamp,
                )
                orow = register_provenance_rows(
                    conn, set_id=DIAGNOSTIC_OBSERVATION_SET, row_type="observation",
                    population="diagnostic", row_ids=diag_obs_ids, registered_at=stamp,
                )
                result["provenance_set_ids"].append(DIAGNOSTIC_OBSERVATION_SET)
                result["diagnostic_backfill"]["observations"] = {
                    "count": len(diag_obs_ids), "row_registration": orow,
                    "evidence_sha256": oset.get("evidence_sha256"),
                    "existing_snapshot_reference_verified": obs_existing_snapshot,
                    "ids_sha256": diag_obs_evidence["ids_sha256"],
                }
                result["unclassified_remaining"]["observations"] = obs_unclassified
            else:
                result["diagnostic_backfill"]["observations"] = {"already_registered": True}
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except Exception:
                pass
            raise
        result["provenance_rows_total"] = int(conn.execute(
            "SELECT COUNT(*) FROM lineage_provenance"
        ).fetchone()[0])
        result["provenance_sets_total"] = int(conn.execute(
            "SELECT COUNT(*) FROM lineage_provenance_sets"
        ).fetchone()[0])
        result["staging_predictions_total"] = len(staging_rows)
        result["staging_observations_total"] = int(conn.execute(
            "SELECT COUNT(*) FROM prediction_observations"
        ).fetchone()[0]) if "prediction_observations" in tables else 0
    finally:
        conn.close()
    result["db_sha256_after"] = _sha256_file(db_path)
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="SQLite staging/checkout destino")
    parser.add_argument("--historical-db", required=True, help="Copia histórica read-only")
    parser.add_argument("--output", default=None, help="JSON de evidencia (opcional)")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO opcional")
    args = parser.parse_args(argv)
    now = None
    if args.now:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
    try:
        result = register_from_historical_copy(
            db_path=Path(args.db),
            historical_db_path=Path(args.historical_db),
            now=now,
        )
    except (ValueError, sqlite3.Error) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=2, ensure_ascii=False, default=str), encoding="utf-8")
    print(json.dumps({"ok": True, **result}, indent=2, ensure_ascii=False, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
