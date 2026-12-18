"""Shared compatibility validation for frozen baseline / rebaseline snapshots.

Used by both the read-only preflight and the activation transaction. A baseline
is a frozen identity artifact (snapshot + manifest + backup copy + fingerprint,
version and policy); it is never invalidated merely because market source
freshness later ages. Source freshness is a separate preflight concern.
"""
from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Tuple

BASELINE_KINDS = ("baseline_seed", "rebaseline_seed")
_FP_RE = re.compile(r"^[0-9a-f]{64}$")
_ROOT = Path(__file__).resolve().parents[1]


def _rget(row: Any, key: str, idx: int) -> Any:
    try:
        return row[key]
    except (TypeError, IndexError, KeyError):
        try:
            return row[idx]
        except (TypeError, IndexError):
            return None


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


def _sha256_file(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _table_exists(conn: Any, table: str) -> bool:
    try:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False


def _trial_record(conn: Any) -> Optional[Dict[str, Any]]:
    if not _table_exists(conn, "trial_run"):
        return None
    try:
        row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    if isinstance(row, sqlite3.Row):
        return dict(row)
    cols = [r[1] for r in conn.execute("PRAGMA table_info(trial_run)").fetchall()]
    return dict(zip(cols, row))


def _load_snapshot_row(conn: Any, snapshot_id: int) -> Optional[Dict[str, Any]]:
    if not _table_exists(conn, "snapshots"):
        return None
    try:
        row = conn.execute(
            "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
            (int(snapshot_id),),
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    raw = _rget(row, "payload_json", 3)
    try:
        payload = json.loads(raw) if isinstance(raw, str) else raw
    except (TypeError, ValueError):
        payload = None
    return {
        "id": int(_rget(row, "id", 0)),
        "kind": str(_rget(row, "kind", 1) or ""),
        "created_at": _rget(row, "created_at", 2),
        "payload_json": raw,
        "payload": payload if isinstance(payload, dict) else None,
        "payload_sha256": hashlib.sha256(str(raw).encode("utf-8")).hexdigest() if raw is not None else None,
    }


def _latest_baseline_row(conn: Any) -> Optional[Dict[str, Any]]:
    if not _table_exists(conn, "snapshots"):
        return None
    try:
        row = conn.execute(
            "SELECT id, kind, created_at, payload_json FROM snapshots "
            "WHERE kind IN ('baseline_seed','rebaseline_seed') ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None:
        return None
    sid = int(_rget(row, "id", 0))
    return _load_snapshot_row(conn, sid)


def _latest_rebaseline_id(conn: Any) -> Optional[int]:
    if not _table_exists(conn, "snapshots"):
        return None
    try:
        row = conn.execute(
            "SELECT MAX(id) FROM snapshots WHERE kind='rebaseline_seed'"
        ).fetchone()
    except sqlite3.Error:
        return None
    if row is None or _rget(row, 0, 0) is None:
        return None
    return int(_rget(row, 0, 0))


def _candidate_dirs(db_path: Optional[Path], payload: Mapping[str, Any]) -> List[Path]:
    candidates: List[Path] = []
    for key in ("manifest_path", "backup_path"):
        raw = payload.get(key)
        if raw:
            try:
                p = Path(str(raw))
                candidates.append(p.parent if key == "manifest_path" else p.parent)
            except Exception:
                pass
    if db_path is not None:
        candidates.append(Path(db_path).resolve().parent / "backups")
    candidates.append(_ROOT / "data" / "backups")
    out: List[Path] = []
    seen = set()
    for path in candidates:
        try:
            rp = path.resolve()
        except OSError:
            continue
        if rp not in seen:
            seen.add(rp)
            out.append(rp)
    return out


def _load_manifest_file(path: Path) -> Tuple[Optional[Dict[str, Any]], Optional[str], Optional[str]]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError:
        return None, None, "baseline_manifest_missing"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None, None, "baseline_manifest_invalid"
    if not isinstance(data, dict):
        return None, None, "baseline_manifest_invalid"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return data, digest, None


def _find_manifest(
    db_path: Optional[Path],
    snapshot: Mapping[str, Any],
    payload: Any,
) -> Tuple[Optional[Path], Optional[Dict[str, Any]], Optional[str], Optional[str], List[str]]:
    """Locate the manifest bound to the selected baseline snapshot."""
    notes: List[str] = []
    payload = payload if isinstance(payload, Mapping) else {}
    explicit = payload.get("manifest_path")
    if explicit:
        path = Path(str(explicit))
        if not path.is_absolute():
            path = (Path(db_path).resolve().parent if db_path else _ROOT) / path
        if not path.is_file():
            return None, None, None, "baseline_manifest_missing", notes
        data, digest, error = _load_manifest_file(path)
        return (path if data is not None else None), data, digest, error, notes
    matches: List[Tuple[Path, Dict[str, Any], str]] = []
    seen = set()
    for directory in _candidate_dirs(db_path, payload):
        if not directory.is_dir():
            continue
        try:
            files = sorted(directory.glob("*.json"))
        except OSError:
            continue
        for candidate in files:
            try:
                rp = candidate.resolve()
            except OSError:
                continue
            if rp in seen:
                continue
            seen.add(rp)
            data, digest, error = _load_manifest_file(candidate)
            if error or not isinstance(data, dict):
                continue
            if str(data.get("data_snapshot_id")) != str(snapshot.get("id")):
                continue
            if data.get("snapshot_kind") and str(data.get("snapshot_kind")) != str(snapshot.get("kind")):
                continue
            matches.append((candidate, data, digest or ""))
    if not matches:
        return None, None, None, "baseline_manifest_missing", notes
    if len(matches) > 1:
        # Prefer one whose fingerprint/backup path matches the snapshot payload;
        # if still ambiguous, block rather than guessing provenance.
        filtered = [
            item for item in matches
            if (not payload.get("model_fingerprint") or item[1].get("model_fingerprint") == payload.get("model_fingerprint"))
        ]
        if len(filtered) == 1:
            matches = filtered
        else:
            notes.append("multiple_manifests_for_snapshot")
            return None, None, None, "baseline_manifest_ambiguous", notes
    path, data, digest = matches[0]
    return path, data, digest, None, notes


def _resolve_manifest_path(manifest_path: Optional[Path], raw: Any) -> Optional[Path]:
    if raw in (None, ""):
        return None
    path = Path(str(raw))
    if not path.is_absolute() and manifest_path is not None:
        path = manifest_path.parent / path
    return path


def validate_baseline_compatibility(
    conn: Any,
    *,
    db_path: str | Path | None = None,
    current_fingerprint: Optional[str] = None,
    current_version: Optional[str] = None,
    current_policy: Optional[str] = None,
    trial_record: Optional[Mapping[str, Any]] = None,
    verify_backup_sha256: bool = True,
) -> Dict[str, Any]:
    """Validate the selected frozen baseline against effective code/config.

    Returns a structured result with explicit ``reasons`` (for example
    ``baseline_fingerprint_mismatch``). It never modifies the connection or
    filesystem. When there is no trial and no baseline snapshot, the result is
    ``passed`` / ``not_required`` so initial not_started diagnostics remain
    possible; any *present* baseline is always validated.
    """
    if current_fingerprint is None or current_version is None or current_policy is None:
        import config
        from utils.model_identity import model_fingerprint

        current_fingerprint = current_fingerprint or model_fingerprint()
        current_version = current_version or str(config.VERSION)
        current_policy = current_policy or str(config.MODEL_POLICY)
    dbp = Path(db_path).resolve() if db_path not in (None, "") else None
    record = dict(trial_record) if isinstance(trial_record, Mapping) else _trial_record(conn)
    trial_status = str((record or {}).get("status") or "").strip() or None
    reasons: List[str] = []
    checks: Dict[str, Any] = {
        "selected_snapshot": False,
        "snapshot_fingerprint": False,
        "snapshot_version": False,
        "snapshot_policy": False,
        "snapshot_provenance": False,
        "manifest": False,
        "backup": False,
    }
    result: Dict[str, Any] = {
        "policy": "baseline_compatibility_v1",
        "passed": False,
        "status": "blocked",
        "condition": None,
        "reasons": reasons,
        "checks": checks,
        "trial_status": trial_status,
        "current_fingerprint": current_fingerprint,
        "current_version": current_version,
        "current_policy": current_policy,
        "selected_snapshot_id": None,
        "selected_snapshot_kind": None,
        "selected_snapshot_created_at": None,
        "snapshot_fingerprint": None,
        "snapshot_version": None,
        "snapshot_policy": None,
        "snapshot_payload_sha256": None,
        "manifest_path": None,
        "manifest_sha256": None,
        "manifest_backup_path": None,
        "manifest_backup_sha256": None,
        "backup_path": None,
        "backup_sha256_actual": None,
        "backup_sha256_verified": False,
        "backup_integrity": None,
        "rebased_after_previous_seed": None,
        "previous_seed_id": None,
        "provenance": {},
        "notes": [],
    }

    latest = _latest_baseline_row(conn)
    if latest is None:
        if trial_status == "closed":
            reasons.append("baseline_rebaseline_required")
            result.update(
                passed=False,
                status="blocked",
                condition="baseline_rebaseline_required",
                selection="none_closed_requires_rebaseline",
            )
        else:
            result.update(
                passed=True,
                status="passed",
                condition=None,
                selection="none_not_required",
                checks={**checks, "selected_snapshot": True},
            )
        return result

    result["selection"] = "latest_baseline_class_snapshot"
    result["selected_snapshot_id"] = latest["id"]
    result["selected_snapshot_kind"] = latest["kind"]
    result["selected_snapshot_created_at"] = latest["created_at"]
    result["snapshot_payload_sha256"] = latest["payload_sha256"]
    payload = latest.get("payload")
    if not isinstance(payload, dict):
        reasons.append("baseline_snapshot_payload_invalid")
        result.update(passed=False, status="blocked", condition=",".join(reasons))
        return result
    checks["selected_snapshot"] = True
    if payload.get("kind") and str(payload.get("kind")) != str(latest["kind"]):
        reasons.append("baseline_snapshot_payload_invalid")

    snapshot_fp = str(payload.get("model_fingerprint") or "").strip()
    snapshot_version = str(payload.get("version") or "").strip()
    snapshot_policy = str(payload.get("model_policy") or payload.get("policy") or "").strip()
    result.update(
        snapshot_fingerprint=snapshot_fp or None,
        snapshot_version=snapshot_version or None,
        snapshot_policy=snapshot_policy or None,
    )
    if not snapshot_fp or not _FP_RE.fullmatch(snapshot_fp):
        reasons.append("baseline_snapshot_fingerprint_invalid")
    elif snapshot_fp != str(current_fingerprint):
        reasons.append("baseline_fingerprint_mismatch")
    else:
        checks["snapshot_fingerprint"] = True
    if not snapshot_version:
        reasons.append("baseline_snapshot_version_missing")
    elif snapshot_version != str(current_version):
        reasons.append("baseline_version_mismatch")
    else:
        checks["snapshot_version"] = True
    if not snapshot_policy:
        reasons.append("baseline_snapshot_policy_missing")
    elif snapshot_policy != str(current_policy):
        reasons.append("baseline_policy_mismatch")
    else:
        checks["snapshot_policy"] = True

    # Contextual selection rules: closed trials require a genuine, unused,
    # explicit rebaseline created after the previous seed and its closure.
    if trial_status == "closed":
        previous_seed_id = int((record or {}).get("data_snapshot_id") or 0)
        result["previous_seed_id"] = previous_seed_id
        if latest["kind"] != "rebaseline_seed":
            reasons.append("baseline_rebaseline_required")
        else:
            rebased_after = latest["id"] > previous_seed_id
            result["rebased_after_previous_seed"] = rebased_after
            if not rebased_after:
                reasons.append("baseline_rebaseline_not_after_previous_seed")
            closed_dt = _parse_ts((record or {}).get("closed_at"))
            snap_dt = _parse_ts(latest["created_at"])
            if closed_dt is not None and snap_dt is not None and snap_dt < closed_dt:
                reasons.append("baseline_rebaseline_precedes_previous_close")
            # A rebaseline already consumed to create an experiment cannot be
            # reused to replace a later experiment.
            try:
                used = conn.execute(
                    "SELECT MAX(id) FROM snapshots WHERE kind='experiment_seed' AND id>?",
                    (latest["id"],),
                ).fetchone()
                later_experiment_seed = _rget(used, 0, 0) if used is not None else None
            except sqlite3.Error:
                later_experiment_seed = None
            if later_experiment_seed is not None:
                reasons.append("baseline_rebaseline_already_consumed")
            reason_text = str(
                payload.get("reason") or payload.get("rebaseline_reason") or ""
            ).strip()
            if not reason_text:
                reasons.append("baseline_rebaseline_reason_missing")
            if "previous_fingerprint" not in payload:
                reasons.append("baseline_rebaseline_previous_fingerprint_missing")
            if not reasons:
                checks["snapshot_provenance"] = True
    else:
        # A standalone (not closed-cycle) baseline still needs a declared kind.
        if latest["kind"] not in BASELINE_KINDS:
            reasons.append("baseline_snapshot_kind_invalid")
        else:
            checks["snapshot_provenance"] = True

    # Manifest + backup evidence bound to the selected snapshot.
    manifest_path, manifest, manifest_sha, manifest_error, manifest_notes = _find_manifest(
        dbp, latest, payload
    )
    result["notes"].extend(manifest_notes)
    if manifest_error:
        reasons.append(manifest_error)
    if manifest_path is not None:
        result["manifest_path"] = str(manifest_path)
    if manifest_sha:
        result["manifest_sha256"] = manifest_sha
    if isinstance(manifest, dict):
        mismatch_fields: List[str] = []
        if str(manifest.get("data_snapshot_id")) != str(latest["id"]):
            mismatch_fields.append("data_snapshot_id")
        if str(manifest.get("snapshot_kind") or "") != str(latest["kind"]):
            mismatch_fields.append("snapshot_kind")
        if str(manifest.get("model_fingerprint") or "") != snapshot_fp:
            mismatch_fields.append("model_fingerprint")
        if str(manifest.get("version") or "") != snapshot_version:
            mismatch_fields.append("version")
        if str(manifest.get("model_policy") or "") != snapshot_policy:
            mismatch_fields.append("model_policy")
        if bool(manifest.get("rebaseline")) != (latest["kind"] == "rebaseline_seed"):
            mismatch_fields.append("rebaseline")
        if latest["kind"] == "rebaseline_seed":
            snap_prev = payload.get("previous_fingerprint")
            if manifest.get("previous_fingerprint") != snap_prev:
                mismatch_fields.append("previous_fingerprint")
            snap_reason = str(payload.get("reason") or payload.get("rebaseline_reason") or "").strip()
            man_reason = str(manifest.get("reason") or manifest.get("rebaseline_reason") or "").strip()
            if man_reason != snap_reason:
                mismatch_fields.append("reason")
        manifest_created = _parse_ts(manifest.get("created_at"))
        snapshot_created = _parse_ts(latest["created_at"])
        if manifest_created is not None and snapshot_created is not None and manifest_created != snapshot_created:
            mismatch_fields.append("created_at")
        source_db = manifest.get("source_db")
        if source_db and dbp is not None:
            try:
                if Path(str(source_db)).resolve() != dbp:
                    mismatch_fields.append("source_db")
            except OSError:
                mismatch_fields.append("source_db")
        # New snapshots embed intended artifact paths; verify they match manifest.
        snapshot_backup_path = payload.get("backup_path")
        manifest_backup_path = _resolve_manifest_path(manifest_path, manifest.get("backup_path"))
        if snapshot_backup_path and manifest_backup_path is not None:
            try:
                if Path(str(snapshot_backup_path)).resolve() != manifest_backup_path.resolve():
                    mismatch_fields.append("backup_path")
            except OSError:
                mismatch_fields.append("backup_path")
        if snapshot_backup_path and not manifest.get("backup_path"):
            mismatch_fields.append("backup_path")
        if snapshot_backup_path:
            explicit_backup = Path(str(snapshot_backup_path))
            if not explicit_backup.is_absolute():
                explicit_backup = (manifest_path.parent if manifest_path else _ROOT) / explicit_backup
            if not explicit_backup.is_file():
                if "baseline_backup_missing" not in reasons:
                    reasons.append("baseline_backup_missing")
        result["provenance"] = {
            "manifest_snapshot_id": manifest.get("data_snapshot_id"),
            "manifest_snapshot_kind": manifest.get("snapshot_kind"),
            "manifest_fingerprint": manifest.get("model_fingerprint"),
            "manifest_version": manifest.get("version"),
            "manifest_policy": manifest.get("model_policy"),
            "manifest_previous_fingerprint": manifest.get("previous_fingerprint"),
            "manifest_reason": manifest.get("reason") or manifest.get("rebaseline_reason"),
            "manifest_created_at": manifest.get("created_at"),
            "manifest_source_db": manifest.get("source_db"),
        }
        if mismatch_fields:
            result["manifest_mismatch_fields"] = mismatch_fields
            reasons.append("baseline_manifest_mismatch")
        else:
            checks["manifest"] = True
        result["manifest_backup_path"] = str(manifest_backup_path) if manifest_backup_path else None
        result["manifest_backup_sha256"] = manifest.get("backup_sha256")
        declared_sha = str(manifest.get("backup_sha256") or "").strip().lower()
        if not manifest_backup_path:
            if "baseline_backup_missing" not in reasons:
                reasons.append("baseline_backup_missing")
        elif not manifest_backup_path.is_file():
            if "baseline_backup_missing" not in reasons:
                reasons.append("baseline_backup_missing")
            result["backup_path"] = str(manifest_backup_path)
        else:
            result["backup_path"] = str(manifest_backup_path)
            if dbp is not None:
                try:
                    if manifest_backup_path.resolve() == dbp:
                        reasons.append("baseline_backup_invalid")
                except OSError:
                    pass
            if not re.fullmatch(r"[0-9a-f]{64}", declared_sha):
                reasons.append("baseline_manifest_mismatch")
            actual_sha = _sha256_file(manifest_backup_path)
            result["backup_sha256_actual"] = actual_sha
            if verify_backup_sha256:
                if actual_sha is None:
                    reasons.append("baseline_backup_unreadable")
                elif declared_sha and actual_sha != declared_sha:
                    reasons.append("baseline_backup_sha256_mismatch")
                elif declared_sha and actual_sha == declared_sha:
                    checks["backup"] = True
                    result["backup_sha256_verified"] = True
            else:
                checks["backup"] = True
            integrity = manifest.get("integrity_check")
            result["backup_integrity"] = integrity
            if integrity is not None and str(integrity).strip().lower() != "ok":
                reasons.append("baseline_backup_integrity_failed")
            fk = manifest.get("foreign_key_check")
            if fk not in (None, [], "ok", "[]"):
                reasons.append("baseline_backup_foreign_key_failed")

    # Deduplicate reasons preserving order.
    deduped: List[str] = []
    for reason in reasons:
        if reason not in deduped:
            deduped.append(reason)
    reasons[:] = deduped
    passed = not reasons
    result.update(
        passed=passed,
        status="passed" if passed else "blocked",
        condition=None if passed else ",".join(reasons),
    )
    if passed:
        checks["snapshot_provenance"] = True
    return result
