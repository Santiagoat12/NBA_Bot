"""Deterministic offline replay of a prospective/diagnostic analysis run.

Reads only immutable snapshots from an explicitly selected SQLite DB opened in
``mode=ro`` + ``query_only=ON``. No network, provider call, DB write, prediction
write or result write occurs. The replay reconstructs the exact market input
from ``colombia_input`` using the shared pure helper, executes the frozen engine
with the captured analysis context/policy state/time and compares semantic
outputs against the saved ``picks`` snapshot and persisted predictions.

Execution identity:
- New runs have an ``analysis_run_manifest`` snapshot pointing to every input
  snapshot (with payload SHA-256), the saved picks snapshot, analysis time,
  trial policy state and the frozen fingerprint/config identity.
- Legacy runs without a manifest snapshot are reported as
  ``not_reproducible`` with the exact missing inputs; inputs are never invented.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import sqlite3
import sys
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import config  # noqa: E402
from models.hybrid_engine import run_full_analysis  # noqa: E402
from models.trial_policy import apply_trial_policy  # noqa: E402
from storage.analysis_inputs import prepare_analysis_market_input  # noqa: E402
from storage.observation_lineage import (  # noqa: E402
    OBSERVATION_LINEAGE_POLICY,
    observation_sha256,
)
from storage.predictions import build_observations  # noqa: E402
from utils.model_identity import (  # noqa: E402
    effective_config_sha256,
    effective_config_values,
    model_fingerprint,
)
from utils.prop_pipeline import audit_prop_pipeline  # noqa: E402

REPLAY_POLICY = "deterministic_replay_v1"
DEFAULT_FLOAT_ABS_TOL = 1e-9
REQUIRED_INPUT_ROLES = (
    "colombia_market_input", "player_stats", "team_metrics", "player_std",
    "injuries", "b2b", "analysis_context",
)
OPTIONAL_INPUT_ROLES = ("colombia_raw_provider",)
META_KEYS = frozenset({
    "prediction_id", "issued_at", "elapsed_ms", "refresh_seconds",
    "run_id", "created_at", "_bucket",
})
SEMANTIC_GROUPS = {
    "identity": (
        "player", "canonical_player", "team", "player_id", "identity_status",
        "identity_reason", "identity_evidence", "source_refs", "canonical_offer_id",
    ),
    "market": (
        "match_key", "market", "market_code", "side", "line", "line_label",
        "bookmaker", "odds", "market_style", "devig_method", "rules_signature",
    ),
    "model_probabilities": (
        "market_probability", "model_probability", "raw_probability",
        "calibrated_probability", "p_market", "p_model", "p_push",
        "push_probability", "market_prob_pct", "est_prob_pct", "stats_prob_pct",
        "market_prob_pct", "ev_pct", "ev_shrunk_pct", "edge_pct", "edge_se_pct",
        "edge_p05_pct", "edge_p95_pct", "alpha_score",
    ),
    "projection_uncertainty": (
        "projection", "base_projection", "expected_minutes", "rate_per_min",
        "rate_per_36", "std", "std_n", "std_source", "total_adjustment_pct",
        "raw_adjustment_pct", "matchup_adj_pct", "injury_bump_pct",
    ),
    "decision": (
        "tier", "needs_review", "bettable", "signal_status", "evidence_status",
        "reason", "reject_reason", "unpaired_market", "observational",
        "payout", "warnings", "alpha_valid", "market_style",
    ),
}


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(path.resolve().as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _row_payload(row: Any) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(row["payload_json"])
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _get_snapshot(conn: sqlite3.Connection, snapshot_id: int) -> Optional[Dict[str, Any]]:
    row = conn.execute(
        "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
        (int(snapshot_id),),
    ).fetchone()
    if row is None:
        return None
    raw = row["payload_json"]
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        data = None
    return {
        "id": int(row["id"]),
        "kind": str(row["kind"]),
        "created_at": row["created_at"],
        "payload_json": raw,
        "data": data if isinstance(data, dict) else None,
        "payload_sha256": hashlib.sha256(str(raw).encode("utf-8")).hexdigest(),
    }


def _find_manifest_snapshot(
    conn: sqlite3.Connection,
    *,
    manifest_snapshot_id: Optional[int] = None,
    picks_snapshot_id: Optional[int] = None,
    prediction_id: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    if manifest_snapshot_id is not None:
        snap = _get_snapshot(conn, manifest_snapshot_id)
        if snap is None or snap["kind"] != "analysis_run_manifest" or not isinstance(snap["data"], dict):
            return None, "manifest_snapshot_missing_or_invalid"
        return snap, None
    if picks_snapshot_id is None and prediction_id:
        lineage = conn.execute(
            "SELECT snapshot_id, role FROM prediction_lineage WHERE prediction_id=?",
            (str(prediction_id),),
        ).fetchall()
        if not lineage:
            return None, "prediction_lineage_missing"
        # Try to find a manifest listing this prediction id.
        for row in conn.execute(
            "SELECT id, payload_json FROM snapshots WHERE kind='analysis_run_manifest' ORDER BY id DESC LIMIT 50"
        ).fetchall():
            try:
                payload = json.loads(row["payload_json"])
            except (TypeError, ValueError):
                continue
            if isinstance(payload, dict) and str(prediction_id) in {
                str(x) for x in (payload.get("prediction_ids") or [])
            }:
                snap = _get_snapshot(conn, int(row["id"]))
                if snap and isinstance(snap["data"], dict):
                    return snap, None
        return None, "manifest_not_found_for_prediction"
    if picks_snapshot_id is None:
        # Latest run manifest as deterministic default.
        row = conn.execute(
            "SELECT id FROM snapshots WHERE kind='analysis_run_manifest' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None, "manifest_snapshot_missing"
        snap = _get_snapshot(conn, int(row["id"]))
        return (snap, None) if snap and isinstance(snap["data"], dict) else (None, "manifest_snapshot_invalid")
    for row in conn.execute(
        "SELECT id, payload_json FROM snapshots WHERE kind='analysis_run_manifest' ORDER BY id DESC LIMIT 200"
    ).fetchall():
        try:
            payload = json.loads(row["payload_json"])
        except (TypeError, ValueError):
            continue
        if isinstance(payload, dict) and str(payload.get("picks_snapshot_id")) == str(picks_snapshot_id):
            snap = _get_snapshot(conn, int(row["id"]))
            if snap and isinstance(snap["data"], dict):
                return snap, None
    return None, "manifest_snapshot_missing"


def _legacy_inputs_from_picks(
    conn: sqlite3.Connection,
    picks_snapshot_id: int,
) -> Tuple[Optional[Dict[str, int]], List[str], Optional[Dict[str, Any]]]:
    picks = _get_snapshot(conn, picks_snapshot_id)
    if picks is None or picks["kind"] != "picks" or not isinstance(picks["data"], dict):
        return None, ["picks_snapshot_missing_or_invalid"], None
    created = _parse_ts(picks.get("created_at"))
    if created is None:
        return None, ["picks_snapshot_timestamp_invalid"], picks
    # Predictions emitted in the short window immediately before the picks
    # snapshot share the run's input lineage; if absent/ambiguous we do not guess.
    start = (created - timedelta(minutes=5)).isoformat()
    end = created.isoformat()
    rows = conn.execute(
        "SELECT prediction_id, issued_at, snapshot_id, role FROM prediction_lineage "
        "WHERE issued_at>=? AND issued_at<=? ORDER BY prediction_id, role",
        (start, end),
    ).fetchall()
    sets: Dict[Tuple[Tuple[str, str], ...], Dict[str, int]] = {}
    grouped: Dict[str, Dict[str, int]] = {}
    for row in rows:
        grouped.setdefault(str(row["prediction_id"]), {})[str(row["role"])] = int(row["snapshot_id"])
    for mapping in grouped.values():
        token = tuple(sorted((role, str(sid)) for role, sid in mapping.items()))
        sets.setdefault(token, mapping)
    missing: List[str] = ["analysis_run_manifest_snapshot"]
    if len(sets) == 1:
        input_map = next(iter(sets.values()))
    elif len(sets) > 1:
        missing.append("ambiguous_input_snapshot_lineage")
        input_map = None
    else:
        missing.append("input_snapshot_lineage_missing")
        input_map = None
    return input_map, missing, picks


def _close_num(a: Any, b: Any, abs_tol: float, rel_tol: float) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return a == b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        if not (math.isfinite(float(a)) and math.isfinite(float(b))):
            return str(a) == str(b)
        diff = abs(float(a) - float(b))
        return diff <= abs_tol + rel_tol * max(abs(float(a)), abs(float(b)))
    return a == b


def _diff_values(
    left: Any,
    right: Any,
    path: str,
    diffs: List[Dict[str, Any]],
    *,
    abs_tol: float,
    rel_tol: float,
    ignore_keys: Sequence[str] = (),
) -> float:
    """Recursively compare semantic values; return max numeric abs diff seen."""
    max_diff = 0.0
    if isinstance(left, Mapping) and isinstance(right, Mapping):
        left_keys = {k for k in left if k not in META_KEYS and k not in ignore_keys}
        right_keys = {k for k in right if k not in META_KEYS and k not in ignore_keys}
        for key in sorted(left_keys - right_keys):
            diffs.append({"path": f"{path}.{key}", "kind": "missing_in_replay", "saved": left.get(key)})
        for key in sorted(right_keys - left_keys):
            diffs.append({"path": f"{path}.{key}", "kind": "extra_in_replay", "replay": right.get(key)})
        for key in sorted(left_keys & right_keys):
            value_diff = _diff_values(
                left.get(key), right.get(key), f"{path}.{key}", diffs,
                abs_tol=abs_tol, rel_tol=rel_tol, ignore_keys=ignore_keys,
            )
            max_diff = max(max_diff, value_diff)
        return max_diff
    if isinstance(left, (list, tuple)) and isinstance(right, (list, tuple)):
        if len(left) != len(right):
            diffs.append({
                "path": path, "kind": "list_length_mismatch",
                "saved": len(left), "replay": len(right),
            })
        for idx, (lv, rv) in enumerate(zip(left, right)):
            value_diff = _diff_values(
                lv, rv, f"{path}[{idx}]", diffs,
                abs_tol=abs_tol, rel_tol=rel_tol, ignore_keys=ignore_keys,
            )
            max_diff = max(max_diff, value_diff)
        return max_diff
    if isinstance(left, (int, float)) and not isinstance(left, bool) and isinstance(right, (int, float)) and not isinstance(right, bool):
        if not (math.isfinite(float(left)) and math.isfinite(float(right))):
            if str(left) != str(right):
                diffs.append({"path": path, "kind": "value_mismatch", "saved": left, "replay": right})
            return max_diff
        diff = abs(float(left) - float(right))
        max_diff = max(max_diff, diff)
        if not _close_num(left, right, abs_tol, rel_tol):
            diffs.append({
                "path": path, "kind": "numeric_tolerance_exceeded",
                "saved": left, "replay": right, "abs_diff": diff,
            })
        return max_diff
    if left != right:
        diffs.append({"path": path, "kind": "value_mismatch", "saved": left, "replay": right})
    return max_diff


def _semantic_group(path: str) -> str:
    leaf = path.rsplit(".", 1)[-1].split("[", 1)[0]
    for group, keys in SEMANTIC_GROUPS.items():
        if leaf in keys:
            return group
    return "other"


def _pick_key(record: Mapping[str, Any]) -> Tuple[Any, ...]:
    line = record.get("line")
    try:
        line_val = round(float(line), 6) if line is not None else None
    except (TypeError, ValueError):
        line_val = line
    return (
        str(record.get("match_key") or ""),
        str(record.get("canonical_player") or record.get("player") or ""),
        str(record.get("market_code") or record.get("market") or ""),
        str(record.get("side") or ""),
        line_val,
        str(record.get("bookmaker") or ""),
    )


def _candidate_key(record: Mapping[str, Any]) -> Tuple[Any, ...]:
    return _pick_key(record)


def _collect_picks(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    out = []
    for bucket in ("tier_a", "tier_b", "tier_c"):
        for pick in payload.get(bucket) or []:
            if isinstance(pick, dict):
                item = dict(pick)
                item["_bucket"] = bucket
                out.append(item)
    return out


def _collect_candidates(payload: Mapping[str, Any]) -> List[Dict[str, Any]]:
    return [dict(c) for c in (payload.get("candidate_audit") or []) if isinstance(c, dict)]


def _index_by_key(records: Sequence[Mapping[str, Any]], key_fn) -> Tuple[Dict[Tuple[Any, ...], List[Mapping[str, Any]]], List[Tuple[Tuple[Any, ...], ...]]]:
    index: Dict[Tuple[Any, ...], List[Mapping[str, Any]]] = {}
    for record in records:
        index.setdefault(key_fn(record), []).append(record)
    return index, list(index.keys())


def _compare_records(
    saved: Sequence[Mapping[str, Any]],
    replay: Sequence[Mapping[str, Any]],
    *,
    label: str,
    key_fn,
    abs_tol: float,
    rel_tol: float,
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], float]:
    saved_index, saved_keys = _index_by_key(saved, key_fn)
    replay_index, replay_keys = _index_by_key(replay, key_fn)
    saved_only = [k for k in saved_keys if k not in replay_index]
    replay_only = [k for k in replay_keys if k not in saved_index]
    diffs: List[Dict[str, Any]] = []
    max_diff = 0.0
    matched = 0
    duplicate_key_diffs: List[str] = []
    for key in sorted(set(saved_keys) & set(replay_keys), key=str):
        slist = saved_index[key]
        rlist = replay_index[key]
        if len(slist) != len(rlist):
            duplicate_key_diffs.append(str(key))
        for sitem, ritem in zip(sorted(slist, key=lambda x: json.dumps(x, sort_keys=True, default=str)),
                                sorted(rlist, key=lambda x: json.dumps(x, sort_keys=True, default=str))):
            matched += 1
            max_diff = max(max_diff, _diff_values(sitem, ritem, label, diffs, abs_tol=abs_tol, rel_tol=rel_tol))
    for key in saved_only:
        diffs.append({"path": label, "kind": "missing_in_replay", "key": list(key), "saved_count": len(saved_index[key])})
    for key in replay_only:
        diffs.append({"path": label, "kind": "extra_in_replay", "key": list(key), "replay_count": len(replay_index[key])})
    group_counts = Counter(_semantic_group(d.get("path", "")) for d in diffs)
    summary = {
        "saved_count": len(saved),
        "replay_count": len(replay),
        "matched": matched,
        "saved_only_keys": len(saved_only),
        "replay_only_keys": len(replay_only),
        "duplicate_key_mismatches": duplicate_key_diffs,
        "differences_count": len(diffs),
        "difference_groups": dict(sorted(group_counts.items())),
        "max_abs_numeric_diff": max_diff,
    }
    return summary, diffs, max_diff


def _compare_reason_counts(
    saved_candidates: Sequence[Mapping[str, Any]],
    replay_candidates: Sequence[Mapping[str, Any]],
) -> Dict[str, Any]:
    def reasons(records):
        return Counter(str(r.get("reason") or r.get("reject_reason") or "observational") for r in records)
    saved = reasons(saved_candidates)
    replay = reasons(replay_candidates)
    keys = sorted(set(saved) | set(replay))
    return {
        "saved": dict(sorted(saved.items())),
        "replay": dict(sorted(replay.items())),
        "match": saved == replay,
        "differences": {
            k: {"saved": saved.get(k, 0), "replay": replay.get(k, 0)}
            for k in keys if saved.get(k, 0) != replay.get(k, 0)
        },
    }


def _compare_props_funnel(saved_summary: Mapping[str, Any], prop_audit: Mapping[str, Any]) -> Dict[str, Any]:
    saved = saved_summary.get("props_funnel") if isinstance(saved_summary.get("props_funnel"), Mapping) else {}
    replay_view = {
        "counts": prop_audit.get("counts"),
        "exclusions": prop_audit.get("exclusions"),
        "identity": prop_audit.get("identity"),
        "dedupe": {k: v for k, v in (prop_audit.get("dedupe") or {}).items() if k != "groups"},
        "units": prop_audit.get("units"),
        "m0": {k: v for k, v in (prop_audit.get("m0") or {}).items() if k != "sample_contracts"},
        "m0_sample_contracts": (prop_audit.get("m0") or {}).get("sample_contracts") or [],
    }
    diffs: List[Dict[str, Any]] = []
    max_diff = 0.0
    for key, replay_value in replay_view.items():
        saved_value = saved.get(key)
        if saved_value is None:
            diffs.append({"path": f"props_funnel.{key}", "kind": "missing_in_saved_picks", "replay": replay_value})
            continue
        max_diff = max(max_diff, _diff_values(
            saved_value, replay_value, f"props_funnel.{key}", diffs,
            abs_tol=1e-9, rel_tol=0.0,
        ))
    return {
        "compared_fields": sorted(replay_view),
        "differences": diffs,
        "differences_count": len(diffs),
        "max_abs_numeric_diff": max_diff,
        "saved_m0_summary": saved.get("m0"),
        "replay_m0_summary": replay_view["m0"],
        "saved_counts": saved.get("counts"),
        "replay_counts": replay_view["counts"],
        "saved_units_coverage_primary": ((saved.get("units") or {}).get("coverage") or {}).get("unique_offer_valid_pair"),
        "replay_units_coverage_primary": (
            ((replay_view.get("units") or {}).get("coverage") or {}).get("unique_offer_valid_pair")
        ),
    }


def _compare_predictions_db(
    conn: sqlite3.Connection,
    manifest: Mapping[str, Any],
    replay_payload: Mapping[str, Any],
    *,
    abs_tol: float,
    rel_tol: float,
) -> Dict[str, Any]:
    ids = [str(x) for x in (manifest.get("prediction_ids") or [])]
    replay_by_key = {_pick_key(p): p for p in _collect_picks(replay_payload)}
    diffs: List[Dict[str, Any]] = []
    max_diff = 0.0
    checked = 0
    missing = []
    for ident in ids:
        row = conn.execute("SELECT * FROM predictions WHERE id=?", (ident,)).fetchone()
        if row is None:
            missing.append(ident)
            continue
        payload = _row_json(row["payload_json"])
        key = _pick_key(payload)
        replay_pick = replay_by_key.get(key)
        if replay_pick is None:
            diffs.append({"path": f"prediction[{ident}]", "kind": "missing_in_replay", "key": list(key)})
            continue
        checked += 1
        db_projection = {
            "match_key": row["match_key"], "player_key": row["player_key"],
            "market": row["market"], "side": row["side"], "line": row["line"],
            "bookmaker": row["bookmaker"], "odds": row["odds"], "p_model": row["p_model"],
            "p_market": row["p_market"], "p_push": row["p_push"], "eligible": row["eligible"],
            "experiment_id": row["experiment_id"],
        }
        replay_projection = {
            "match_key": replay_pick.get("match_key"),
            "player_key": replay_pick.get("player_identity_key") or _normalize_key(
                replay_pick.get("canonical_player") or replay_pick.get("player")
            ),
            "market": replay_pick.get("market_code"),
            "side": replay_pick.get("side"),
            "line": replay_pick.get("line"),
            "bookmaker": replay_pick.get("bookmaker"),
            "odds": replay_pick.get("odds"),
            "p_model": replay_pick.get("model_probability"),
            "p_market": replay_pick.get("market_probability"),
            "p_push": replay_pick.get("push_probability"),
            "eligible": int(
                not replay_pick.get("needs_review")
                and replay_pick.get("market_style", "two_way") == "two_way"
            ),
            "experiment_id": (manifest.get("trial_state") or {}).get("experiment_id"),
        }
        max_diff = max(max_diff, _diff_values(
            db_projection, replay_projection, f"prediction[{ident}]", diffs,
            abs_tol=abs_tol, rel_tol=rel_tol,
        ))
        max_diff = max(max_diff, _diff_values(
            payload, replay_pick, f"prediction_payload[{ident}]", diffs,
            abs_tol=abs_tol, rel_tol=rel_tol,
            ignore_keys=(
                "model_version", "model_fingerprint", "data_snapshot_id",
                "experiment_id", "issued_at",
            ),
        ))
    return {
        "requested_prediction_ids": len(ids),
        "checked": checked,
        "missing_rows": len(missing),
        "differences_count": len(diffs),
        "max_abs_numeric_diff": max_diff,
        "differences": diffs[:50],
    }


def _normalize_key(value: Any) -> str:
    from utils.player_aliases import canonical_player
    from utils.teams import normalize_name
    return normalize_name(canonical_player(str(value or "")))


def _row_json(raw: Any) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _compare_observations_db(
    conn: sqlite3.Connection,
    manifest: Mapping[str, Any],
    replay_payload: Mapping[str, Any],
    manifest_snapshot_id: Optional[int],
    *,
    abs_tol: float,
    rel_tol: float,
) -> Dict[str, Any]:
    """Replay accepted/rejected observations and verify immutable relation links."""
    ids = [str(x) for x in (manifest.get("observation_ids") or [])]
    if not ids:
        return {
            "status": "not_recorded_in_manifest",
            "compared": False,
            "differences": [],
            "differences_count": 0,
            "max_abs_numeric_diff": 0.0,
            "lineage_ok": None,
        }
    issues: List[str] = []
    issued_text = str(manifest.get("issued_at") or "")
    issued_dt = _parse_ts(issued_text)
    fingerprint = str(manifest.get("model_fingerprint") or "")
    data_snapshot_id = manifest.get("observation_data_snapshot_id")
    experiment_id = manifest.get("observation_experiment_id")
    if issued_dt is None:
        issues.append("manifest_issued_at_missing_or_invalid")
    if data_snapshot_id in (None, ""):
        issues.append("manifest_observation_data_snapshot_id_missing")
    saved_rows: Dict[str, Dict[str, Any]] = {}
    for start in range(0, len(ids), 400):
        chunk = ids[start:start + 400]
        placeholders = ",".join("?" for _ in chunk)
        for row in conn.execute(
            f"SELECT * FROM prediction_observations WHERE id IN ({placeholders})", chunk
        ).fetchall():
            saved_rows[str(row["id"])] = dict(row)
    missing_rows = sorted(set(ids) - set(saved_rows))
    replay_obs = []
    if issued_dt is not None and data_snapshot_id not in (None, "") and fingerprint:
        replay_obs = build_observations(
            replay_payload, issued_dt, fingerprint, data_snapshot_id,
            experiment_id=experiment_id, include_relation_meta=False,
        )
    replay_by_id = {str(o["id"]): o for o in replay_obs}
    diffs: List[Dict[str, Any]] = []
    max_diff = 0.0
    checked = 0
    numeric_fields = ("line", "market_line", "odds", "raw_probability", "calibrated_probability")
    exact_fields = (
        "issued_at", "match_key", "player", "player_key", "market", "side",
        "bookmaker", "tier", "reject_reason", "data_snapshot_id",
        "model_fingerprint", "experiment_id",
    )
    saved_only = sorted(set(saved_rows) - set(replay_by_id))
    replay_only = sorted(set(replay_by_id) - set(saved_rows))
    for ident in sorted(set(saved_rows) & set(replay_by_id)):
        saved = saved_rows[ident]
        replay = replay_by_id[ident]
        checked += 1
        for field in exact_fields:
            if saved.get(field) != replay.get(field):
                diffs.append({
                    "path": f"observation[{ident}].{field}", "kind": "value_mismatch",
                    "saved": saved.get(field), "replay": replay.get(field),
                })
        for field in numeric_fields:
            sv, rv = saved.get(field), replay.get(field)
            if sv is None and rv is None:
                continue
            try:
                sf, rf = float(sv), float(rv)
                delta = abs(sf - rf)
            except (TypeError, ValueError):
                diffs.append({
                    "path": f"observation[{ident}].{field}", "kind": "value_mismatch",
                    "saved": sv, "replay": rv,
                })
                continue
            max_diff = max(max_diff, delta)
            limit = max(float(abs_tol), float(rel_tol) * max(abs(sf), abs(rf)))
            if delta > limit:
                diffs.append({
                    "path": f"observation[{ident}].{field}", "kind": "numeric_mismatch",
                    "saved": sf, "replay": rf, "difference": delta, "tolerance": limit,
                })
    for ident in saved_only:
        diffs.append({"path": f"observation[{ident}]", "kind": "missing_in_replay", "id": ident})
    for ident in replay_only:
        diffs.append({"path": f"observation[{ident}]", "kind": "extra_in_replay", "id": ident})
    # Durable observation lineage relation must exist for every emitted observation.
    relation_rows: Dict[str, Dict[str, Any]] = {}
    lineage_ok = True
    missing_lineage: List[str] = []
    policy_mismatch: List[str] = []
    manifest_mismatch: List[str] = []
    digest_mismatch: List[str] = []
    if manifest.get("observation_lineage_policy") or manifest.get("observation_ids"):
        for start in range(0, len(ids), 400):
            chunk = ids[start:start + 400]
            placeholders = ",".join("?" for _ in chunk)
            for row in conn.execute(
                f"SELECT * FROM observation_lineage WHERE observation_id IN ({placeholders})", chunk
            ).fetchall():
                relation_rows[str(row["observation_id"])] = dict(row)
        expected_policy = str(manifest.get("observation_lineage_policy") or OBSERVATION_LINEAGE_POLICY)
        for ident in ids:
            rel = relation_rows.get(ident)
            if rel is None:
                missing_lineage.append(ident)
                continue
            if str(rel.get("policy") or "") != expected_policy:
                policy_mismatch.append(ident)
            if manifest_snapshot_id is not None and int(rel.get("manifest_snapshot_id") or -1) != int(manifest_snapshot_id):
                manifest_mismatch.append(ident)
            saved = saved_rows.get(ident)
            if saved is not None:
                payload = _row_json(saved.get("payload_json"))
                if str(rel.get("observation_sha256") or "") != observation_sha256(saved, payload):
                    digest_mismatch.append(ident)
        lineage_ok = not (missing_lineage or policy_mismatch or manifest_mismatch or digest_mismatch)
    saved_reasons = Counter(str(r.get("reject_reason") or "observational") for r in saved_rows.values())
    replay_reasons = Counter(str(o.get("reject_reason") or "observational") for o in replay_obs)
    reason_keys = sorted(set(saved_reasons) | set(replay_reasons))
    reason_differences = {
        k: {"saved": saved_reasons.get(k, 0), "replay": replay_reasons.get(k, 0)}
        for k in reason_keys if saved_reasons.get(k, 0) != replay_reasons.get(k, 0)
    }
    status = "matched"
    if issues or missing_rows or diffs or reason_differences or not lineage_ok:
        status = "divergent"
    return {
        "status": status,
        "compared": True,
        "manifest_observation_count": len(ids),
        "saved_rows_count": len(saved_rows),
        "replay_rows_count": len(replay_obs),
        "checked": checked,
        "matched": checked if not diffs else max(0, checked - len({
            str(d.get("path") or "").split("]", 1)[0] for d in diffs if ".observation[" in str(d.get("path") or "")
        })),
        "missing_db_rows": len(missing_rows),
        "missing_db_row_ids": missing_rows[:20],
        "missing_in_replay": len(saved_only),
        "extra_in_replay": len(replay_only),
        "populations_saved": dict(sorted(saved_reasons.items())),
        "populations_replay": dict(sorted(replay_reasons.items())),
        "reason_counts_match": not reason_differences,
        "reason_count_differences": reason_differences,
        "differences_count": len(diffs) + len(issues) + len(reason_differences),
        "differences": diffs[:50],
        "issues": issues,
        "max_abs_numeric_diff": max_diff,
        "tolerance": {"abs": float(abs_tol), "rel": float(rel_tol)},
        "lineage_policy": manifest.get("observation_lineage_policy") or OBSERVATION_LINEAGE_POLICY,
        "lineage_ok": lineage_ok,
        "lineage_linked": len(relation_rows),
        "lineage_missing": len(missing_lineage),
        "lineage_missing_ids": missing_lineage[:20],
        "lineage_policy_mismatch": len(policy_mismatch),
        "lineage_manifest_mismatch": len(manifest_mismatch),
        "lineage_digest_mismatch": len(digest_mismatch),
    }


def replay_run(
    db_path: str | Path,
    *,
    manifest_snapshot_id: Optional[int] = None,
    picks_snapshot_id: Optional[int] = None,
    prediction_id: Optional[str] = None,
    manifest_file: Optional[str | Path] = None,
    abs_tol: float = DEFAULT_FLOAT_ABS_TOL,
    rel_tol: float = 0.0,
) -> Dict[str, Any]:
    """Reconstruct and compare a run using only read-only immutable snapshots."""
    path = Path(db_path).resolve()
    current_fp = model_fingerprint()
    current_config_values = effective_config_values()
    current_config_sha = effective_config_sha256()
    result: Dict[str, Any] = {
        "tool": "tools/replay_analysis.py",
        "policy": REPLAY_POLICY,
        "db_path": str(path),
        "read_only": True,
        "db_written": False,
        "network_used": False,
        "status": "not_reproducible",
        "reproducible": False,
        "manifest_status": "missing",
        "missing_inputs": [],
        "reasons": [],
        "current_fingerprint": current_fp,
        "current_version": config.VERSION,
        "current_policy": config.MODEL_POLICY,
        "current_config_sha256": current_config_sha,
        "tolerance": {"float_abs_tol": float(abs_tol), "float_rel_tol": float(rel_tol)},
        "ignored_metadata_fields": sorted(META_KEYS),
        "semantic_field_groups": {k: list(v) for k, v in SEMANTIC_GROUPS.items()},
        "inputs": {},
        "run": {},
        "comparison": {},
    }
    if not path.is_file():
        result["reasons"].append("database_missing")
        return result
    conn = _open_readonly(path)
    try:
        manifest: Optional[Dict[str, Any]] = None
        manifest_source = None
        missing: List[str] = []
        legacy_picks_payload: Optional[Dict[str, Any]] = None
        input_map: Optional[Dict[str, int]] = None
        if manifest_file:
            try:
                loaded = json.loads(Path(manifest_file).read_text(encoding="utf-8"))
                manifest = loaded if isinstance(loaded, dict) else None
                manifest_source = "file"
            except (OSError, ValueError):
                manifest = None
                missing.append("manifest_file_invalid")
        else:
            manifest_snap, manifest_err = _find_manifest_snapshot(
                conn,
                manifest_snapshot_id=manifest_snapshot_id,
                picks_snapshot_id=picks_snapshot_id,
                prediction_id=prediction_id,
            )
            if manifest_snap is not None:
                manifest = manifest_snap["data"]
                manifest_source = f"snapshot:{manifest_snap['id']}"
                result["run"]["manifest_snapshot_id"] = manifest_snap["id"]
                result["run"]["manifest_snapshot_created_at"] = manifest_snap["created_at"]
                result["run"]["manifest_snapshot_payload_sha256"] = manifest_snap["payload_sha256"]
            else:
                if manifest_err:
                    missing.append(manifest_err)
        if manifest is None:
            result["manifest_status"] = "missing"
            # Legacy fallback: locate immutable input lineage from picks snapshot.
            target_picks = picks_snapshot_id
            if target_picks is None and prediction_id:
                row = conn.execute("SELECT snapshot_id, role FROM prediction_lineage WHERE prediction_id=? AND role='analysis_context'", (str(prediction_id),)).fetchone()
                if row is not None:
                    # Find picks snapshot shortly after prediction line context by timestamp.
                    p_row = conn.execute("SELECT issued_at FROM predictions WHERE id=?", (str(prediction_id),)).fetchone()
                    issued = _parse_ts(p_row["issued_at"]) if p_row else None
                    if issued is not None:
                        cand = conn.execute(
                            "SELECT id FROM snapshots WHERE kind='picks' AND created_at>=? AND created_at<=? ORDER BY id LIMIT 1",
                            (issued.isoformat(), (issued + timedelta(minutes=5)).isoformat()),
                        ).fetchone()
                        if cand is not None:
                            target_picks = int(cand["id"])
            if target_picks is not None:
                result["run"]["picks_snapshot_id"] = int(target_picks)
                input_map, legacy_missing, legacy_picks_payload = _legacy_inputs_from_picks(conn, int(target_picks))
                missing.extend(legacy_missing)
                if input_map:
                    result["run"]["source"] = "legacy_lineage_fallback"
                    result["run"]["input_snapshot_ids"] = {k: int(v) for k, v in sorted(input_map.items())}
                    # Strictly incomplete for replay: trial policy state and analysis
                    # time were not captured as inputs in legacy runs.
                    ctx = None
                    if input_map.get("analysis_context"):
                        snap_ctx = _get_snapshot(conn, int(input_map["analysis_context"]))
                        ctx = snap_ctx.get("data") if snap_ctx else None
                    if not isinstance(ctx, dict) or "trial_state" not in ctx:
                        missing.append("trial_state_not_captured_in_analysis_context_snapshot")
                    if not isinstance(ctx, dict) or "analysis_time_utc" not in ctx:
                        missing.append("analysis_time_not_captured_in_analysis_context_snapshot")
            else:
                missing.append("run_identifier_not_found")
            result["missing_inputs"] = sorted(dict.fromkeys(missing))
            result["reasons"] = ["inputs_insufficient_for_deterministic_replay"]
            result["notes"] = [
                "No input manifest snapshot exists for this historical run; the tool does not fabricate missing trial policy/time inputs.",
                "Model-layer snapshots may still be inspectable with legacy lineage but full policy/decision replay is not declared reproducible.",
            ]
            return result

        # Manifest present: validate manifest + immutable snapshots + effective identity.
        result["manifest_status"] = "complete"
        manifest = dict(manifest)
        manifest_picks_id = manifest.get("picks_snapshot_id")
        manifest_inputs = manifest.get("input_snapshots")
        manifest_trial = manifest.get("trial_state")
        manifest_analysis_time = manifest.get("analysis_time_utc")
        manifest_analysis_scope = manifest.get("analysis_scope")
        manifest_fp = manifest.get("model_fingerprint")
        manifest_cfg_sha = manifest.get("config_sha256")
        manifest_cfg_values = manifest.get("config_values")
        if manifest.get("observation_ids"):
            if not manifest.get("issued_at"):
                missing.append("manifest_issued_at_missing")
            if manifest.get("observation_data_snapshot_id") in (None, ""):
                missing.append("manifest_observation_data_snapshot_id_missing")
        if not isinstance(manifest_inputs, list) or not manifest_inputs:
            missing.append("manifest_input_snapshots_missing")
        if manifest_picks_id is None:
            missing.append("manifest_picks_snapshot_id_missing")
        if not manifest_analysis_time:
            missing.append("manifest_analysis_time_missing")
        if not isinstance(manifest_trial, Mapping):
            missing.append("manifest_trial_state_missing")
        if not manifest_fp:
            missing.append("manifest_fingerprint_missing")
        if not manifest_cfg_sha:
            missing.append("manifest_config_sha256_missing")
        if missing:
            result["manifest_status"] = "incomplete"
            result["missing_inputs"] = sorted(dict.fromkeys(missing))
            result["reasons"] = ["input_manifest_incomplete"]
            return result

        # Effective code/config identity must match frozen run identity.
        if str(manifest_fp) != current_fp:
            result["reasons"].append("fingerprint_mismatch")
            result["fingerprint"] = {"expected": manifest_fp, "current": current_fp, "compatible": False}
        else:
            result["fingerprint"] = {"expected": manifest_fp, "current": current_fp, "compatible": True}
        if str(manifest_cfg_sha) != current_config_sha:
            result["reasons"].append("config_identity_mismatch")
            result["config_identity"] = {
                "expected_sha256": manifest_cfg_sha,
                "current_sha256": current_config_sha,
                "changed_keys": sorted(
                    k for k in set(current_config_values) | set(manifest_cfg_values or {})
                    if (manifest_cfg_values or {}).get(k) != current_config_values.get(k)
                ),
            }
        else:
            result["config_identity"] = {
                "expected_sha256": manifest_cfg_sha, "current_sha256": current_config_sha, "compatible": True,
            }
        if str(manifest.get("model_version") or config.VERSION) != str(config.VERSION):
            result["reasons"].append("version_mismatch")
        if str(manifest.get("policy") or config.MODEL_POLICY) != str(config.MODEL_POLICY):
            result["reasons"].append("policy_mismatch")

        input_map = {}
        input_details: Dict[str, Any] = {}
        for item in manifest_inputs:
            if not isinstance(item, Mapping):
                continue
            role = str(item.get("role") or "")
            sid = item.get("snapshot_id")
            if not role or sid is None:
                continue
            input_map[role] = int(sid)
        missing_roles = [r for r in REQUIRED_INPUT_ROLES if r not in input_map]
        if missing_roles:
            missing.append("manifest_missing_required_roles:" + ",".join(missing_roles))
        snapshot_errors: List[str] = []
        snapshots: Dict[str, Dict[str, Any]] = {}
        for role, sid in sorted(input_map.items()):
            snap = _get_snapshot(conn, sid)
            if snap is None:
                snapshot_errors.append(f"snapshot_missing:{role}:{sid}")
                continue
            snapshots[role] = snap
            expected_sha = None
            for item in manifest_inputs:
                if isinstance(item, Mapping) and str(item.get("role")) == role:
                    expected_sha = item.get("payload_sha256")
                    break
            sha_ok = (not expected_sha) or (str(expected_sha) == snap["payload_sha256"])
            input_details[role] = {
                "snapshot_id": snap["id"],
                "snapshot_kind": snap["kind"],
                "created_at": snap["created_at"],
                "payload_sha256": snap["payload_sha256"],
                "payload_sha256_matches_manifest": bool(sha_ok),
                "data_valid": isinstance(snap["data"], dict),
            }
            if not sha_ok:
                snapshot_errors.append(f"snapshot_payload_sha256_mismatch:{role}:{sid}")
            if not isinstance(snap["data"], dict):
                snapshot_errors.append(f"snapshot_payload_invalid:{role}:{sid}")
        result["inputs"] = input_details
        result["run"].update({
            "source": manifest_source or "query",
            "run_id": manifest.get("run_id"),
            "picks_snapshot_id": int(manifest_picks_id),
            "input_snapshot_ids": {k: int(v) for k, v in sorted(input_map.items())},
            "analysis_scope": manifest_analysis_scope,
            "timestamp_relation": "all input snapshots captured before issue/picks; read-only lookup",
        })
        if snapshot_errors:
            missing.extend(snapshot_errors)
        picks_snap = _get_snapshot(conn, int(manifest_picks_id)) if manifest_picks_id is not None else None
        if picks_snap is None or picks_snap["kind"] != "picks" or not isinstance(picks_snap["data"], dict):
            missing.append("picks_snapshot_missing_or_invalid")
        context_snap = snapshots.get("analysis_context")
        context = context_snap.get("data") if context_snap else None
        if not isinstance(context, dict):
            missing.append("analysis_context_payload_invalid")
        else:
            for key in ("bankroll_cop", "risk_context", "model_registry", "trial_state", "analysis_time_utc"):
                if key not in context:
                    missing.append(f"analysis_context_missing:{key}")
            if str(context.get("analysis_time_utc")) != str(manifest_analysis_time):
                result["reasons"].append("manifest_analysis_time_mismatch")
            if not isinstance(context.get("trial_state"), Mapping):
                missing.append("analysis_context_trial_state_invalid")
            elif isinstance(manifest_trial, Mapping):
                if str((context.get("trial_state") or {}).get("state")) != str(manifest_trial.get("state")):
                    result["reasons"].append("manifest_trial_state_mismatch")
            if context.get("model_fingerprint") and str(context.get("model_fingerprint")) != str(manifest_fp):
                result["reasons"].append("context_fingerprint_mismatch")
            if manifest_analysis_scope is not None:
                context_scope = context.get("analysis_scope")
                if not isinstance(context_scope, Mapping):
                    missing.append("analysis_context_missing:analysis_scope")
                elif isinstance(manifest_analysis_scope, Mapping) and any(
                    str((context_scope or {}).get(k)) != str((manifest_analysis_scope or {}).get(k))
                    for k in ("target_date", "start_utc", "end_utc")
                ):
                    result["reasons"].append("manifest_analysis_scope_mismatch")
        if missing:
            result["manifest_status"] = "incomplete"
            result["missing_inputs"] = sorted(dict.fromkeys(missing))
            result["reasons"] = sorted(dict.fromkeys(result["reasons"] + ["input_manifest_incomplete"]))
            return result
        if result["reasons"]:
            result["reasons"] = sorted(dict.fromkeys(result["reasons"]))
            result["notes"] = [
                "Replay refused for different code/config/version/policy identity; no fabricated comparison is reported."
            ]
            return result

        # Execute deterministic replay from immutable snapshots only.
        context_snap = snapshots["analysis_context"]
        context = context_snap["data"]
        analysis_time = _parse_ts(context.get("analysis_time_utc"))
        emission_at = _parse_ts(context.get("emission_at_utc")) or analysis_time
        if analysis_time is None:
            result["missing_inputs"] = ["analysis_time_utc_invalid"]
            result["reasons"] = ["input_manifest_incomplete"]
            return result
        colombia_input = snapshots["colombia_market_input"]["data"]
        player_stats = snapshots["player_stats"]["data"]
        team_metrics = snapshots["team_metrics"]["data"]
        player_std = snapshots["player_std"]["data"]
        injuries = snapshots["injuries"]["data"]
        b2b = snapshots["b2b"]["data"]
        raw_provider = snapshots.get("colombia_raw_provider", {}).get("data")
        market_input, input_rejections, dedupe = prepare_analysis_market_input(colombia_input)
        replay_analysis = run_full_analysis(
            colombia_data=market_input,
            player_stats=player_stats,
            team_metrics=team_metrics,
            injuries=injuries,
            b2b_info=b2b,
            bankroll_cop=float(context.get("bankroll_cop") or 0.0),
            player_std=player_std,
            model_registry=context.get("model_registry"),
            risk_context=context.get("risk_context"),
            analysis_time=analysis_time,
        )
        replay_analysis = apply_trial_policy(replay_analysis, context.get("trial_state") or {})
        replay_analysis["input_rejections"] = input_rejections
        replay_analysis["summary"]["model_fingerprint"] = current_fp

        # Recompute the pure M0/dedupe audit from frozen raw/input snapshots.
        roster_meta = {
            "snapshot_id": snapshots["player_stats"]["id"],
            "captured_at": snapshots["player_stats"]["created_at"],
            "source": "player_stats_snapshot",
        }
        prop_audit = audit_prop_pipeline(
            colombia_input,
            injuries,
            emission_at or analysis_time,
            raw_market_data=raw_provider,
            player_stats=player_stats,
            roster_meta=roster_meta,
        )

        saved_payload = picks_snap["data"]
        candidate_summary, candidate_diffs, candidate_max = _compare_records(
            _collect_candidates(saved_payload),
            _collect_candidates(replay_analysis),
            label="candidate_audit", key_fn=_candidate_key,
            abs_tol=abs_tol, rel_tol=rel_tol,
        )
        picks_summary, pick_diffs, picks_max = _compare_records(
            _collect_picks(saved_payload),
            _collect_picks(replay_analysis),
            label="picks", key_fn=_pick_key,
            abs_tol=abs_tol, rel_tol=rel_tol,
        )
        rejection_diffs: List[Dict[str, Any]] = []
        rejection_max = _diff_values(
            saved_payload.get("input_rejections") or [],
            replay_analysis.get("input_rejections") or [],
            "input_rejections", rejection_diffs, abs_tol=abs_tol, rel_tol=rel_tol,
        )
        funnel_diffs: List[Dict[str, Any]] = []
        funnel_max = _diff_values(
            saved_payload.get("funnel") or {},
            replay_analysis.get("funnel") or {},
            "funnel", funnel_diffs, abs_tol=abs_tol, rel_tol=rel_tol,
        )
        slate_diffs: List[Dict[str, Any]] = []
        slate_max = _diff_values(
            saved_payload.get("slate_coverage") or [],
            replay_analysis.get("slate_coverage") or [],
            "slate_coverage", slate_diffs, abs_tol=abs_tol, rel_tol=rel_tol,
        )
        props_funnel_comparison = _compare_props_funnel(
            saved_payload.get("summary") or {}, prop_audit,
        )
        saved_summary = saved_payload.get("summary") or {}
        replay_summary = replay_analysis.get("summary") or {}
        summary_projection_saved = {
            k: saved_summary.get(k) for k in (
                "events_count", "tier_a_count", "tier_b_count", "tier_c_count",
                "bettable_count", "paper_signal_count", "needs_review_count",
                "parlays_count", "paper_parlays_count", "bankroll_cop",
                "min_stake_cop", "k_edge", "bootstrap_samples", "b2b_teams",
                "model_diagnostics",
            ) if k in saved_summary
        }
        summary_projection_replay = {
            k: replay_summary.get(k) for k in summary_projection_saved
        }
        summary_diffs: List[Dict[str, Any]] = []
        summary_max = _diff_values(
            summary_projection_saved, summary_projection_replay,
            "summary", summary_diffs, abs_tol=abs_tol, rel_tol=rel_tol,
        )
        reason_comparison = _compare_reason_counts(
            _collect_candidates(saved_payload),
            _collect_candidates(replay_analysis),
        )
        prediction_db_comparison = _compare_predictions_db(
            conn, manifest, replay_analysis, abs_tol=abs_tol, rel_tol=rel_tol,
        )
        observation_comparison = _compare_observations_db(
            conn, manifest, replay_analysis, result["run"].get("manifest_snapshot_id"),
            abs_tol=abs_tol, rel_tol=rel_tol,
        )
        if observation_comparison.get("compared") and observation_comparison.get("lineage_ok") is False:
            result["reasons"].append("observation_lineage_incomplete")
        all_semantic_diffs = {
            "candidates": candidate_diffs,
            "picks": pick_diffs,
            "input_rejections": rejection_diffs,
            "funnel": funnel_diffs,
            "slate_coverage": slate_diffs,
            "summary": summary_diffs,
            "props_funnel": props_funnel_comparison["differences"],
            "predictions_db": prediction_db_comparison["differences"],
            "observations": observation_comparison["differences"],
        }
        diff_counts = {k: len(v) for k, v in all_semantic_diffs.items()}
        total_diffs = sum(diff_counts.values()) + (
            int(observation_comparison.get("differences_count", 0)) - len(observation_comparison.get("differences", []))
            if observation_comparison.get("compared") else 0
        )
        max_numeric = max(
            candidate_max, picks_max, rejection_max, funnel_max, slate_max,
            summary_max, float(props_funnel_comparison["max_abs_numeric_diff"]),
            float(prediction_db_comparison["max_abs_numeric_diff"]),
            float(observation_comparison.get("max_abs_numeric_diff") or 0.0),
        )
        result["comparison"] = {
            "candidate_universe": {
                **candidate_summary,
                "saved_reason_counts": reason_comparison["saved"],
                "replay_reason_counts": reason_comparison["replay"],
                "reason_counts_match": reason_comparison["match"],
                "reason_count_differences": reason_comparison["differences"],
            },
            "picks": {
                **picks_summary,
                "tiers": {
                    bucket: {
                        "saved": sum(1 for p in _collect_picks(saved_payload) if p.get("_bucket") == bucket),
                        "replay": sum(1 for p in _collect_picks(replay_analysis) if p.get("_bucket") == bucket),
                    }
                    for bucket in ("tier_a", "tier_b", "tier_c")
                },
            },
            "identity_market_line_side_provider": {
                "checked_fields": {
                    "candidate": "player/canonical_player/team/player_id/identity_status/source_refs + match_key/market/side/line/bookmaker/odds",
                    "picks": "same fields on full pick payload",
                },
                "differences_by_group": {
                    group: sum(1 for d in (candidate_diffs + pick_diffs) if _semantic_group(d.get("path", "")) == group)
                    for group in list(SEMANTIC_GROUPS) + ["other"]
                },
            },
            "model_probabilities_projection_uncertainty": {
                "numeric_tolerance": {"abs": float(abs_tol), "rel": float(rel_tol)},
                "max_abs_numeric_diff": max_numeric,
                "difference_groups": {
                    group: sum(1 for d in (candidate_diffs + pick_diffs) if _semantic_group(d.get("path", "")) == group)
                    for group in ("model_probabilities", "projection_uncertainty")
                },
            },
            "decisions": {
                "picks_saved_decision_counts": {
                    "bettable": sum(1 for p in _collect_picks(saved_payload) if p.get("bettable")),
                    "paper_signal": sum(1 for p in _collect_picks(saved_payload) if p.get("signal_status") == "PAPER_SIGNAL"),
                    "review_blocked": sum(1 for p in _collect_picks(saved_payload) if p.get("signal_status") == "REVIEW_BLOCKED"),
                },
                "picks_replay_decision_counts": {
                    "bettable": sum(1 for p in _collect_picks(replay_analysis) if p.get("bettable")),
                    "paper_signal": sum(1 for p in _collect_picks(replay_analysis) if p.get("signal_status") == "PAPER_SIGNAL"),
                    "review_blocked": sum(1 for p in _collect_picks(replay_analysis) if p.get("signal_status") == "REVIEW_BLOCKED"),
                },
                "decision_difference_groups": {
                    group: sum(1 for d in (candidate_diffs + pick_diffs) if _semantic_group(d.get("path", "")) == group)
                    for group in ("decision",)
                },
                "input_rejections": {
                    "saved": len(saved_payload.get("input_rejections") or []),
                    "replay": len(replay_analysis.get("input_rejections") or []),
                    "differences": diff_counts["input_rejections"],
                },
            },
            "m0_dedupe_audit": props_funnel_comparison,
            "funnel": {
                "saved": {
                    "top_reason": ((saved_payload.get("funnel") or {}).get("top_reason")),
                    "raw_entries": ((saved_payload.get("funnel") or {}).get("raw_entries")),
                    "unique_lines": ((saved_payload.get("funnel") or {}).get("unique_lines")),
                },
                "replay": {
                    "top_reason": ((replay_analysis.get("funnel") or {}).get("top_reason")),
                    "raw_entries": ((replay_analysis.get("funnel") or {}).get("raw_entries")),
                    "unique_lines": ((replay_analysis.get("funnel") or {}).get("unique_lines")),
                },
                "differences": diff_counts["funnel"],
            },
            "summary_projection": {
                "compared_fields": sorted(summary_projection_saved),
                "differences": diff_counts["summary"],
            },
            "predictions_vs_db": prediction_db_comparison,
            "observations_vs_db": observation_comparison,
            "input_refs": {
                "manifest_snapshot_id": result["run"].get("manifest_snapshot_id"),
                "manifest_source": manifest_source,
                "run_id": manifest.get("run_id"),
                "picks_snapshot_id": int(manifest_picks_id),
                "prediction_id": prediction_id,
                "input_snapshots": input_details,
                "all_payload_hashes_match_manifest": all(
                    v["payload_sha256_matches_manifest"] for v in input_details.values()
                ),
            },
            "fingerprint": result["fingerprint"],
            "config_identity": result["config_identity"],
            "difference_counts": diff_counts,
            "total_differences": total_diffs,
        }
        result["replay_summary"] = {
            "tier_a": len(replay_analysis.get("tier_a") or []),
            "tier_b": len(replay_analysis.get("tier_b") or []),
            "tier_c": len(replay_analysis.get("tier_c") or []),
            "picks_total": len(_collect_picks(replay_analysis)),
            "candidate_audit": len(replay_analysis.get("candidate_audit") or []),
            "input_rejections": len(input_rejections),
            "observations_saved": observation_comparison.get("saved_rows_count"),
            "observations_replay": observation_comparison.get("replay_rows_count"),
            "observations_matched": observation_comparison.get("matched"),
            "observation_lineage_ok": observation_comparison.get("lineage_ok"),
            "trial_state": (context.get("trial_state") or {}).get("state"),
            "analysis_time_utc": context.get("analysis_time_utc"),
            "analysis_scope": manifest_analysis_scope,
        }
        if total_diffs == 0 and not result["reasons"]:
            result["status"] = "reproducible"
            result["reproducible"] = True
            result["reasons"] = []
        else:
            result["status"] = "divergent"
            result["reproducible"] = False
            result["reasons"] = sorted(dict.fromkeys(result["reasons"] + ["semantic_or_population_difference"]))
        return result
    finally:
        conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Replay determinista offline desde snapshots inmutables (solo lectura)")
    parser.add_argument("--db", required=True, help="Ruta SQLite explícita; se abre en mode=ro/query_only")
    parser.add_argument("--manifest-snapshot-id", type=int, default=None)
    parser.add_argument("--picks-snapshot-id", type=int, default=None)
    parser.add_argument("--prediction-id", default=None)
    parser.add_argument("--manifest-file", default=None)
    parser.add_argument("--float-abs-tol", type=float, default=DEFAULT_FLOAT_ABS_TOL)
    parser.add_argument("--float-rel-tol", type=float, default=0.0)
    parser.add_argument("--output", default=None, help="Archivo JSON de salida (nunca la DB)")
    args = parser.parse_args(argv)
    db_path = Path(args.db).resolve()
    if args.output:
        out = Path(args.output).resolve()
        if out == db_path:
            raise SystemExit("--output no puede ser la base de datos")
    result = replay_run(
        db_path,
        manifest_snapshot_id=args.manifest_snapshot_id,
        picks_snapshot_id=args.picks_snapshot_id,
        prediction_id=args.prediction_id,
        manifest_file=args.manifest_file,
        abs_tol=args.float_abs_tol,
        rel_tol=args.float_rel_tol,
    )
    text = json.dumps(result, indent=2, ensure_ascii=False, default=str)
    if args.output:
        out = Path(args.output).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        printable = {
            k: result.get(k) for k in (
                "status", "reproducible", "manifest_status", "missing_inputs", "reasons",
                "current_fingerprint", "replay_summary", "output",
            )
        }
        printable["output"] = str(out)
        printable["total_differences"] = (result.get("comparison") or {}).get("total_differences")
        printable["candidate_summary"] = ((result.get("comparison") or {}).get("candidate_universe") or {})
        printable["picks_summary"] = ((result.get("comparison") or {}).get("picks") or {})
        printable["observations_summary"] = ((result.get("comparison") or {}).get("observations_vs_db") or {})
        print(json.dumps(printable, indent=2, ensure_ascii=False, default=str))
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
