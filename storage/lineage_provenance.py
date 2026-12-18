"""Durable, auditable population provenance for predictions and observations.

Policy ``population_provenance_v1`` separates four populations without
rewriting immutable prediction/observation rows:

- ``legacy_imported``: rows proven to come from an imported historical copy
  (exact original IDs + verified immutable fields/payload stored in an additive
  provenance set/table).
- ``diagnostic``: new emissions outside a prospective experiment (durable
  emission provenance recorded by ``record_predictions`` or verifiable
  manifest/lineage evidence for pre-existing diagnostic batches).
- ``prospective``: rows verifiably linked to an identified modern experiment
  (experiment exists, fingerprint matches and issued_at is inside its window).
- ``unclassified``: no verifiable provenance or contradictory provenance.

The provenance tables are additive and append-only; they never update
``predictions`` or ``prediction_observations``.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

PROVENANCE_POLICY = "population_provenance_v1"
POPULATIONS = ("legacy_imported", "diagnostic", "prospective", "unclassified")
RECORDED_POPULATIONS = ("legacy_imported", "diagnostic", "prospective")

PROVENANCE_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS lineage_provenance_sets (
        set_id TEXT PRIMARY KEY,
        population TEXT NOT NULL CHECK(population IN ('legacy_imported','diagnostic','prospective')),
        row_type TEXT NOT NULL CHECK(row_type IN ('prediction','observation')),
        policy TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        evidence_sha256 TEXT NOT NULL,
        registered_at TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS lineage_provenance (
        row_type TEXT NOT NULL CHECK(row_type IN ('prediction','observation')),
        row_id TEXT NOT NULL,
        population TEXT NOT NULL CHECK(population IN ('legacy_imported','diagnostic','prospective')),
        set_id TEXT NOT NULL,
        policy TEXT NOT NULL,
        registered_at TEXT NOT NULL,
        PRIMARY KEY (row_type, row_id, policy)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_lineage_provenance_row ON lineage_provenance(row_type, row_id, policy)",
    "CREATE INDEX IF NOT EXISTS idx_lineage_provenance_set ON lineage_provenance(set_id)",
    """CREATE TRIGGER IF NOT EXISTS lineage_provenance_sets_no_update
       BEFORE UPDATE ON lineage_provenance_sets
       BEGIN SELECT RAISE(ABORT, 'lineage provenance sets are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS lineage_provenance_sets_no_delete
       BEFORE DELETE ON lineage_provenance_sets
       BEGIN SELECT RAISE(ABORT, 'lineage provenance sets are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS lineage_provenance_no_update
       BEFORE UPDATE ON lineage_provenance
       BEGIN SELECT RAISE(ABORT, 'lineage provenance rows are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS lineage_provenance_no_delete
       BEFORE DELETE ON lineage_provenance
       BEGIN SELECT RAISE(ABORT, 'lineage provenance rows are immutable'); END""",
)


def _utc_iso(value: Optional[datetime] = None) -> str:
    dt = value or datetime.now(timezone.utc)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _table_columns(conn: sqlite3.Connection, table: str) -> Set[str]:
    try:
        return {str(r[1]) for r in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Create additive provenance tables/triggers without implicit commits."""
    for statement in PROVENANCE_SCHEMA_STATEMENTS:
        conn.execute(statement)


def _row_dict(row: Any) -> Dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    try:
        return dict(row)
    except Exception:
        return {}


def register_provenance_set(
    conn: sqlite3.Connection,
    *,
    set_id: str,
    population: str,
    row_type: str,
    evidence: Mapping[str, Any],
    registered_at: Optional[str] = None,
    policy: str = PROVENANCE_POLICY,
) -> Dict[str, Any]:
    """Register an immutable evidence set (idempotent when evidence matches)."""
    if population not in RECORDED_POPULATIONS:
        raise ValueError(f"poblacion de procedencia invalida: {population!r}")
    if row_type not in ("prediction", "observation"):
        raise ValueError(f"row_type invalido: {row_type!r}")
    if not str(set_id or "").strip():
        raise ValueError("set_id requerido")
    payload = dict(evidence or {})
    raw = canonical_json(payload)
    digest = sha256_text(raw)
    stamp = str(registered_at or _utc_iso())
    ensure_schema(conn)
    existing = conn.execute(
        "SELECT * FROM lineage_provenance_sets WHERE set_id=?", (str(set_id),)
    ).fetchone()
    if existing is not None:
        ex = _row_dict(existing)
        if (
            ex.get("population") != population
            or ex.get("row_type") != row_type
            or ex.get("policy") != policy
            or ex.get("evidence_sha256") != digest
        ):
            raise ValueError(f"provenance_set_conflict:{set_id}")
        return {**ex, "already_present": True}
    conn.execute(
        "INSERT INTO lineage_provenance_sets "
        "(set_id, population, row_type, policy, evidence_json, evidence_sha256, registered_at) "
        "VALUES (?, ?, ?, ?, ?, ?, ?)",
        (str(set_id), population, row_type, policy, raw, digest, stamp),
    )
    return {
        "set_id": str(set_id),
        "population": population,
        "row_type": row_type,
        "policy": policy,
        "evidence_json": raw,
        "evidence_sha256": digest,
        "registered_at": stamp,
        "already_present": False,
    }


def register_provenance_rows(
    conn: sqlite3.Connection,
    *,
    set_id: str,
    row_type: str,
    population: str,
    row_ids: Iterable[str],
    registered_at: Optional[str] = None,
    policy: str = PROVENANCE_POLICY,
) -> Dict[str, int]:
    """Attach row IDs to a registered provenance set (idempotent, append-only)."""
    if population not in RECORDED_POPULATIONS:
        raise ValueError(f"poblacion de procedencia invalida: {population!r}")
    ensure_schema(conn)
    set_row = conn.execute(
        "SELECT * FROM lineage_provenance_sets WHERE set_id=?", (str(set_id),)
    ).fetchone()
    if set_row is None:
        raise ValueError(f"provenance_set_missing:{set_id}")
    set_data = _row_dict(set_row)
    if set_data.get("population") != population or set_data.get("row_type") != row_type or set_data.get("policy") != policy:
        raise ValueError(f"provenance_set_mismatch:{set_id}")
    ids = [str(rid) for rid in row_ids if rid is not None and str(rid) != ""]
    if not ids:
        return {"inserted": 0, "already_present": 0, "total": 0}
    # Deduplicate preserving order
    ids = list(dict.fromkeys(ids))
    existing: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute(
        "SELECT row_id, population, set_id FROM lineage_provenance "
        "WHERE row_type=? AND policy=?",
        (row_type, policy),
    ).fetchall():
        existing[str(row["row_id"])] = _row_dict(row)
    stamp = str(registered_at or _utc_iso())
    conflicts: List[Dict[str, str]] = []
    new_rows: List[Tuple[str, str, str, str, str, str]] = []
    already = 0
    for rid in ids:
        prior = existing.get(rid)
        if prior is not None:
            if prior.get("population") != population:
                conflicts.append({"row_id": rid, "existing_population": str(prior.get("population")), "new_population": population})
            else:
                already += 1
            continue
        new_rows.append((row_type, rid, population, str(set_id), policy, stamp))
    if conflicts:
        raise ValueError(f"provenance_row_conflict:{len(conflicts)}")
    if new_rows:
        conn.executemany(
            "INSERT INTO lineage_provenance "
            "(row_type, row_id, population, set_id, policy, registered_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            new_rows,
        )
    return {"inserted": len(new_rows), "already_present": already, "total": len(ids)}


def provenance_set_id_for_emission(row_type: str, population: str, issued_at: str, evidence: Mapping[str, Any]) -> str:
    digest = sha256_text(canonical_json({"row_type": row_type, "population": population, "issued_at": issued_at, "evidence": dict(evidence)}))[:20]
    return f"runtime:{row_type}:{population}:{digest}"


def record_emission_provenance(
    conn: sqlite3.Connection,
    *,
    row_type: str,
    row_ids: Sequence[str],
    experiment_id: Optional[str],
    data_snapshot_id: Optional[int],
    model_fingerprint: str,
    issued_at: str,
    lineage_roles: Optional[Sequence[str]] = None,
    evidence_extra: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Durably tag rows emitted by ``record_predictions`` (diagnostic/prospective)."""
    ids = [str(rid) for rid in row_ids if rid]
    if not ids:
        return {"inserted": 0, "population": None}
    population = "prospective" if experiment_id else "diagnostic"
    evidence = {
        "origin": "record_predictions",
        "policy": PROVENANCE_POLICY,
        "issued_at": str(issued_at),
        "experiment_id": experiment_id,
        "data_snapshot_id": data_snapshot_id,
        "model_fingerprint": model_fingerprint,
        "lineage_roles": sorted(str(r) for r in (lineage_roles or [])),
        "row_count_declared": len(ids),
    }
    if isinstance(evidence_extra, Mapping):
        for key, value in evidence_extra.items():
            if key not in evidence:
                evidence[str(key)] = value
    set_id = provenance_set_id_for_emission(row_type, population, str(issued_at), evidence)
    register_provenance_set(
        conn, set_id=set_id, population=population, row_type=row_type,
        evidence=evidence, registered_at=str(issued_at),
    )
    result = register_provenance_rows(
        conn, set_id=set_id, row_type=row_type, population=population,
        row_ids=ids, registered_at=str(issued_at),
    )
    return {"population": population, "set_id": set_id, **result}


def _load_sets(conn: sqlite3.Connection) -> Dict[str, Dict[str, Any]]:
    if not _table_exists(conn, "lineage_provenance_sets"):
        return {}
    out: Dict[str, Dict[str, Any]] = {}
    for row in conn.execute("SELECT * FROM lineage_provenance_sets ORDER BY registered_at, set_id").fetchall():
        rec = _row_dict(row)
        try:
            rec["evidence"] = json.loads(rec.get("evidence_json") or "{}")
        except (TypeError, ValueError):
            rec["evidence"] = {}
            rec["evidence_parse_error"] = True
        out[str(rec["set_id"])] = rec
    return out


def _load_provenance_rows(conn: sqlite3.Connection) -> Dict[Tuple[str, str], Dict[str, Any]]:
    if not _table_exists(conn, "lineage_provenance"):
        return {}
    out: Dict[Tuple[str, str], Dict[str, Any]] = {}
    rows = conn.execute(
        "SELECT * FROM lineage_provenance ORDER BY registered_at, policy, row_type, row_id"
    ).fetchall()
    for row in rows:
        rec = _row_dict(row)
        key = (str(rec.get("row_type")), str(rec.get("row_id")))
        out[key] = rec  # latest registered_at/policy wins for visibility; conflicts handled by classifier
    return out


def _load_experiments(conn: sqlite3.Connection) -> Dict[str, List[Dict[str, Any]]]:
    experiments: Dict[str, List[Dict[str, Any]]] = {}
    for table in ("trial_run", "trial_history"):
        if not _table_exists(conn, table):
            continue
        for row in conn.execute(f"SELECT * FROM {table}").fetchall():
            rec = _row_dict(row)
            exp_id = str(rec.get("experiment_id") or "").strip()
            if not exp_id:
                continue
            rec["source_table"] = table
            experiments.setdefault(exp_id, []).append(rec)
    return experiments


def _load_manifests(conn: sqlite3.Connection) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, List[str]]]:
    manifests: Dict[str, Dict[str, Any]] = {}
    by_prediction: Dict[str, List[str]] = {}
    if not _table_exists(conn, "snapshots"):
        return manifests, by_prediction
    try:
        rows = conn.execute(
            "SELECT id, created_at, payload_json FROM snapshots "
            "WHERE kind='analysis_run_manifest' ORDER BY id"
        ).fetchall()
    except sqlite3.Error:
        rows = []
    for row in rows:
        rec = _row_dict(row)
        sid = str(rec.get("id"))
        try:
            payload = json.loads(rec.get("payload_json") or "{}")
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        manifests[sid] = {
            "snapshot_id": int(rec["id"]) if str(rec.get("id", "")).isdigit() else rec.get("id"),
            "created_at": rec.get("created_at"),
            "payload": payload,
        }
        for pid in payload.get("prediction_ids") or []:
            by_prediction.setdefault(str(pid), []).append(sid)
    return manifests, by_prediction


def build_classification_context(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Load all durable evidence needed to classify rows read-only."""
    tables = {
        str(r[0]) for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }
    snapshot_ids: Set[int] = set()
    if "snapshots" in tables:
        for row in conn.execute("SELECT id FROM snapshots").fetchall():
            try:
                snapshot_ids.add(int(_row_dict(row).get("id")))
            except (TypeError, ValueError):
                continue
    lineage_counts: Dict[str, int] = {}
    if "prediction_lineage" in tables:
        for row in conn.execute(
            "SELECT prediction_id, COUNT(*) AS n FROM prediction_lineage GROUP BY prediction_id"
        ).fetchall():
            rec = _row_dict(row)
            lineage_counts[str(rec.get("prediction_id"))] = int(rec.get("n") or 0)
    manifests, manifest_ids_by_prediction = _load_manifests(conn)
    sets = _load_sets(conn)
    provenance_rows = _load_provenance_rows(conn)
    # Attach set metadata to each row so contradictions can be detected.
    post_contract_observations = set()
    post_contract_predictions = set()
    for key, rec in provenance_rows.items():
        set_meta = sets.get(str(rec.get("set_id")))
        rec["_set"] = set_meta
        evidence = (set_meta or {}).get("evidence") if isinstance(set_meta, Mapping) else None
        if isinstance(evidence, Mapping) and evidence.get("observation_lineage_contract"):
            if key[0] == "observation":
                post_contract_observations.add(str(key[1]))
            elif key[0] == "prediction":
                post_contract_predictions.add(str(key[1]))
    return {
        "policy": PROVENANCE_POLICY,
        "snapshot_ids": snapshot_ids,
        "experiments": _load_experiments(conn),
        "manifests": manifests,
        "manifest_ids_by_prediction": manifest_ids_by_prediction,
        "lineage_prediction_row_counts": lineage_counts,
        "provenance_sets": sets,
        "provenance_rows": provenance_rows,
        "post_contract_observations": post_contract_observations,
        "post_contract_predictions": post_contract_predictions,
        "legacy_import_evidence_present": any(
            s.get("population") == "legacy_imported" for s in sets.values()
        ),
    }


def _as_dict(row: Any) -> Dict[str, Any]:
    return dict(row) if row is not None else {}


def _verify_prospective_link(row: Mapping[str, Any], ctx: Mapping[str, Any]) -> Tuple[bool, List[str], Dict[str, Any]]:
    reasons: List[str] = []
    exp_id = str(row.get("experiment_id") or "").strip()
    evidence: Dict[str, Any] = {"experiment_id": exp_id or None, "origin": "experiment_link_verified"}
    if not exp_id:
        return False, ["experiment_id_missing"], evidence
    records = ctx.get("experiments", {}).get(exp_id) or []
    if not records:
        return False, ["experiment_not_found"], evidence
    row_fp = str(row.get("model_fingerprint") or "").strip()
    issued = _parse_ts(row.get("issued_at"))
    if issued is None:
        reasons.append("issued_at_invalid")
    matched = False
    for rec in records:
        exp_fp = str(rec.get("model_fingerprint") or rec.get("fingerprint") or "").strip()
        local: List[str] = []
        if not row_fp or not exp_fp or row_fp != exp_fp:
            local.append("experiment_fingerprint_mismatch")
        start = _parse_ts(rec.get("started_at"))
        end = _parse_ts(rec.get("ends_at"))
        closed = _parse_ts(rec.get("closed_at"))
        if issued is not None:
            if start is not None and issued < start:
                local.append("issued_before_experiment_start")
            if end is not None and issued > end:
                local.append("issued_after_experiment_end")
            if closed is not None and issued > closed:
                local.append("issued_after_experiment_close")
        if not local:
            matched = True
            evidence.update({
                "experiment_source_table": rec.get("source_table"),
                "experiment_status": rec.get("status"),
                "experiment_fingerprint": exp_fp,
                "experiment_started_at": rec.get("started_at"),
                "experiment_ends_at": rec.get("ends_at"),
                "experiment_closed_at": rec.get("closed_at"),
            })
            return True, [], evidence
        reasons.extend(local)
    # Deduplicate reasons preserving order.
    return False, list(dict.fromkeys(reasons)), evidence


def classify_prediction_row(row: Any, ctx: Mapping[str, Any]) -> Dict[str, Any]:
    rec = _as_dict(row)
    rid = str(rec.get("id"))
    exp_id = str(rec.get("experiment_id") or "").strip()
    stored = ctx.get("provenance_rows", {}).get(("prediction", rid))
    if stored is not None:
        pop = str(stored.get("population") or "")
        set_meta = stored.get("_set") or {}
        set_id = stored.get("set_id")
        if set_meta and (str(set_meta.get("population")) != pop or str(set_meta.get("row_type")) != "prediction"):
            return {
                "population": "unclassified", "provenance_status": "contradictory",
                "reasons": ["stored_provenance_set_mismatch"],
                "evidence": {"set_id": set_id, "stored_population": pop},
            }
        if pop == "legacy_imported":
            if exp_id:
                return {
                    "population": "unclassified", "provenance_status": "contradictory",
                    "reasons": ["legacy_imported_with_experiment_id"],
                    "evidence": {"set_id": set_id, "experiment_id": exp_id},
                }
            return {
                "population": "legacy_imported", "provenance_status": "verified", "reasons": [],
                "evidence": {
                    "origin": "durable_provenance_set", "set_id": set_id,
                    "policy": stored.get("policy") or set_meta.get("policy"),
                    "registered_at": stored.get("registered_at"),
                },
            }
        if pop == "diagnostic":
            if exp_id:
                return {
                    "population": "unclassified", "provenance_status": "contradictory",
                    "reasons": ["diagnostic_provenance_with_experiment_id"],
                    "evidence": {"set_id": set_id, "experiment_id": exp_id},
                }
            return {
                "population": "diagnostic", "provenance_status": "verified", "reasons": [],
                "evidence": {
                    "origin": "durable_provenance_set", "set_id": set_id,
                    "policy": stored.get("policy") or set_meta.get("policy"),
                    "registered_at": stored.get("registered_at"),
                },
            }
        if pop == "prospective":
            if not exp_id:
                return {
                    "population": "unclassified", "provenance_status": "contradictory",
                    "reasons": ["prospective_provenance_without_experiment_id"],
                    "evidence": {"set_id": set_id},
                }
            ok, reasons, ev = _verify_prospective_link(rec, ctx)
            if ok:
                return {"population": "prospective", "provenance_status": "verified", "reasons": [], "evidence": {**ev, "set_id": set_id}}
            return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["stored_prospective_link_invalid", *reasons], "evidence": {**ev, "set_id": set_id}}
        return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["stored_provenance_population_invalid"], "evidence": {"set_id": set_id, "stored_population": pop}}
    if exp_id:
        ok, reasons, ev = _verify_prospective_link(rec, ctx)
        if ok:
            return {"population": "prospective", "provenance_status": "verified", "reasons": [], "evidence": ev}
        return {"population": "unclassified", "provenance_status": "contradictory", "reasons": reasons, "evidence": ev}
    manifest_ids = ctx.get("manifest_ids_by_prediction", {}).get(rid) or []
    if manifest_ids:
        return {
            "population": "diagnostic", "provenance_status": "verified", "reasons": [],
            "evidence": {"origin": "analysis_run_manifest", "manifest_snapshot_ids": list(manifest_ids)},
        }
    lineage_rows = int(ctx.get("lineage_prediction_row_counts", {}).get(rid) or 0)
    if lineage_rows > 0:
        return {
            "population": "diagnostic", "provenance_status": "verified", "reasons": [],
            "evidence": {"origin": "prediction_lineage", "lineage_rows": lineage_rows},
        }
    return {
        "population": "unclassified", "provenance_status": "insufficient",
        "reasons": ["no_verifiable_provenance_evidence"],
        "evidence": {"data_snapshot_id": rec.get("data_snapshot_id"), "experiment_id": None},
    }


def classify_observation_row(row: Any, ctx: Mapping[str, Any]) -> Dict[str, Any]:
    rec = _as_dict(row)
    rid = str(rec.get("id"))
    exp_id = str(rec.get("experiment_id") or "").strip()
    stored = ctx.get("provenance_rows", {}).get(("observation", rid))
    if stored is not None:
        pop = str(stored.get("population") or "")
        set_meta = stored.get("_set") or {}
        set_id = stored.get("set_id")
        if set_meta and (str(set_meta.get("population")) != pop or str(set_meta.get("row_type")) != "observation"):
            return {
                "population": "unclassified", "provenance_status": "contradictory",
                "reasons": ["stored_provenance_set_mismatch"],
                "evidence": {"set_id": set_id, "stored_population": pop},
            }
        if pop == "legacy_imported":
            if exp_id:
                return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["legacy_imported_with_experiment_id"], "evidence": {"set_id": set_id, "experiment_id": exp_id}}
            return {"population": "legacy_imported", "provenance_status": "verified", "reasons": [], "evidence": {"origin": "durable_provenance_set", "set_id": set_id, "policy": stored.get("policy") or set_meta.get("policy"), "registered_at": stored.get("registered_at")}}
        if pop == "diagnostic":
            if exp_id:
                return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["diagnostic_provenance_with_experiment_id"], "evidence": {"set_id": set_id, "experiment_id": exp_id}}
            return {"population": "diagnostic", "provenance_status": "verified", "reasons": [], "evidence": {"origin": "durable_provenance_set", "set_id": set_id, "policy": stored.get("policy") or set_meta.get("policy"), "registered_at": stored.get("registered_at")}}
        if pop == "prospective":
            if not exp_id:
                return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["prospective_provenance_without_experiment_id"], "evidence": {"set_id": set_id}}
            ok, reasons, ev = _verify_prospective_link(rec, ctx)
            if ok:
                return {"population": "prospective", "provenance_status": "verified", "reasons": [], "evidence": {**ev, "set_id": set_id}}
            return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["stored_prospective_link_invalid", *reasons], "evidence": {**ev, "set_id": set_id}}
        return {"population": "unclassified", "provenance_status": "contradictory", "reasons": ["stored_provenance_population_invalid"], "evidence": {"set_id": set_id, "stored_population": pop}}
    if exp_id:
        ok, reasons, ev = _verify_prospective_link(rec, ctx)
        if ok:
            return {"population": "prospective", "provenance_status": "verified", "reasons": [], "evidence": ev}
        return {"population": "unclassified", "provenance_status": "contradictory", "reasons": reasons, "evidence": ev}
    snap = rec.get("data_snapshot_id")
    try:
        snap_int = int(snap) if snap is not None and str(snap).strip() != "" else None
    except (TypeError, ValueError):
        snap_int = None
    if snap_int is not None and snap_int in ctx.get("snapshot_ids", set()):
        return {
            "population": "diagnostic", "provenance_status": "verified", "reasons": [],
            "evidence": {"origin": "observation_snapshot_reference", "snapshot_id": snap_int},
        }
    return {
        "population": "unclassified", "provenance_status": "insufficient",
        "reasons": ["no_verifiable_provenance_evidence"],
        "evidence": {"data_snapshot_id": snap, "experiment_id": None},
    }


def _sanitize_evidence_value(value: Any) -> Any:
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            lowered = str(key).lower()
            if any(token in lowered for token in ("path", "token", "secret", "password", "api_key")):
                continue
            out[key] = _sanitize_evidence_value(item)
        return out
    if isinstance(value, list):
        return [_sanitize_evidence_value(v) for v in value[:50]]
    if isinstance(value, str) and len(value) > 500:
        return value[:500]
    return value


def provenance_evidence_for_api(ctx: Mapping[str, Any]) -> Dict[str, Any]:
    """Safe, path/secret-free summary of durable provenance evidence sets."""
    sets = []
    for set_id, rec in sorted(ctx.get("provenance_sets", {}).items()):
        sets.append({
            "set_id": set_id,
            "population": rec.get("population"),
            "row_type": rec.get("row_type"),
            "policy": rec.get("policy"),
            "registered_at": rec.get("registered_at"),
            "evidence_sha256": rec.get("evidence_sha256"),
            "evidence": _sanitize_evidence_value(rec.get("evidence") or {}),
        })
    return {
        "policy": PROVENANCE_POLICY,
        "sets": sets,
        "classification_scope": (
            "Procedencia verificable por conjuntos de IDs originales y evidencia de importación; "
            "experiment_id=NULL por sí solo no clasifica una fila como legacy."
        ),
    }
