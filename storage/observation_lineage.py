"""Durable, immutable execution lineage for prediction observations.

Policy ``observation_lineage_v1`` links every new observation emitted by the
current pipeline to a common ``analysis_run_manifest`` execution snapshot,
its ``picks`` output snapshot, the raw data snapshot and all inference input
snapshots.  Payloads are not duplicated per observation: the relation stores
exact offer/identity/availability evidence, the source-record index and a
content hash, and resolution traverses the immutable manifest/picks snapshots.

For observations emitted before this contract, policy
``observation_lineage_manifest_reconstruction_v1`` only registers relations
when an existing manifest + picks snapshot reconstructs the exact observation
set (IDs, fields and payload) without inference; otherwise they remain
``reconstruction_limited``.  Neither path updates ``prediction_observations``.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

OBSERVATION_LINEAGE_POLICY = "observation_lineage_v1"
OBSERVATION_BACKFILL_POLICY = "observation_lineage_manifest_reconstruction_v1"
OBSERVATION_CONTRACT_KEY = "observation_lineage_contract"

_OBSERVATION_IMMUTABLE_FIELDS = (
    "id", "issued_at", "match_key", "player", "player_key", "market", "side",
    "line", "market_line", "odds", "bookmaker", "tier", "raw_probability",
    "calibrated_probability", "reject_reason", "data_snapshot_id",
    "model_fingerprint", "experiment_id",
)

SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS analysis_run_snapshot_refs (
        execution_id TEXT NOT NULL,
        manifest_snapshot_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        snapshot_id INTEGER NOT NULL,
        snapshot_kind TEXT,
        payload_sha256 TEXT,
        captured_at TEXT,
        created_at TEXT NOT NULL,
        PRIMARY KEY (execution_id, role, snapshot_id)
    )""",
    "CREATE INDEX IF NOT EXISTS idx_analysis_run_refs_snapshot ON analysis_run_snapshot_refs(snapshot_id)",
    "CREATE INDEX IF NOT EXISTS idx_analysis_run_refs_manifest ON analysis_run_snapshot_refs(manifest_snapshot_id)",
    """CREATE TABLE IF NOT EXISTS observation_lineage (
        observation_id TEXT PRIMARY KEY,
        execution_id TEXT NOT NULL,
        manifest_snapshot_id INTEGER NOT NULL,
        picks_snapshot_id INTEGER,
        data_snapshot_id INTEGER,
        policy TEXT NOT NULL,
        observation_sha256 TEXT NOT NULL,
        offer_reference_json TEXT NOT NULL DEFAULT '{}',
        identity_availability_json TEXT NOT NULL DEFAULT '{}',
        source_reference_json TEXT NOT NULL DEFAULT '{}',
        evidence_json TEXT NOT NULL DEFAULT '{}',
        recorded_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS idx_observation_lineage_manifest ON observation_lineage(manifest_snapshot_id)",
    "CREATE INDEX IF NOT EXISTS idx_observation_lineage_picks ON observation_lineage(picks_snapshot_id)",
    "CREATE INDEX IF NOT EXISTS idx_observation_lineage_execution ON observation_lineage(execution_id)",
    """CREATE TRIGGER IF NOT EXISTS analysis_run_snapshot_refs_no_update
       BEFORE UPDATE ON analysis_run_snapshot_refs
       BEGIN SELECT RAISE(ABORT, 'analysis run snapshot refs are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS analysis_run_snapshot_refs_no_delete
       BEFORE DELETE ON analysis_run_snapshot_refs
       BEGIN SELECT RAISE(ABORT, 'analysis run snapshot refs are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS observation_lineage_no_update
       BEFORE UPDATE ON observation_lineage
       BEGIN SELECT RAISE(ABORT, 'observation lineage is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS observation_lineage_no_delete
       BEFORE DELETE ON observation_lineage
       BEGIN SELECT RAISE(ABORT, 'observation lineage is immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS snapshots_lineage_refs_no_update
       BEFORE UPDATE ON snapshots
       WHEN EXISTS (SELECT 1 FROM analysis_run_snapshot_refs WHERE snapshot_id = OLD.id)
         OR EXISTS (
           SELECT 1 FROM observation_lineage
           WHERE manifest_snapshot_id = OLD.id OR picks_snapshot_id = OLD.id
              OR data_snapshot_id = OLD.id
         )
       BEGIN SELECT RAISE(ABORT, 'analysis lineage snapshots are immutable'); END""",
    """CREATE TRIGGER IF NOT EXISTS snapshots_lineage_refs_no_delete
       BEFORE DELETE ON snapshots
       WHEN EXISTS (SELECT 1 FROM analysis_run_snapshot_refs WHERE snapshot_id = OLD.id)
         OR EXISTS (
           SELECT 1 FROM observation_lineage
           WHERE manifest_snapshot_id = OLD.id OR picks_snapshot_id = OLD.id
              OR data_snapshot_id = OLD.id
         )
       BEGIN SELECT RAISE(ABORT, 'analysis lineage snapshots cannot be deleted'); END""",
)


def _utc_iso(value: Optional[Any] = None) -> str:
    if isinstance(value, datetime):
        dt = value
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    return str(value) if value else datetime.now(timezone.utc).isoformat()


def canonical_json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=str)


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def snapshot_payload_sha256(raw_payload: Any) -> str:
    return hashlib.sha256(str(raw_payload).encode("utf-8")).hexdigest()


def ensure_schema(conn: sqlite3.Connection) -> None:
    for statement in SCHEMA_STATEMENTS:
        conn.execute(statement)


def _table_exists(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)
    ).fetchone() is not None


def _row_dict(row: Any) -> Dict[str, Any]:
    if row is None:
        return {}
    try:
        return dict(row)
    except Exception:
        return {}


def _parse_json(raw: Any, default: Any) -> Any:
    if isinstance(raw, (dict, list)):
        return raw
    try:
        parsed = json.loads(raw or "")
    except (TypeError, ValueError):
        return default
    return parsed


def observation_sha256(row: Mapping[str, Any], payload: Optional[Mapping[str, Any]] = None) -> str:
    rec = dict(row or {})
    if payload is None:
        payload = _parse_json(rec.get("payload_json"), {})
    core = {key: rec.get(key) for key in _OBSERVATION_IMMUTABLE_FIELDS}
    core["payload"] = payload
    return sha256_text(canonical_json(core))


def _snapshot_row(conn: sqlite3.Connection, snapshot_id: Any) -> Optional[Dict[str, Any]]:
    if snapshot_id in (None, ""):
        return None
    try:
        sid = int(snapshot_id)
    except (TypeError, ValueError):
        return None
    row = conn.execute(
        "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?", (sid,)
    ).fetchone()
    if row is None:
        return None
    rec = _row_dict(row)
    rec["id"] = int(rec["id"])
    rec["payload_sha256"] = snapshot_payload_sha256(rec.get("payload_json"))
    rec["data"] = _parse_json(rec.get("payload_json"), {})
    return rec


def _insert_ref(conn: sqlite3.Connection, *, execution_id: str, manifest_snapshot_id: int,
                role: str, snapshot: Mapping[str, Any], created_at: str,
                declared_sha256: Optional[str] = None) -> Tuple[str, int]:
    actual_sha = str(snapshot.get("payload_sha256") or snapshot_payload_sha256(snapshot.get("payload_json")))
    if declared_sha256 and str(declared_sha256) != actual_sha:
        raise ValueError(f"snapshot_sha256_mismatch:{role}:{snapshot.get('id')}")
    existing = conn.execute(
        """SELECT * FROM analysis_run_snapshot_refs
           WHERE execution_id=? AND role=? AND snapshot_id=?""",
        (execution_id, role, int(snapshot["id"])),
    ).fetchone()
    if existing is not None:
        rec = _row_dict(existing)
        if (
            int(rec.get("manifest_snapshot_id") or -1) != int(manifest_snapshot_id)
            or str(rec.get("payload_sha256") or "") != actual_sha
            or str(rec.get("snapshot_kind") or "") != str(snapshot.get("kind") or "")
        ):
            raise ValueError(f"snapshot_ref_conflict:{role}:{snapshot.get('id')}")
        return "already_present", 0
    conn.execute(
        """INSERT INTO analysis_run_snapshot_refs
           (execution_id, manifest_snapshot_id, role, snapshot_id, snapshot_kind,
            payload_sha256, captured_at, created_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            execution_id, int(manifest_snapshot_id), role, int(snapshot["id"]),
            str(snapshot.get("kind") or ""), actual_sha,
            snapshot.get("created_at"), created_at,
        ),
    )
    return "inserted", 1


def register_execution_snapshot_refs(
    conn: sqlite3.Connection,
    *,
    execution_id: str,
    manifest_snapshot_id: int,
    picks_snapshot_id: Optional[int] = None,
    data_snapshot_id: Optional[int] = None,
    input_snapshots: Optional[Sequence[Mapping[str, Any]]] = None,
    recorded_at: Optional[Any] = None,
) -> Dict[str, Any]:
    """Bind an execution to every immutable snapshot needed for resolution."""
    ensure_schema(conn)
    stamp = _utc_iso(recorded_at)
    exec_id = str(execution_id or "").strip()
    if not exec_id:
        raise ValueError("execution_id requerido")
    manifest = _snapshot_row(conn, manifest_snapshot_id)
    if manifest is None or manifest.get("kind") != "analysis_run_manifest":
        raise ValueError("manifest_snapshot_missing_or_invalid")
    inserted = 0
    already = 0
    entries: List[Tuple[str, Dict[str, Any], Optional[str]]] = [
        ("manifest", manifest, manifest["payload_sha256"]),
    ]
    if picks_snapshot_id not in (None, ""):
        picks = _snapshot_row(conn, picks_snapshot_id)
        if picks is None or picks.get("kind") != "picks":
            raise ValueError("picks_snapshot_missing_or_invalid")
        entries.append(("picks", picks, None))
    for item in input_snapshots or []:
        if not isinstance(item, Mapping):
            continue
        role = str(item.get("role") or "").strip()
        sid = item.get("snapshot_id")
        if not role or sid in (None, ""):
            continue
        snap = _snapshot_row(conn, sid)
        if snap is None:
            raise ValueError(f"input_snapshot_missing:{role}:{sid}")
        declared = item.get("payload_sha256")
        if declared and str(declared) != snap["payload_sha256"]:
            raise ValueError(f"input_snapshot_sha256_mismatch:{role}:{sid}")
        entries.append((role, snap, declared))
    if data_snapshot_id not in (None, ""):
        data_snap = _snapshot_row(conn, data_snapshot_id)
        if data_snap is None:
            raise ValueError("observation_data_snapshot_missing")
        if all(int(s["id"]) != int(data_snap["id"]) for _, s, _ in entries):
            entries.append(("observation_data_snapshot", data_snap, None))
    for role, snap, declared in entries:
        status, count = _insert_ref(
            conn, execution_id=exec_id, manifest_snapshot_id=int(manifest_snapshot_id),
            role=role, snapshot=snap, created_at=stamp, declared_sha256=declared,
        )
        inserted += count
        already += int(status == "already_present")
    return {"execution_id": exec_id, "inserted": inserted, "already_present": already, "snapshot_refs": len(entries)}


def register_observation_lineage_rows(
    conn: sqlite3.Connection,
    *,
    entries: Sequence[Mapping[str, Any]],
    execution_id: str,
    manifest_snapshot_id: int,
    picks_snapshot_id: Optional[int],
    data_snapshot_id: Optional[int],
    policy: str = OBSERVATION_LINEAGE_POLICY,
    recorded_at: Optional[Any] = None,
) -> Dict[str, int]:
    """Append immutable observation relations after verifying the row digest."""
    ensure_schema(conn)
    stamp = _utc_iso(recorded_at)
    inserted = 0
    already = 0
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        obs_id = str(entry.get("observation_id") or "").strip()
        if not obs_id:
            raise ValueError("observation_id requerido")
        row = conn.execute(
            "SELECT * FROM prediction_observations WHERE id=?", (obs_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"observation_missing:{obs_id}")
        rec = _row_dict(row)
        payload = _parse_json(rec.get("payload_json"), {})
        digest = observation_sha256(rec, payload)
        declared_digest = str(entry.get("observation_sha256") or digest)
        if declared_digest != digest:
            raise ValueError(f"observation_sha256_mismatch:{obs_id}")
        inferred_data_snapshot = rec.get("data_snapshot_id")
        relation = {
            "observation_id": obs_id,
            "execution_id": str(execution_id),
            "manifest_snapshot_id": int(manifest_snapshot_id),
            "picks_snapshot_id": int(picks_snapshot_id) if picks_snapshot_id not in (None, "") else None,
            "data_snapshot_id": int(inferred_data_snapshot) if inferred_data_snapshot not in (None, "") else (
                int(data_snapshot_id) if data_snapshot_id not in (None, "") else None
            ),
            "policy": str(policy),
            "observation_sha256": digest,
            "offer_reference_json": canonical_json(entry.get("offer_reference") or {}),
            "identity_availability_json": canonical_json(entry.get("identity_availability") or {}),
            "source_reference_json": canonical_json(entry.get("source_reference") or {}),
            "evidence_json": canonical_json(entry.get("evidence") or {}),
            "recorded_at": stamp,
        }
        existing = conn.execute(
            "SELECT * FROM observation_lineage WHERE observation_id=?", (obs_id,)
        ).fetchone()
        if existing is not None:
            ex = _row_dict(existing)
            fields = (
                "execution_id", "manifest_snapshot_id", "picks_snapshot_id", "data_snapshot_id",
                "policy", "observation_sha256", "offer_reference_json",
                "identity_availability_json", "source_reference_json", "evidence_json",
            )
            if any(str(ex.get(f)) != str(relation.get(f)) for f in fields):
                raise ValueError(f"observation_lineage_conflict:{obs_id}")
            already += 1
            continue
        conn.execute(
            """INSERT INTO observation_lineage
               (observation_id, execution_id, manifest_snapshot_id, picks_snapshot_id,
                data_snapshot_id, policy, observation_sha256, offer_reference_json,
                identity_availability_json, source_reference_json, evidence_json, recorded_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                relation["observation_id"], relation["execution_id"],
                relation["manifest_snapshot_id"], relation["picks_snapshot_id"],
                relation["data_snapshot_id"], relation["policy"],
                relation["observation_sha256"], relation["offer_reference_json"],
                relation["identity_availability_json"], relation["source_reference_json"],
                relation["evidence_json"], relation["recorded_at"],
            ),
        )
        inserted += 1
    return {"inserted": inserted, "already_present": already, "total": len(entries)}


def link_execution(
    conn: sqlite3.Connection,
    *,
    execution_id: str,
    manifest_snapshot_id: int,
    picks_snapshot_id: Optional[int],
    data_snapshot_id: Optional[int],
    input_snapshots: Optional[Sequence[Mapping[str, Any]]] = None,
    observations: Optional[Sequence[Mapping[str, Any]]] = None,
    policy: str = OBSERVATION_LINEAGE_POLICY,
    recorded_at: Optional[Any] = None,
) -> Dict[str, Any]:
    refs = register_execution_snapshot_refs(
        conn, execution_id=execution_id, manifest_snapshot_id=manifest_snapshot_id,
        picks_snapshot_id=picks_snapshot_id, data_snapshot_id=data_snapshot_id,
        input_snapshots=input_snapshots, recorded_at=recorded_at,
    )
    rows = register_observation_lineage_rows(
        conn, entries=observations or [], execution_id=execution_id,
        manifest_snapshot_id=manifest_snapshot_id, picks_snapshot_id=picks_snapshot_id,
        data_snapshot_id=data_snapshot_id, policy=policy, recorded_at=recorded_at,
    )
    return {"snapshot_refs": refs, "observation_rows": rows}


def _availability_evidence(analysis: Optional[Mapping[str, Any]], match_key: str) -> Dict[str, Any]:
    summary = (analysis or {}).get("summary") if isinstance(analysis, Mapping) else {}
    summary = summary if isinstance(summary, Mapping) else {}
    cov = summary.get("availability_coverage") if isinstance(summary.get("availability_coverage"), Mapping) else {}
    excluded = cov.get("report_excluded_event_keys") if isinstance(cov.get("report_excluded_event_keys"), Mapping) else {}
    return {
        "policy": cov.get("policy"),
        "status": cov.get("status"),
        "official_report_status": cov.get("official_report_status"),
        "official_report_at": cov.get("official_report_at"),
        "report_events_total": cov.get("report_events_total"),
        "report_events_eligible": cov.get("report_events_eligible"),
        "event": match_key,
        "event_excluded_reason": excluded.get(match_key),
        "event_eligible": None if not cov else match_key not in excluded,
        "unknown_is_never_healthy": True,
    }


def build_relation_metadata(
    record: Mapping[str, Any],
    observation: Mapping[str, Any],
    *,
    analysis: Optional[Mapping[str, Any]] = None,
    source_kind: Optional[str] = None,
    source_index: Optional[int] = None,
) -> Dict[str, Any]:
    """Extract compact, verifiable evidence for one observation relation."""
    rec = dict(record or {})
    source_rows = rec.get("source_rows") if isinstance(rec.get("source_rows"), list) else []
    source_row_indexes = rec.get("source_row_indexes") if isinstance(rec.get("source_row_indexes"), list) else []
    provider_refs = []
    for row in source_rows[:10]:
        if not isinstance(row, Mapping):
            continue
        provider_refs.append({
            "row_index": row.get("row_index"),
            "provider_betoffer_id": row.get("provider_betoffer_id"),
            "provider_event_id": row.get("provider_event_id"),
            "provider_market_id": row.get("provider_market_id"),
            "provider_player_id": row.get("provider_player_id"),
            "provider_outcome_ids": row.get("provider_outcome_ids"),
            "source_format": row.get("source_format"),
            "captured_at": row.get("captured_at"),
        })
    identity_evidence = rec.get("identity_evidence") if isinstance(rec.get("identity_evidence"), Mapping) else {}
    offer_reference = {
        "canonical_offer_id": rec.get("canonical_offer_id"),
        "source_row_indexes": source_row_indexes,
        "source_rows_count": len(source_rows),
        "source_rows_sha256": sha256_text(canonical_json(source_rows)),
        "provider_refs": provider_refs,
        "bookmaker": rec.get("bookmaker"),
        "odds": rec.get("odds"),
        "line_label": rec.get("line_label"),
        "rules_signature": rec.get("rules_signature"),
        "duplicate_group_size": rec.get("duplicate_group_size"),
        "source_format": source_rows[0].get("source_format") if source_rows and isinstance(source_rows[0], Mapping) else None,
    }
    identity_availability = {
        "identity": {
            "status": rec.get("identity_status"),
            "reason": rec.get("identity_reason"),
            "player_id": rec.get("identity_player_id"),
            "team": rec.get("identity_player_team"),
            "evidence_source": identity_evidence.get("source"),
            "roster_snapshot_id": identity_evidence.get("roster_snapshot_id"),
            "evidence_sha256": sha256_text(canonical_json(identity_evidence)),
        },
        "availability": _availability_evidence(analysis, str(observation.get("match_key") or rec.get("match_key") or "")),
        "record_availability": {
            k: rec.get(k) for k in (
                "availability_status", "availability_reason", "availability_eligible",
                "availability_policy",
            ) if k in rec
        },
    }
    source_reference = {
        "kind": source_kind,
        "index": source_index,
        "record_sha256": sha256_text(canonical_json(rec)),
    }
    evidence = {
        "policy": OBSERVATION_LINEAGE_POLICY,
        "event": {
            "match_key": observation.get("match_key"),
            "start_time": rec.get("start_time"),
        },
        "player": {
            "player": observation.get("player"),
            "player_key": observation.get("player_key"),
            "team": rec.get("identity_player_team") or rec.get("team"),
        },
        "market": {
            "market": observation.get("market"),
            "side": observation.get("side"),
            "line": observation.get("line"),
            "market_line": observation.get("market_line"),
            "odds": observation.get("odds"),
            "bookmaker": observation.get("bookmaker"),
            "tier": observation.get("tier"),
        },
        "probabilities": {
            "raw_probability": observation.get("raw_probability"),
            "calibrated_probability": observation.get("calibrated_probability"),
            "reject_reason": observation.get("reject_reason"),
        },
        "clock": {
            "issued_at": observation.get("issued_at"),
            "model_fingerprint": observation.get("model_fingerprint"),
        },
    }
    return {
        "offer_reference": offer_reference,
        "identity_availability": identity_availability,
        "source_reference": source_reference,
        "evidence": evidence,
    }


def resolve_observation_lineage(
    conn: sqlite3.Connection,
    observation_id: str,
    *,
    include_source_rows: bool = True,
) -> Optional[Dict[str, Any]]:
    """Resolve an observation through its durable relation and immutable snapshots."""
    row = conn.execute(
        "SELECT * FROM prediction_observations WHERE id=?", (str(observation_id),)
    ).fetchone()
    if row is None:
        return None
    rec = _row_dict(row)
    payload = _parse_json(rec.get("payload_json"), {})
    digest = observation_sha256(rec, payload)
    base = {
        "observation_id": str(observation_id),
        "observation": {
            key: rec.get(key) for key in (
                "id", "issued_at", "match_key", "player", "player_key", "market",
                "side", "line", "market_line", "odds", "bookmaker", "tier",
                "raw_probability", "calibrated_probability", "reject_reason",
                "data_snapshot_id", "model_fingerprint", "experiment_id",
            )
        },
        "observation_sha256": digest,
    }
    if not _table_exists(conn, "observation_lineage"):
        return {**base, "status": "reconstruction_limited", "reason": "observation_lineage_table_missing", "checks": {}, "issues": []}
    relation_row = conn.execute(
        "SELECT * FROM observation_lineage WHERE observation_id=?", (str(observation_id),)
    ).fetchone()
    if relation_row is None:
        return {**base, "status": "reconstruction_limited", "reason": "observation_lineage_missing", "checks": {}, "issues": []}
    rel = _row_dict(relation_row)
    checks: Dict[str, bool] = {}
    issues: List[str] = []
    checks["observation_digest_match"] = str(rel.get("observation_sha256") or "") == digest
    if not checks["observation_digest_match"]:
        issues.append("observation_digest_mismatch")
    manifest = _snapshot_row(conn, rel.get("manifest_snapshot_id"))
    checks["manifest_snapshot_present"] = bool(manifest and manifest.get("kind") == "analysis_run_manifest")
    if not checks["manifest_snapshot_present"]:
        issues.append("manifest_snapshot_missing_or_invalid")
    picks = _snapshot_row(conn, rel.get("picks_snapshot_id"))
    checks["picks_snapshot_present"] = bool(picks and picks.get("kind") == "picks")
    if not checks["picks_snapshot_present"]:
        issues.append("picks_snapshot_missing_or_invalid")
    data_snap = _snapshot_row(conn, rec.get("data_snapshot_id"))
    checks["data_snapshot_present"] = data_snap is not None
    if not checks["data_snapshot_present"]:
        issues.append("data_snapshot_missing")
    refs = []
    if _table_exists(conn, "analysis_run_snapshot_refs"):
        refs = [
            _row_dict(r) for r in conn.execute(
                """SELECT role, snapshot_id, snapshot_kind, payload_sha256, captured_at
                   FROM analysis_run_snapshot_refs
                   WHERE execution_id=? AND manifest_snapshot_id=?
                   ORDER BY role, snapshot_id""",
                (rel.get("execution_id"), rel.get("manifest_snapshot_id")),
            ).fetchall()
        ]
    ref_ids = {int(r["snapshot_id"]) for r in refs}
    checks["manifest_ref_registered"] = int(rel.get("manifest_snapshot_id")) in ref_ids
    checks["picks_ref_registered"] = (
        rel.get("picks_snapshot_id") in (None, "")
        or int(rel.get("picks_snapshot_id")) in ref_ids
    )
    checks["data_ref_registered"] = (
        rec.get("data_snapshot_id") in (None, "")
        or int(rec.get("data_snapshot_id")) in ref_ids
    )
    if not checks["manifest_ref_registered"]:
        issues.append("manifest_snapshot_ref_missing")
    if not checks["picks_ref_registered"]:
        issues.append("picks_snapshot_ref_missing")
    if not checks["data_ref_registered"]:
        issues.append("data_snapshot_ref_missing")
    refs_sha_ok = True
    for ref in refs:
        snap = _snapshot_row(conn, ref.get("snapshot_id"))
        if snap is None or snap["payload_sha256"] != ref.get("payload_sha256"):
            refs_sha_ok = False
            issues.append(f"snapshot_ref_integrity:{ref.get('role')}:{ref.get('snapshot_id')}")
    checks["snapshot_refs_integrity"] = refs_sha_ok
    manifest_data = manifest.get("data") if isinstance(manifest, Mapping) and isinstance(manifest.get("data"), Mapping) else {}
    if not manifest_data:
        manifest_data = _parse_json(manifest.get("payload_json") if manifest else "", {})
    manifest_data = manifest_data if isinstance(manifest_data, dict) else {}
    obs_ids = manifest_data.get("observation_ids")
    policy = str(rel.get("policy") or "")
    checks["manifest_observation_set_verified"] = True
    if isinstance(obs_ids, list) and obs_ids:
        checks["manifest_observation_id_listed"] = str(observation_id) in {str(x) for x in obs_ids}
        checks["manifest_observation_ids_sha256_match"] = (
            str(manifest_data.get("observation_ids_sha256") or "")
            == sha256_text(canonical_json(sorted(str(x) for x in obs_ids)))
        )
        if not checks["manifest_observation_id_listed"]:
            issues.append("observation_not_listed_in_manifest")
    else:
        checks["manifest_observation_id_listed"] = (policy == OBSERVATION_BACKFILL_POLICY)
    source_ref = _parse_json(rel.get("source_reference_json"), {})
    source_record = None
    source_match = False
    if picks and isinstance(picks.get("data"), dict) and isinstance(source_ref, Mapping):
        kind = str(source_ref.get("kind") or "")
        index = source_ref.get("index")
        try:
            idx = int(index)
        except (TypeError, ValueError):
            idx = -1
        if kind in ("candidate_audit", "input_rejections", "tier_a", "tier_b", "tier_c") and idx >= 0:
            bucket = picks["data"].get(kind)
            if isinstance(bucket, list) and idx < len(bucket) and isinstance(bucket[idx], Mapping):
                source_record = dict(bucket[idx])
                source_match = sha256_text(canonical_json(source_record)) == str(source_ref.get("record_sha256") or "")
    checks["source_record_verified"] = bool(source_match)
    if not source_match:
        issues.append("source_record_missing_or_mismatch")
    checks["model_fingerprint_matches_manifest"] = (
        str(rec.get("model_fingerprint") or "") == str(manifest_data.get("model_fingerprint") or "")
    )
    if not checks["model_fingerprint_matches_manifest"]:
        issues.append("observation_fingerprint_manifest_mismatch")
    result_row = None
    try:
        result = conn.execute(
            "SELECT * FROM prediction_observation_results WHERE observation_id=?",
            (str(observation_id),),
        ).fetchone()
        result_row = _row_dict(result) if result is not None else None
    except sqlite3.Error:
        result_row = None
    complete = all(v for k, v in checks.items() if k != "manifest_observation_id_listed") and checks["manifest_observation_id_listed"]
    offer_ref = _parse_json(rel.get("offer_reference_json"), {})
    if source_record and isinstance(source_record.get("source_rows"), list):
        offer_ref = {**offer_ref, "source_rows_sha256_from_record": sha256_text(canonical_json(source_record.get("source_rows")))}
        if include_source_rows:
            offer_ref["source_rows"] = source_record.get("source_rows")
    status = "complete" if complete else ("broken_reference" if any(
        i.startswith(("manifest_snapshot", "picks_snapshot", "data_snapshot", "snapshot_ref_integrity"))
        for i in issues
    ) else "metadata_mismatch")
    return {
        **base,
        "status": status,
        "policy": policy,
        "execution_id": rel.get("execution_id"),
        "manifest_snapshot_id": rel.get("manifest_snapshot_id"),
        "picks_snapshot_id": rel.get("picks_snapshot_id"),
        "execution": {
            "run_id": manifest_data.get("run_id"),
            "manifest_created_at": manifest.get("created_at") if manifest else None,
            "analysis_time_utc": manifest_data.get("analysis_time_utc"),
            "issued_at": manifest_data.get("issued_at"),
            "model_version": manifest_data.get("model_version"),
            "policy": manifest_data.get("policy"),
            "model_fingerprint": manifest_data.get("model_fingerprint"),
            "config_sha256": manifest_data.get("config_sha256"),
            "trial_state": manifest_data.get("trial_state"),
            "input_snapshots": [
                {
                    k: s.get(k) for k in ("role", "snapshot_id", "snapshot_kind", "payload_sha256", "captured_at")
                } for s in (
                    manifest_data.get("input_snapshots")
                    if isinstance(manifest_data.get("input_snapshots"), list) else []
                ) if isinstance(s, Mapping)
            ],
            "snapshot_refs": refs,
        },
        "offer": offer_ref,
        "identity_availability": _parse_json(rel.get("identity_availability_json"), {}),
        "source_reference": source_ref,
        "result": result_row,
        "checks": checks,
        "issues": sorted(dict.fromkeys(issues)),
    }
