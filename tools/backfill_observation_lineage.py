"""Additive, evidence-gated observation lineage backfill for previous runs.

Only links observations when an existing ``analysis_run_manifest`` and its
``picks`` snapshot reconstruct the exact observation set (IDs, immutable fields
and payload), and the manifest's ``prediction_ids`` all exist in the DB with the
same exact ``issued_at``.  No relation is inferred from timestamp proximity;
rows are never updated.  Unmatched observations remain reconstruction-limited.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from storage.observation_lineage import (  # noqa: E402
    OBSERVATION_BACKFILL_POLICY,
    canonical_json,
    ensure_schema,
    register_execution_snapshot_refs,
    register_observation_lineage_rows,
    sha256_text,
    snapshot_payload_sha256,
)
from storage.predictions import build_observations  # noqa: E402

_IMMUTABLE_FIELDS = (
    "issued_at", "match_key", "player", "player_key", "market", "side", "line",
    "market_line", "odds", "bookmaker", "tier", "raw_probability",
    "calibrated_probability", "reject_reason", "data_snapshot_id",
    "model_fingerprint", "experiment_id",
)


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _parse_ts(value):
    if value in (None, ""):
        return None
    try:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _json_obj(raw):
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def _row_dict(row):
    return dict(row) if row is not None else {}


def backfill_observation_lineage(db_path: Path, *, dry_run: bool = False, now=None) -> dict:
    db_path = Path(db_path).resolve()
    if not db_path.is_file():
        raise ValueError("db_path inexistente")
    stamp = now or datetime.now(timezone.utc)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    stamp_text = stamp.astimezone(timezone.utc).isoformat()
    before_hash = _file_sha256(db_path)
    conn = sqlite3.connect(str(db_path), timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=5000")
    result = {
        "db_path": str(db_path),
        "dry_run": bool(dry_run),
        "started_at": stamp_text,
        "policy": OBSERVATION_BACKFILL_POLICY,
        "db_sha256_before": before_hash,
        "manifests": [],
        "linked_observations": 0,
        "already_linked": 0,
        "remaining_unlinked": {},
        "before_counts": {},
        "after_counts": {},
        "mutation": {"predictions_updated": 0, "observations_updated": 0, "snapshots_updated": 0},
    }
    try:
        tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "snapshots" not in tables or "prediction_observations" not in tables:
            raise ValueError("tablas requeridas ausentes")
        result["before_counts"] = {
            "snapshots": conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
            "predictions": conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
            if "predictions" in tables else None,
            "prediction_observations": conn.execute("SELECT COUNT(*) FROM prediction_observations").fetchone()[0],
            "observation_lineage": conn.execute("SELECT COUNT(*) FROM observation_lineage").fetchone()[0]
            if "observation_lineage" in tables else 0,
            "analysis_run_snapshot_refs": conn.execute("SELECT COUNT(*) FROM analysis_run_snapshot_refs").fetchone()[0]
            if "analysis_run_snapshot_refs" in tables else 0,
        }
        existing_relations = {}
        if "observation_lineage" in tables:
            for r in conn.execute("SELECT * FROM observation_lineage").fetchall():
                existing_relations[str(r["observation_id"])] = _row_dict(r)
        manifests = [
            _row_dict(r) for r in conn.execute(
                "SELECT id, created_at, payload_json FROM snapshots WHERE kind='analysis_run_manifest' ORDER BY id"
            ).fetchall()
        ]
        planned = []
        for mrow in manifests:
            mid = int(mrow["id"])
            manifest = _json_obj(mrow.get("payload_json"))
            info = {
                "manifest_snapshot_id": mid,
                "manifest_created_at": mrow.get("created_at"),
                "manifest_sha256": snapshot_payload_sha256(mrow.get("payload_json")),
                "picks_snapshot_id": manifest.get("picks_snapshot_id"),
                "run_id": manifest.get("run_id"),
                "status": "skipped",
            }
            if "observation_ids" in manifest and manifest.get("observation_ids"):
                info["reason"] = "manifest_already_has_observation_ids"
                result["manifests"].append(info)
                continue
            picks_id = manifest.get("picks_snapshot_id")
            try:
                picks_id_int = int(picks_id)
            except (TypeError, ValueError):
                picks_id_int = None
            picks_row = conn.execute(
                "SELECT id, created_at, kind, payload_json FROM snapshots WHERE id=?", (picks_id_int,)
            ).fetchone() if picks_id_int is not None else None
            if picks_row is None or str(picks_row["kind"]) != "picks":
                info["reason"] = "picks_snapshot_missing_or_invalid"
                result["manifests"].append(info)
                continue
            picks_payload = _json_obj(picks_row["payload_json"])
            picks_sha = snapshot_payload_sha256(picks_row["payload_json"])
            fp = str(manifest.get("model_fingerprint") or "")
            prediction_ids = [str(x) for x in (manifest.get("prediction_ids") or [])]
            if not fp or not prediction_ids:
                info["reason"] = "manifest_fingerprint_or_prediction_ids_missing"
                result["manifests"].append(info)
                continue
            pred_rows = []
            missing_preds = []
            for pid in prediction_ids:
                prow = conn.execute("SELECT id, issued_at, model_fingerprint FROM predictions WHERE id=?", (pid,)).fetchone()
                if prow is None:
                    missing_preds.append(pid)
                else:
                    pred_rows.append(_row_dict(prow))
            if missing_preds:
                info["reason"] = "manifest_prediction_ids_missing"
                info["missing_prediction_ids"] = len(missing_preds)
                result["manifests"].append(info)
                continue
            issued_values = sorted({str(r.get("issued_at") or "") for r in pred_rows})
            if len(issued_values) != 1 or not issued_values[0]:
                info["reason"] = "manifest_prediction_issued_at_not_unique"
                info["issued_values"] = issued_values[:5]
                result["manifests"].append(info)
                continue
            issued_text = issued_values[0]
            issued_dt = _parse_ts(issued_text)
            if issued_dt is None:
                info["reason"] = "manifest_prediction_issued_at_invalid"
                result["manifests"].append(info)
                continue
            obs_rows = [
                _row_dict(r) for r in conn.execute(
                    "SELECT * FROM prediction_observations WHERE model_fingerprint=? AND issued_at=? ORDER BY id",
                    (fp, issued_text),
                ).fetchall()
            ]
            if not obs_rows:
                info["reason"] = "no_observations_for_manifest_issue"
                result["manifests"].append(info)
                continue
            data_snapshot_ids = {r.get("data_snapshot_id") for r in obs_rows}
            experiment_ids = {r.get("experiment_id") for r in obs_rows}
            if len(data_snapshot_ids) != 1 or len(experiment_ids) != 1:
                info["reason"] = "mixed_snapshot_or_experiment_in_observation_group"
                result["manifests"].append(info)
                continue
            data_snapshot_id = next(iter(data_snapshot_ids))
            experiment_id = next(iter(experiment_ids))
            manifest_trial = manifest.get("trial_state") if isinstance(manifest.get("trial_state"), dict) else {}
            if experiment_id is not None and manifest_trial.get("experiment_id") not in (None, experiment_id):
                info["reason"] = "experiment_id_mismatch_with_manifest_trial_state"
                result["manifests"].append(info)
                continue
            rebuilt = build_observations(
                picks_payload, issued_dt, fp, data_snapshot_id,
                experiment_id=experiment_id, include_relation_meta=True,
            )
            rebuilt_by_id = {str(o["id"]): o for o in rebuilt}
            saved_by_id = {str(r["id"]): r for r in obs_rows}
            exact = set(rebuilt_by_id) == set(saved_by_id) and len(rebuilt) == len(obs_rows)
            mismatches = []
            if exact:
                for oid in sorted(rebuilt_by_id):
                    b = rebuilt_by_id[oid]
                    r = saved_by_id[oid]
                    for field in _IMMUTABLE_FIELDS:
                        if b.get(field) != r.get(field):
                            mismatches.append({"observation_id": oid, "field": field})
                            break
                    if json.loads(b.get("payload_json") or "{}") != json.loads(r.get("payload_json") or "{}"):
                        mismatches.append({"observation_id": oid, "field": "payload_json"})
                if mismatches:
                    exact = False
            if not exact:
                info["reason"] = "exact_observation_set_match_failed"
                info["saved_count"] = len(obs_rows)
                info["rebuilt_count"] = len(rebuilt)
                info["mismatch_sample"] = mismatches[:5]
                result["manifests"].append(info)
                continue
            # Verify every relation source record matches the exact picks payload.
            source_mismatch = 0
            for obs in rebuilt:
                meta = obs.get("relation_meta") or {}
                sr = meta.get("source_reference") or {}
                kind = str(sr.get("kind") or "")
                idx = sr.get("index")
                bucket = picks_payload.get(kind)
                try:
                    idx_int = int(idx)
                except (TypeError, ValueError):
                    idx_int = -1
                if not isinstance(bucket, list) or idx_int < 0 or idx_int >= len(bucket) or not isinstance(bucket[idx_int], dict):
                    source_mismatch += 1
                    continue
                if sha256_text(canonical_json(bucket[idx_int])) != str(sr.get("record_sha256") or ""):
                    source_mismatch += 1
            if source_mismatch:
                info["reason"] = "source_record_match_failed"
                info["source_mismatch_count"] = source_mismatch
                result["manifests"].append(info)
                continue
            input_snapshots = []
            for item in manifest.get("input_snapshots") or []:
                if not isinstance(item, dict):
                    continue
                if item.get("role") and item.get("snapshot_id") is not None:
                    input_snapshots.append({
                        "role": item.get("role"),
                        "snapshot_id": item.get("snapshot_id"),
                        "payload_sha256": item.get("payload_sha256"),
                    })
            observation_ids_sha = sha256_text(canonical_json(sorted(saved_by_id)))
            entries = []
            for obs in rebuilt:
                meta = obs.get("relation_meta") or {}
                evidence = dict(meta.get("evidence") or {})
                evidence.update({
                    "policy": OBSERVATION_BACKFILL_POLICY,
                    "origin": "exact_manifest_picks_reconstruction",
                    "manifest_snapshot_id": mid,
                    "picks_snapshot_id": picks_id_int,
                    "manifest_created_at": mrow.get("created_at"),
                    "issued_at": issued_text,
                    "source_picks_sha256": picks_sha,
                    "manifest_sha256": info["manifest_sha256"],
                    "recomputed_ids_sha256": observation_ids_sha,
                    "recomputed_count": len(rebuilt),
                    "match_rule": "exact_ids_fields_payload_and_manifest_prediction_ids_issued_at",
                })
                entries.append({
                    "observation_id": str(obs["id"]),
                    "offer_reference": meta.get("offer_reference") or {},
                    "identity_availability": meta.get("identity_availability") or {},
                    "source_reference": meta.get("source_reference") or {},
                    "evidence": evidence,
                })
            already = sum(1 for oid in saved_by_id if oid in existing_relations)
            info.update({
                "status": "matched_exact",
                "matched_manifest_predictions": len(pred_rows),
                "issued_at": issued_text,
                "data_snapshot_id": data_snapshot_id,
                "experiment_id": experiment_id,
                "matched_observations": len(obs_rows),
                "already_linked": already,
                "to_link": len(obs_rows) - already,
                "observation_ids_sha256": observation_ids_sha,
                "source_picks_sha256": picks_sha,
                "input_snapshot_count": len(input_snapshots),
            })
            result["manifests"].append(info)
            planned.append((info, input_snapshots, entries))
        if not dry_run:
            ensure_schema(conn)
            conn.execute("BEGIN IMMEDIATE")
            try:
                for info, input_snapshots, entries in planned:
                    refs = register_execution_snapshot_refs(
                        conn,
                        execution_id=str(info.get("run_id") or f"manifest:{info['manifest_snapshot_id']}"),
                        manifest_snapshot_id=int(info["manifest_snapshot_id"]),
                        picks_snapshot_id=int(info["picks_snapshot_id"]),
                        data_snapshot_id=info.get("data_snapshot_id"),
                        input_snapshots=input_snapshots,
                        recorded_at=stamp,
                    )
                    rows = register_observation_lineage_rows(
                        conn,
                        entries=entries,
                        execution_id=str(info.get("run_id") or f"manifest:{info['manifest_snapshot_id']}"),
                        manifest_snapshot_id=int(info["manifest_snapshot_id"]),
                        picks_snapshot_id=int(info["picks_snapshot_id"]),
                        data_snapshot_id=info.get("data_snapshot_id"),
                        policy=OBSERVATION_BACKFILL_POLICY,
                        recorded_at=stamp,
                    )
                    info["registered_refs"] = refs
                    info["registered_observations"] = rows
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except Exception:
                    pass
                raise
        # Compute post-run counts / remaining unlinked summary (visible in both modes).
        after_tables = {str(r[0]) for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        linked_ids = set()
        existing_policy = Counter()
        if "observation_lineage" in after_tables:
            for r in conn.execute("SELECT observation_id, policy FROM observation_lineage").fetchall():
                linked_ids.add(str(r["observation_id"]))
                existing_policy[str(r["policy"])] += 1
        elif dry_run:
            linked_ids = set(existing_relations)
        if dry_run:
            for info, _inputs, entries in planned:
                for entry in entries:
                    if entry["observation_id"] not in linked_ids:
                        linked_ids.add(entry["observation_id"])
                        existing_policy[OBSERVATION_BACKFILL_POLICY] += 1
                    else:
                        existing_policy[OBSERVATION_BACKFILL_POLICY] += 0
        result["linked_observations"] = len(linked_ids)
        result["by_policy"] = dict(sorted(existing_policy.items()))
        for info, _inputs, entries in planned:
            result["already_linked"] += int(info.get("already_linked", 0))
        remaining = []
        for r in conn.execute("SELECT id, issued_at, model_fingerprint, experiment_id, data_snapshot_id FROM prediction_observations ORDER BY id").fetchall():
            oid = str(r["id"])
            if oid not in linked_ids:
                remaining.append(_row_dict(r))
        result["remaining_unlinked"] = {
            "total": len(remaining),
            "by_fingerprint_issued_at": [
                {"model_fingerprint": fp, "issued_at": issued, "count": count}
                for (fp, issued), count in sorted(Counter(
                    (str(x.get("model_fingerprint") or ""), str(x.get("issued_at") or "")) for x in remaining
                ).items())
            ],
        }
        result["after_counts"] = {
            "snapshots": conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0],
            "predictions": conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
            if "predictions" in tables else None,
            "prediction_observations": conn.execute("SELECT COUNT(*) FROM prediction_observations").fetchone()[0],
            "observation_lineage": conn.execute("SELECT COUNT(*) FROM observation_lineage").fetchone()[0]
            if "observation_lineage" in after_tables else 0,
            "analysis_run_snapshot_refs": conn.execute("SELECT COUNT(*) FROM analysis_run_snapshot_refs").fetchone()[0]
            if "analysis_run_snapshot_refs" in after_tables else 0,
        }
    finally:
        conn.close()
    result["db_sha256_after"] = _file_sha256(db_path)
    result["completed_at"] = datetime.now(timezone.utc).isoformat()
    return result


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--output", default=None)
    parser.add_argument("--now", default=None)
    args = parser.parse_args(argv)
    now = None
    if args.now:
        now = datetime.fromisoformat(args.now.replace("Z", "+00:00"))
    try:
        result = backfill_observation_lineage(Path(args.db), dry_run=args.dry_run, now=now)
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
