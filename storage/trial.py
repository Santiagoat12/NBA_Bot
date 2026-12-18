"""One prospective trial, persisted across restarts; no automatic retuning."""
from datetime import datetime, timedelta, timezone
import hashlib
import json

from utils.model_identity import model_fingerprint
import config


def _as_utc(value):
    """Normaliza un datetime (naive se interpreta como UTC)."""
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


def _parse_iso(value):
    if value in (None, ""):
        return None
    try:
        return _as_utc(datetime.fromisoformat(str(value).replace("Z", "+00:00")))
    except (TypeError, ValueError):
        return None


def _canonical_report_json(report):
    return json.dumps(report, sort_keys=True, ensure_ascii=False, default=str)


LEGACY_ARCHIVE_POLICY = "legacy_unidentified_archive_v1"
PREFLIGHT_VALID_SECONDS = 900
_PREFLIGHT_KINDS = ("preflight_report", "preflight_report_original")


def _legacy_archive_integrity(conn, row):
    """Verify the immutable archive evidence of a closed legacy trial row."""
    record = dict(row) if row is not None else {}
    archive_id = record.get("legacy_archive_snapshot_id")
    checks = {
        "trial_row_legacy_identity": trial_identity_status(record) == "legacy_unidentified",
        "trial_row_closed_legacy_kind": (
            str(record.get("status") or "") == "closed"
            and str(record.get("close_kind") or "") == "legacy_unidentified"
        ),
        "archive_snapshot_id_present": archive_id not in (None, ""),
        "archive_snapshot_present": False,
        "archive_snapshot_kind_valid": False,
        "archive_payload_valid": False,
        "archive_policy_valid": False,
        "archive_table_row_present": False,
        "archive_table_snapshot_link_valid": False,
        "archive_row_json_matches_payload": False,
        "archive_original_row_sha256_valid": False,
        "archive_table_original_row_sha256_valid": False,
        "archive_table_triggers_present": False,
    }
    issues = []
    payload = {}
    snap = None
    table_row = None
    computed_sha = None
    try:
        if archive_id not in (None, ""):
            snap = conn.execute(
                "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
                (archive_id,),
            ).fetchone()
            checks["archive_snapshot_present"] = snap is not None
            if snap is not None:
                checks["archive_snapshot_kind_valid"] = str(snap["kind"]) == "legacy_trial_archive"
                try:
                    parsed = json.loads(snap["payload_json"])
                    if isinstance(parsed, dict):
                        payload = parsed
                        checks["archive_payload_valid"] = True
                except (TypeError, ValueError):
                    payload = {}
            checks["archive_policy_valid"] = (
                payload.get("policy") == LEGACY_ARCHIVE_POLICY
                and payload.get("kind") == "legacy_trial_archive"
                and payload.get("identity_status") == "legacy_unidentified"
                and str(payload.get("source_table") or "") == "trial_run"
                and int(payload.get("source_row_id") or 0) == 1
            )
        tables = {
            str(r[0]) for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "legacy_trial_archive" in tables:
            table_row = conn.execute(
                "SELECT * FROM legacy_trial_archive "
                "WHERE source_table='trial_run' AND source_row_id=1"
            ).fetchone()
            checks["archive_table_row_present"] = table_row is not None
            triggers = {
                str(r[0]) for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='trigger'"
                ).fetchall()
            }
            checks["archive_table_triggers_present"] = {
                "legacy_trial_archive_no_update", "legacy_trial_archive_no_delete"
            } <= triggers
        if table_row is not None:
            row_tbl = dict(table_row)
            checks["archive_table_snapshot_link_valid"] = (
                archive_id not in (None, "")
                and row_tbl.get("closure_snapshot_id") == archive_id
                and str(row_tbl.get("archive_label") or "") == str(payload.get("archive_label") or row_tbl.get("archive_label") or "")
            )
            try:
                tbl_row_obj = json.loads(row_tbl.get("original_row_json") or "{}")
            except (TypeError, ValueError):
                tbl_row_obj = None
            payload_row = payload.get("original_row") if isinstance(payload.get("original_row"), dict) else None
            checks["archive_row_json_matches_payload"] = (
                isinstance(tbl_row_obj, dict) and isinstance(payload_row, dict) and tbl_row_obj == payload_row
            )
            if isinstance(payload_row, dict):
                computed_sha = hashlib.sha256(
                    _canonical_report_json(payload_row).encode("utf-8")
                ).hexdigest()
            declared_payload_sha = str(payload.get("original_row_sha256") or "")
            declared_table_sha = str(row_tbl.get("original_row_sha256") or "")
            if computed_sha is not None:
                checks["archive_original_row_sha256_valid"] = computed_sha == declared_payload_sha
                checks["archive_table_original_row_sha256_valid"] = computed_sha == declared_table_sha
    except Exception as exc:  # pragma: no cover - defensive schema damage path
        issues.append(f"legacy_archive_verification_error:{type(exc).__name__}")

    issue_map = [
        ("trial_row_legacy_identity", "legacy_archive_identity_not_legacy"),
        ("trial_row_closed_legacy_kind", "legacy_archive_close_kind_invalid"),
        ("archive_snapshot_id_present", "legacy_archive_snapshot_id_missing"),
        ("archive_snapshot_present", "legacy_archive_snapshot_missing"),
        ("archive_snapshot_kind_valid", "legacy_archive_snapshot_kind_invalid"),
        ("archive_payload_valid", "legacy_archive_payload_invalid"),
        ("archive_policy_valid", "legacy_archive_policy_invalid"),
        ("archive_table_row_present", "legacy_archive_table_row_missing"),
        ("archive_table_snapshot_link_valid", "legacy_archive_table_snapshot_link_invalid"),
        ("archive_row_json_matches_payload", "legacy_archive_row_json_mismatch"),
        ("archive_original_row_sha256_valid", "legacy_archive_payload_sha256_mismatch"),
        ("archive_table_original_row_sha256_valid", "legacy_archive_table_sha256_mismatch"),
        ("archive_table_triggers_present", "legacy_archive_immutability_triggers_missing"),
    ]
    for key, reason in issue_map:
        if not checks.get(key):
            issues.append(reason)
    issues = list(dict.fromkeys(issues))
    valid = not issues
    return {
        "is_legacy": True,
        "valid": valid,
        "state": "closed_archived" if valid else "archive_invalid",
        "label": (
            "Trial histórico cerrado y archivado; sin identidad prospectiva"
            if valid else "Trial histórico con archivo inválido o incompleto"
        ),
        "identity_status": trial_identity_status(record),
        "close_kind": record.get("close_kind"),
        "closed_at": record.get("closed_at"),
        "close_reason": record.get("close_reason"),
        "archive_snapshot_id": archive_id,
        "archive_snapshot_present": checks["archive_snapshot_present"],
        "archive_snapshot_kind": snap["kind"] if snap is not None else None,
        "archive_created_at": snap["created_at"] if snap is not None else None,
        "archive_policy": payload.get("policy"),
        "archive_label": payload.get("archive_label"),
        "original_row_sha256": computed_sha or payload.get("original_row_sha256"),
        "checks": checks,
        "issues": issues,
        "included_in_modern_denominator": False,
        "policy": LEGACY_ARCHIVE_POLICY,
    }


verify_legacy_trial_archive = _legacy_archive_integrity


def preflight_state_from_report(
    report,
    *,
    now,
    snapshot_id=None,
    max_age_seconds=PREFLIGHT_VALID_SECONDS,
    source="snapshot",
):
    """Classify preflight state from an actual report, never from trial state."""
    now = _as_utc(now or datetime.now(timezone.utc))
    max_age_seconds = float(max_age_seconds)
    base = {
        "state": "not_run",
        "label": "Preflight pendiente de verificación",
        "verdict": None,
        "fresh": False,
        "generated_at": None,
        "age_seconds": None,
        "max_age_seconds": max_age_seconds,
        "expires_at": None,
        "report_snapshot_id": snapshot_id,
        "source": source,
        "reasons": [],
        "blocking_reasons": [],
        "unverified_reasons": [],
    }
    if not isinstance(report, dict) or not report:
        return base
    generated_at = _parse_iso(report.get("generated_at"))
    expiry = None
    age_seconds = None
    fresh = False
    if generated_at is not None:
        age_seconds = round((now - generated_at).total_seconds(), 2)
        expiry = datetime.fromtimestamp(
            generated_at.timestamp() + max_age_seconds, tz=timezone.utc
        ).isoformat()
        fresh = -60.0 <= age_seconds <= max_age_seconds
    verdict = report.get("verdict") or (
        (report.get("summary") or {}).get("verdict") if isinstance(report.get("summary"), dict) else None
    )
    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    blocking = report.get("blocking_reasons")
    if blocking is None:
        blocking = summary.get("blocking_reasons")
    unverified = report.get("unverified_reasons")
    if unverified is None:
        unverified = summary.get("unverified_reasons")
    blocking = [str(x) for x in (blocking if isinstance(blocking, list) else [])]
    unverified = [str(x) for x in (unverified if isinstance(unverified, list) else [])]
    out = {
        **base,
        "verdict": str(verdict) if verdict is not None else None,
        "generated_at": generated_at.isoformat() if generated_at else report.get("generated_at"),
        "age_seconds": age_seconds,
        "expires_at": expiry,
        "fresh": fresh,
        "blocking_reasons": blocking,
        "unverified_reasons": unverified,
    }
    if generated_at is None:
        return {
            **out,
            "state": "expired",
            "label": "Verificación de preflight vencida",
            "reasons": ["preflight_generated_at_invalid"],
        }
    if not fresh:
        return {
            **out,
            "state": "expired",
            "label": "Verificación de preflight vencida",
            "reasons": ["preflight_report_expired"],
        }
    if verdict == "READY":
        return {**out, "state": "ready_valid", "label": "Preflight READY vigente"}
    if verdict == "BLOCKED":
        return {
            **out,
            "state": "blocked",
            "label": "Preflight BLOCKED",
            "reasons": blocking + [r for r in unverified if r not in blocking],
        }
    return {
        **out,
        "state": "blocked",
        "label": "Preflight BLOCKED",
        "reasons": ["preflight_verdict_invalid"],
    }


def build_preflight_status(conn, trial_row, now):
    """Read the latest preflight report snapshot (or report absence honestly)."""
    now = _as_utc(now or datetime.now(timezone.utc))
    try:
        snap = conn.execute(
            "SELECT id, kind, created_at, payload_json FROM snapshots "
            "WHERE kind IN ('preflight_report','preflight_report_original') "
            "ORDER BY id DESC LIMIT 1"
        ).fetchone()
    except Exception:
        snap = None
    if snap is not None:
        try:
            payload = json.loads(snap["payload_json"])
        except (TypeError, ValueError):
            payload = None
        if isinstance(payload, dict):
            return preflight_state_from_report(
                payload, now=now, snapshot_id=int(snap["id"]),
                source=f"snapshot:{snap['kind']}",
            )
        return preflight_state_from_report(
            None, now=now, snapshot_id=int(snap["id"]),
            source="snapshot_invalid",
        )
    record = dict(trial_row) if trial_row is not None else {}
    has_reference = bool(
        record.get("preflight_report_sha256")
        or record.get("preflight_generated_at")
        or record.get("preflight_snapshot_id")
        or record.get("preflight_original_sha256")
        or record.get("preflight_revalidated_sha256")
    )
    if has_reference:
        generated = _parse_iso(record.get("preflight_generated_at"))
        out = preflight_state_from_report(None, now=now, source="trial_run_without_snapshot")
        out.update(
            state="expired",
            label="Verificación de preflight vencida",
            generated_at=record.get("preflight_generated_at"),
            reason=None,
            reasons=["preflight_report_snapshot_missing"],
        )
        if generated is not None:
            out["age_seconds"] = round((now - generated).total_seconds(), 2)
        return out
    return preflight_state_from_report(None, now=now, source="none")


def trial_identity_status(row):
    """Classify identity completeness without inventing historical identifiers."""
    if not row:
        return "not_applicable"
    record = dict(row)
    experiment_id = str(record.get("experiment_id") or "").strip()
    data_snapshot_id = record.get("data_snapshot_id")
    has_seed_id = data_snapshot_id not in (None, "")
    if not experiment_id and not has_seed_id:
        return "legacy_unidentified"
    if experiment_id and has_seed_id:
        return "identified"
    return "incomplete_identity"


def is_legacy_unidentified(row):
    return trial_identity_status(row) == "legacy_unidentified"


def _provider_check(report):
    """Return decisive provider check metadata from a preflight report."""
    if not isinstance(report, dict):
        return {"id": None, "status": None, "verification_mode": None, "live_verified": False}
    checks = report.get("checks") if isinstance(report.get("checks"), list) else []
    decisive_id = "providers.r8_nba_espn_comparable_final"
    check = next((item for item in checks if isinstance(item, dict) and item.get("id") == decisive_id), None)
    if check is None:
        return {"id": decisive_id, "status": None, "verification_mode": None, "live_verified": False}
    details = check.get("details") if isinstance(check.get("details"), dict) else {}
    mode = details.get("verification_mode")
    if not mode:
        summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
        providers = summary.get("real_providers") if isinstance(summary.get("real_providers"), dict) else {}
        mode = providers.get("verification_mode")
    status = check.get("status")
    return {
        "id": decisive_id,
        "status": status,
        "verification_mode": mode,
        "live_verified": bool(status == "passed" and mode == "live"),
    }


def classify_trial_state(
    row,
    *,
    now,
    current_fingerprint,
    seed_present=None,
    seed_kind=None,
):
    """Pure state classifier shared by trial_status and read-only preflight.

    Canonical states: not_started, open, closed, changed, blocked.
    """
    if not row:
        return "not_started", []
    record = dict(row)
    reasons = []
    status = str(record.get("status") or "").strip()
    if not status:
        reasons.append("trial_status_missing")
    elif status not in ("open", "closed", "blocked"):
        reasons.append("trial_status_unknown")
    close_kind = str(record.get("close_kind") or "").strip()
    archive_id = record.get("legacy_archive_snapshot_id")
    identity_status = trial_identity_status(record)
    if status == "closed" and close_kind == "legacy_unidentified":
        legacy_reasons = []
        if identity_status != "legacy_unidentified":
            legacy_reasons.append("legacy_close_identity_mismatch")
        if archive_id in (None, ""):
            legacy_reasons.append("legacy_archive_snapshot_missing")
        if legacy_reasons:
            return "blocked", sorted(set(legacy_reasons))
        start = _parse_iso(record.get("started_at"))
        end = _parse_iso(record.get("ends_at"))
        if start is None or end is None or end <= start:
            legacy_reasons.append("trial_window_timestamp_invalid")
        if legacy_reasons:
            return "blocked", sorted(set(legacy_reasons))
        return "closed", ["legacy_unidentified_closed"]
    required = ("experiment_id", "fingerprint", "policy", "started_at", "ends_at")
    missing = [field for field in required if not str(record.get(field) or "").strip()]
    if missing:
        reasons.extend(f"missing_{field}" for field in missing)
    start = _parse_iso(record.get("started_at"))
    end = _parse_iso(record.get("ends_at"))
    if start is None or end is None:
        reasons.append("trial_window_timestamp_invalid")
    elif end <= start:
        reasons.append("trial_window_invalid_order")
    data_snapshot_id = record.get("data_snapshot_id")
    if data_snapshot_id in (None, ""):
        reasons.append("missing_experiment_seed_snapshot_id")
    elif seed_present is False:
        reasons.append("experiment_seed_snapshot_missing")
    elif seed_kind is not None and seed_kind != "experiment_seed":
        reasons.append("experiment_seed_snapshot_kind_invalid")
    if status == "blocked":
        detail = str(record.get("close_reason") or record.get("blocked_reason") or "").strip()
        reasons.append("trial_blocked" if not detail else f"trial_blocked:{detail[:120]}")
    if reasons:
        return "blocked", sorted(set(reasons))
    if str(record.get("fingerprint")) != str(current_fingerprint):
        return "changed", ["fingerprint_changed"]
    if status == "closed":
        return "closed", []
    if end is not None and now >= end:
        return "closed", ["window_ended"]
    if start is not None and now < start:
        return "blocked", ["clock_before_trial_start"]
    return "open", []


class TrialStore:
    def _init_trial_schema(self, conn):
        conn.execute('''CREATE TABLE IF NOT EXISTS trial_run (
          id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL,
          ends_at TEXT NOT NULL, fingerprint TEXT NOT NULL, policy TEXT NOT NULL,
          model_fingerprint TEXT, experiment_id TEXT,
          status TEXT NOT NULL DEFAULT 'open', closed_at TEXT, close_reason TEXT,
          prediction_count INTEGER NOT NULL DEFAULT 0,
          data_snapshot_id INTEGER, preflight_report_sha256 TEXT,
          preflight_generated_at TEXT, preflight_snapshot_id INTEGER,
          activation_reason TEXT, activated_at TEXT,
          close_kind TEXT, legacy_archive_snapshot_id INTEGER,
          preflight_original_sha256 TEXT, preflight_original_generated_at TEXT,
          preflight_original_verification_mode TEXT,
          preflight_original_snapshot_id INTEGER,
          preflight_revalidated_sha256 TEXT, preflight_revalidated_generated_at TEXT,
          preflight_revalidated_verification_mode TEXT,
          preflight_revalidated_snapshot_id INTEGER,
          preflight_authorizing_report TEXT)''')
        # Migracion aditiva desde esquemas v4.3.0 previos (sin perder la fila).
        for column, ddl in (
            ("model_fingerprint", "TEXT"),
            ("experiment_id", "TEXT"),
            ("status", "TEXT NOT NULL DEFAULT 'open'"),
            ("closed_at", "TEXT"),
            ("close_reason", "TEXT"),
            ("prediction_count", "INTEGER NOT NULL DEFAULT 0"),
            ("data_snapshot_id", "INTEGER"),
            ("preflight_report_sha256", "TEXT"),
            ("preflight_generated_at", "TEXT"),
            ("preflight_snapshot_id", "INTEGER"),
            ("activation_reason", "TEXT"),
            ("activated_at", "TEXT"),
            ("preflight_original_sha256", "TEXT"),
            ("preflight_original_generated_at", "TEXT"),
            ("preflight_original_verification_mode", "TEXT"),
            ("preflight_original_snapshot_id", "INTEGER"),
            ("preflight_revalidated_sha256", "TEXT"),
            ("preflight_revalidated_generated_at", "TEXT"),
            ("preflight_revalidated_verification_mode", "TEXT"),
            ("preflight_revalidated_snapshot_id", "INTEGER"),
            ("preflight_authorizing_report", "TEXT"),
        ):
            self._ensure_column(conn, "trial_run", column, ddl)
        self._ensure_column(conn, "trial_run", "close_kind", "TEXT")
        self._ensure_column(conn, "trial_run", "legacy_archive_snapshot_id", "INTEGER")
        conn.execute(
            "UPDATE trial_run SET model_fingerprint=fingerprint WHERE model_fingerprint IS NULL"
        )
        conn.executescript('''
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trial_experiment
                ON trial_run(experiment_id) WHERE experiment_id IS NOT NULL;
            CREATE INDEX IF NOT EXISTS idx_trial_status
                ON trial_run(status);
            CREATE TABLE IF NOT EXISTS trial_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                experiment_id TEXT NOT NULL,
                started_at TEXT NOT NULL,
                ends_at TEXT NOT NULL,
                fingerprint TEXT NOT NULL,
                policy TEXT NOT NULL,
                model_fingerprint TEXT,
                status TEXT NOT NULL,
                closed_at TEXT,
                close_reason TEXT,
                prediction_count INTEGER NOT NULL DEFAULT 0,
                data_snapshot_id INTEGER,
                rebaseline_snapshot_id INTEGER,
                archived_at TEXT NOT NULL,
                archive_reason TEXT,
                preflight_report_sha256 TEXT,
                preflight_generated_at TEXT,
                preflight_snapshot_id INTEGER,
                activation_reason TEXT,
                activated_at TEXT,
                preflight_original_sha256 TEXT,
                preflight_original_generated_at TEXT,
                preflight_original_verification_mode TEXT,
                preflight_original_snapshot_id INTEGER,
                preflight_revalidated_sha256 TEXT,
                preflight_revalidated_generated_at TEXT,
                preflight_revalidated_verification_mode TEXT,
                preflight_revalidated_snapshot_id INTEGER,
                preflight_authorizing_report TEXT
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_trial_history_experiment
                ON trial_history(experiment_id);
            CREATE TABLE IF NOT EXISTS legacy_trial_archive (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                source_table TEXT NOT NULL,
                source_row_id INTEGER NOT NULL,
                archive_label TEXT NOT NULL UNIQUE,
                identity_status TEXT NOT NULL,
                original_row_json TEXT NOT NULL,
                original_row_sha256 TEXT NOT NULL,
                original_schema_json TEXT NOT NULL,
                closed_at TEXT NOT NULL,
                close_reason TEXT NOT NULL,
                closure_snapshot_id INTEGER,
                related_prediction_count INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                UNIQUE(source_table, source_row_id)
            );
            CREATE TRIGGER IF NOT EXISTS legacy_trial_archive_no_update
            BEFORE UPDATE ON legacy_trial_archive
            BEGIN SELECT RAISE(ABORT, 'legacy trial archive is immutable'); END;
            CREATE TRIGGER IF NOT EXISTS legacy_trial_archive_no_delete
            BEFORE DELETE ON legacy_trial_archive
            BEGIN SELECT RAISE(ABORT, 'legacy trial archive is immutable'); END;
        ''')
        for column, ddl in (
            ("preflight_report_sha256", "TEXT"),
            ("preflight_generated_at", "TEXT"),
            ("preflight_snapshot_id", "INTEGER"),
            ("activation_reason", "TEXT"),
            ("activated_at", "TEXT"),
            ("preflight_original_sha256", "TEXT"),
            ("preflight_original_generated_at", "TEXT"),
            ("preflight_original_verification_mode", "TEXT"),
            ("preflight_original_snapshot_id", "INTEGER"),
            ("preflight_revalidated_sha256", "TEXT"),
            ("preflight_revalidated_generated_at", "TEXT"),
            ("preflight_revalidated_verification_mode", "TEXT"),
            ("preflight_revalidated_snapshot_id", "INTEGER"),
            ("preflight_authorizing_report", "TEXT"),
        ):
            self._ensure_column(conn, "trial_history", column, ddl)

    @staticmethod
    def _experiment_id(now, fingerprint):
        return f"exp-{now.strftime('%Y%m%dT%H%M%SZ')}-{fingerprint[:12]}"

    @classmethod
    def _unique_experiment_id(cls, conn, now, fingerprint):
        base = cls._experiment_id(now, fingerprint)
        candidate = base
        suffix = 1
        while conn.execute(
            "SELECT 1 FROM trial_history WHERE experiment_id=? UNION "
            "SELECT 1 FROM trial_run WHERE experiment_id=?",
            (candidate, candidate),
        ).fetchone():
            suffix += 1
            candidate = f"{base}-{suffix}"
        return candidate

    @staticmethod
    def _latest_rebaseline_snapshot_id(conn):
        row = conn.execute(
            "SELECT MAX(id) FROM snapshots WHERE kind='rebaseline_seed'"
        ).fetchone()
        if not row or row[0] is None:
            return None
        return int(row[0])

    @staticmethod
    def _insert_seed_snapshot(conn, started_at, fingerprint, policy, experiment_id, extra=None):
        payload = {
            "kind": "experiment_seed",
            "experiment_id": experiment_id,
            "started_at": started_at,
            "model_fingerprint": fingerprint,
            "model_policy": policy,
            "version": config.VERSION,
        }
        if isinstance(extra, dict):
            payload.update(extra)
        cur = conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (started_at, "experiment_seed", json.dumps(payload, sort_keys=True, ensure_ascii=False)),
        )
        return int(cur.lastrowid)

    def start_trial_once(self, now=None):
        now = _as_utc(now or datetime.now(timezone.utc))
        fingerprint = model_fingerprint()
        started_at = now.isoformat()
        ends_at = (now + timedelta(days=config.TRIAL_DAYS)).isoformat()
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if row is not None and is_legacy_unidentified(row):
                raise ValueError(
                    "Trial legacy sin identidad suficiente (sin experiment_id ni snapshot semilla): "
                    "no se reabre ni se le asignan metadatos retroactivos. Use close_legacy_trial, "
                    "--rebaseline y activación explícita con preflight READY."
                )
            if not row:
                experiment_id = self._experiment_id(now, fingerprint)
                snapshot_id = self._insert_seed_snapshot(
                    conn, started_at, fingerprint, config.MODEL_POLICY, experiment_id
                )
                conn.execute(
                    """INSERT INTO trial_run
                       (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                        experiment_id, status, closed_at, close_reason, prediction_count,
                        data_snapshot_id)
                       VALUES (1, ?, ?, ?, ?, ?, ?, 'open', NULL, NULL, 0, ?)""",
                    (started_at, ends_at, fingerprint, config.MODEL_POLICY, fingerprint,
                     experiment_id, snapshot_id),
                )
            else:
                rebaseline_id = self._latest_rebaseline_snapshot_id(conn)
                current_seed_id = int(row["data_snapshot_id"] or 0)
                # Un experimento cerrado solo puede reemplazarse tras un
                # rebaseline explicito posterior a su snapshot semilla. Sin esa
                # marca, reiniciar nunca reabre ni extiende el trial (Fase 1).
                if (
                    (row["status"] or "open") == "closed"
                    and rebaseline_id is not None
                    and rebaseline_id > current_seed_id
                ):
                    from storage.baseline import validate_baseline_compatibility

                    baseline_result = validate_baseline_compatibility(
                        conn,
                        db_path=self.db_path,
                        current_fingerprint=fingerprint,
                        current_version=str(config.VERSION),
                        current_policy=str(config.MODEL_POLICY),
                        trial_record=dict(row),
                        verify_backup_sha256=True,
                    )
                    if not baseline_result.get("passed"):
                        reasons = baseline_result.get("reasons") or ["unknown"]
                        raise ValueError(
                            "baseline_incompatible:" + ",".join(str(r) for r in reasons)
                        )
                    archived_experiment_id = row["experiment_id"]
                    if not archived_experiment_id:
                        start_dt = _as_utc(datetime.fromisoformat(row["started_at"]))
                        archived_experiment_id = self._experiment_id(
                            start_dt, row["fingerprint"]
                        )
                    conn.execute(
                        """INSERT INTO trial_history
                           (experiment_id, started_at, ends_at, fingerprint, policy,
                            model_fingerprint, status, closed_at, close_reason,
                            prediction_count, data_snapshot_id, rebaseline_snapshot_id,
                            archived_at, archive_reason)
                           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            archived_experiment_id, row["started_at"], row["ends_at"],
                            row["fingerprint"], row["policy"], row["model_fingerprint"],
                            row["status"] or "closed", row["closed_at"], row["close_reason"],
                            int(row["prediction_count"] or 0), row["data_snapshot_id"],
                            rebaseline_id, now.isoformat(), "rebaseline",
                        ),
                    )
                    experiment_id = self._unique_experiment_id(conn, now, fingerprint)
                    snapshot_id = self._insert_seed_snapshot(
                        conn, started_at, fingerprint, config.MODEL_POLICY, experiment_id
                    )
                    conn.execute(
                        """UPDATE trial_run
                           SET started_at=?, ends_at=?, fingerprint=?, policy=?,
                               model_fingerprint=?, experiment_id=?, status='open',
                               closed_at=NULL, close_reason=NULL, prediction_count=0,
                               data_snapshot_id=?
                           WHERE id=1""",
                        (
                            started_at, ends_at, fingerprint, config.MODEL_POLICY,
                            fingerprint, experiment_id, snapshot_id,
                        ),
                    )
                else:
                    # Nunca extiende ni reabre un trial existente; solo completa
                    # metadatos faltantes de filas migradas desde el esquema previo.
                    updates = []
                    params = []
                    experiment_id = row["experiment_id"]
                    if not experiment_id:
                        start_dt = datetime.fromisoformat(row["started_at"])
                        experiment_id = self._experiment_id(_as_utc(start_dt), row["fingerprint"])
                        updates.append("experiment_id=?")
                        params.append(experiment_id)
                    if row["data_snapshot_id"] is None:
                        snapshot_id = self._insert_seed_snapshot(
                            conn, row["started_at"], row["fingerprint"], row["policy"], experiment_id
                        )
                        updates.append("data_snapshot_id=?")
                        params.append(snapshot_id)
                    if not row["model_fingerprint"]:
                        updates.append("model_fingerprint=?")
                        params.append(row["fingerprint"])
                    if row["status"] is None:
                        updates.append("status='open'")
                    if updates:
                        params.append(1)
                        conn.execute(f"UPDATE trial_run SET {', '.join(updates)} WHERE id=?", params)
        return self.trial_status(now)

    def activate_experiment(
        self,
        preflight_original,
        preflight_revalidated,
        reason,
        *,
        preflight_original_sha256=None,
        preflight_revalidated_sha256=None,
        now=None,
        test_fixture_mode=False,
    ):
        """Single explicit, atomic activation path for a prospective trial.

        Persists and distinguishes (a) the operator's original report and (b)
        the fresh revalidation report with every check, recording both
        verification modes, hashes and the exact authorizing report reference.
        Operational activation requires the decisive provider check to be
        ``passed`` + ``live`` in both reports; fixture mode is only valid for
        explicit temporary test databases through tools/start_prospective_trial.
        """
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("Se requiere un motivo de activación")
        now = _as_utc(now or datetime.now(timezone.utc))
        fingerprint = model_fingerprint()
        policy = config.MODEL_POLICY

        def _validate_report(report, label):
            if not isinstance(report, dict):
                raise ValueError(f"{label}: reporte de preflight inválido")
            if report.get("verdict") != "READY":
                raise ValueError(f"{label}: el preflight debe tener veredicto READY")
            if report.get("fingerprint") != fingerprint:
                raise ValueError(f"{label}: fingerprint no coincide con el actual")
            if report.get("model_version") != config.VERSION:
                raise ValueError(f"{label}: versión no coincide con la actual")
            if report.get("policy") != policy:
                raise ValueError(f"{label}: política no coincide con la actual")
            provider = _provider_check(report)
            if provider.get("status") != "passed":
                raise ValueError(
                    f"{label}: comprobación decisiva de proveedores no pasó "
                    f"({provider.get('id')}={provider.get('status')})"
                )
            mode = provider.get("verification_mode")
            if test_fixture_mode:
                if mode not in ("live", "fixture"):
                    raise ValueError(f"{label}: verification_mode inválido para test ({mode!r})")
            elif not provider.get("live_verified"):
                raise ValueError(
                    f"{label}: la activación operativa exige proveedores verificados "
                    f"en modo live; verification_mode={mode!r}"
                )
            canonical = _canonical_report_json(report)
            digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()
            generated_at = report.get("generated_at")
            generated_dt = _parse_iso(generated_at)
            if generated_dt is None:
                raise ValueError(f"{label}: generated_at inválido")
            return {
                "report": report,
                "canonical": canonical,
                "sha256": digest,
                "generated_at": generated_at,
                "generated_dt": generated_dt,
                "verification_mode": mode,
            }

        original = _validate_report(preflight_original, "preflight_original")
        revalidated = _validate_report(preflight_revalidated, "preflight_revalidated")
        if preflight_original_sha256 and str(preflight_original_sha256) != original["sha256"]:
            raise ValueError("Hash del reporte original no coincide")
        if preflight_revalidated_sha256 and str(preflight_revalidated_sha256) != revalidated["sha256"]:
            raise ValueError("Hash del reporte revalidado no coincide")
        if (now - revalidated["generated_dt"]).total_seconds() > 900:
            raise ValueError("Reporte de revalidación no es reciente")
        if revalidated["generated_dt"] - now > timedelta(minutes=5):
            raise ValueError("Reporte de revalidación tiene timestamp futuro")
        original_hash = original["sha256"]
        revalidated_hash = revalidated["sha256"]
        started_at = now.isoformat()
        ends_at = (now + timedelta(days=config.TRIAL_DAYS)).isoformat()
        replay = False
        baseline_validation = None
        from storage.baseline import validate_baseline_compatibility

        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if row is not None and str(row["status"] or "open") == "open":
                same_request = (
                    row["preflight_original_sha256"] == original_hash
                    and row["activation_reason"] == reason_text
                    and row["fingerprint"] == fingerprint
                    and (row["policy"] or "") == policy
                )
                if same_request:
                    if (
                        row["preflight_original_verification_mode"] == "fixture"
                        and not test_fixture_mode
                    ):
                        raise ValueError(
                            "El experimento abierto fue creado en modo fixture de pruebas; "
                            "no es una activación operativa válida"
                        )
                    replay = True
                else:
                    raise ValueError(
                        "Ya existe un experimento abierto; no se reabre ni extiende. "
                        "La activación implícita está prohibida."
                    )
            if not replay:
                fingerprint_inside = model_fingerprint()
                if fingerprint_inside != fingerprint:
                    raise ValueError(
                        "baseline_incompatible:fingerprint_changed_before_activation"
                    )
                baseline_validation = validate_baseline_compatibility(
                    conn,
                    db_path=self.db_path,
                    current_fingerprint=fingerprint_inside,
                    current_version=str(config.VERSION),
                    current_policy=str(policy),
                    trial_record=dict(row) if row is not None else None,
                    verify_backup_sha256=True,
                )
                if not baseline_validation.get("passed"):
                    reasons = baseline_validation.get("reasons") or ["unknown"]
                    raise ValueError("baseline_incompatible:" + ",".join(str(r) for r in reasons))
            if row is not None:
                status = str(row["status"] or "open")
                if status == "open":
                    if not replay:
                        raise ValueError(
                            "Ya existe un experimento abierto; no se reabre ni extiende. "
                            "La activación implícita está prohibida."
                        )
                elif status == "closed":
                    rebaseline_id = self._latest_rebaseline_snapshot_id(conn)
                    current_seed_id = int(row["data_snapshot_id"] or 0)
                    if rebaseline_id is None or rebaseline_id <= current_seed_id:
                        raise ValueError(
                            "Experimento cerrado requiere un rebaseline explícito "
                            "(--rebaseline) posterior a su snapshot semilla"
                        )
                    if is_legacy_unidentified(row):
                        # Legacy row has no modern experiment identity: it was
                        # archived explicitly by close_legacy_trial; never invent
                        # an experiment_id and never insert it into trial_history.
                        if (
                            str(row["close_kind"] or "") != "legacy_unidentified"
                            or not row["legacy_archive_snapshot_id"]
                        ):
                            raise ValueError(
                                "Trial legacy cerrado requiere cierre/archivo legacy formal "
                                "con close_legacy_trial antes del rebaseline"
                            )
                        archive_snap = conn.execute(
                            "SELECT kind FROM snapshots WHERE id=?",
                            (row["legacy_archive_snapshot_id"],),
                        ).fetchone()
                        if not archive_snap or archive_snap["kind"] != "legacy_trial_archive":
                            raise ValueError("Archivo legacy ausente o inválido")
                    else:
                        archived_experiment_id = row["experiment_id"]
                        if not archived_experiment_id:
                            raise ValueError("Experimento moderno sin experiment_id")
                        conn.execute(
                            """INSERT INTO trial_history
                               (experiment_id, started_at, ends_at, fingerprint, policy,
                                model_fingerprint, status, closed_at, close_reason,
                                prediction_count, data_snapshot_id, rebaseline_snapshot_id,
                                archived_at, archive_reason, preflight_report_sha256,
                                preflight_generated_at, preflight_snapshot_id,
                                activation_reason, activated_at,
                                preflight_original_sha256, preflight_original_generated_at,
                                preflight_original_verification_mode, preflight_original_snapshot_id,
                                preflight_revalidated_sha256, preflight_revalidated_generated_at,
                                preflight_revalidated_verification_mode,
                                preflight_revalidated_snapshot_id, preflight_authorizing_report)
                               VALUES (:experiment_id, :started_at, :ends_at, :fingerprint, :policy,
                                :model_fingerprint, :status, :closed_at, :close_reason,
                                :prediction_count, :data_snapshot_id, :rebaseline_snapshot_id,
                                :archived_at, :archive_reason, :preflight_report_sha256,
                                :preflight_generated_at, :preflight_snapshot_id,
                                :activation_reason, :activated_at,
                                :preflight_original_sha256, :preflight_original_generated_at,
                                :preflight_original_verification_mode, :preflight_original_snapshot_id,
                                :preflight_revalidated_sha256, :preflight_revalidated_generated_at,
                                :preflight_revalidated_verification_mode,
                                :preflight_revalidated_snapshot_id, :preflight_authorizing_report)""",
                            {
                                "experiment_id": archived_experiment_id,
                                "started_at": row["started_at"], "ends_at": row["ends_at"],
                                "fingerprint": row["fingerprint"], "policy": row["policy"],
                                "model_fingerprint": row["model_fingerprint"],
                                "status": row["status"] or "closed",
                                "closed_at": row["closed_at"], "close_reason": row["close_reason"],
                                "prediction_count": int(row["prediction_count"] or 0),
                                "data_snapshot_id": row["data_snapshot_id"],
                                "rebaseline_snapshot_id": rebaseline_id,
                                "archived_at": now.isoformat(), "archive_reason": "rebaseline",
                                "preflight_report_sha256": row["preflight_report_sha256"],
                                "preflight_generated_at": row["preflight_generated_at"],
                                "preflight_snapshot_id": row["preflight_snapshot_id"],
                                "activation_reason": row["activation_reason"],
                                "activated_at": row["activated_at"],
                                "preflight_original_sha256": row["preflight_original_sha256"],
                                "preflight_original_generated_at": row["preflight_original_generated_at"],
                                "preflight_original_verification_mode": row["preflight_original_verification_mode"],
                                "preflight_original_snapshot_id": row["preflight_original_snapshot_id"],
                                "preflight_revalidated_sha256": row["preflight_revalidated_sha256"],
                                "preflight_revalidated_generated_at": row["preflight_revalidated_generated_at"],
                                "preflight_revalidated_verification_mode": row["preflight_revalidated_verification_mode"],
                                "preflight_revalidated_snapshot_id": row["preflight_revalidated_snapshot_id"],
                                "preflight_authorizing_report": row["preflight_authorizing_report"],
                            },
                        )
                else:
                    raise ValueError(f"Estado de experimento no permite activación: {status}")
            if not replay:
                cur = conn.execute(
                    "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                    (started_at, "preflight_report_original", original["canonical"]),
                )
                original_snapshot_id = int(cur.lastrowid)
                cur = conn.execute(
                    "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                    (started_at, "preflight_report", revalidated["canonical"]),
                )
                revalidated_snapshot_id = int(cur.lastrowid)
                experiment_id = self._unique_experiment_id(conn, now, fingerprint)
                extra = {
                    "activated_at": started_at,
                    "activation_reason": reason_text,
                    "preflight_report_sha256": revalidated_hash,
                    "preflight_snapshot_id": revalidated_snapshot_id,
                    "preflight_original_sha256": original_hash,
                    "preflight_original_snapshot_id": original_snapshot_id,
                    "preflight_revalidated_sha256": revalidated_hash,
                    "preflight_revalidated_snapshot_id": revalidated_snapshot_id,
                    "preflight_authorizing_report": "fresh_revalidation",
                    "baseline_validation": baseline_validation,
                }
                snapshot_id = self._insert_seed_snapshot(
                    conn, started_at, fingerprint, policy, experiment_id, extra=extra
                )
                values = {
                    "started_at": started_at, "ends_at": ends_at,
                    "fingerprint": fingerprint, "policy": policy,
                    "model_fingerprint": fingerprint, "experiment_id": experiment_id,
                    "prediction_count": 0, "data_snapshot_id": snapshot_id,
                    "preflight_report_sha256": revalidated_hash,
                    "preflight_generated_at": revalidated["generated_at"],
                    "preflight_snapshot_id": revalidated_snapshot_id,
                    "activation_reason": reason_text, "activated_at": started_at,
                    "preflight_original_sha256": original_hash,
                    "preflight_original_generated_at": original["generated_at"],
                    "preflight_original_verification_mode": original["verification_mode"],
                    "preflight_original_snapshot_id": original_snapshot_id,
                    "preflight_revalidated_sha256": revalidated_hash,
                    "preflight_revalidated_generated_at": revalidated["generated_at"],
                    "preflight_revalidated_verification_mode": revalidated["verification_mode"],
                    "preflight_revalidated_snapshot_id": revalidated_snapshot_id,
                    "preflight_authorizing_report": "fresh_revalidation",
                }
                if row is None:
                    conn.execute(
                        """INSERT INTO trial_run
                           (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                            experiment_id, status, closed_at, close_reason, prediction_count,
                            data_snapshot_id, preflight_report_sha256, preflight_generated_at,
                            preflight_snapshot_id, activation_reason, activated_at,
                            preflight_original_sha256, preflight_original_generated_at,
                            preflight_original_verification_mode, preflight_original_snapshot_id,
                            preflight_revalidated_sha256, preflight_revalidated_generated_at,
                            preflight_revalidated_verification_mode,
                            preflight_revalidated_snapshot_id, preflight_authorizing_report)
                           VALUES (1, :started_at, :ends_at, :fingerprint, :policy,
                            :model_fingerprint, :experiment_id, 'open', NULL, NULL,
                            :prediction_count, :data_snapshot_id, :preflight_report_sha256,
                            :preflight_generated_at, :preflight_snapshot_id,
                            :activation_reason, :activated_at, :preflight_original_sha256,
                            :preflight_original_generated_at,
                            :preflight_original_verification_mode,
                            :preflight_original_snapshot_id, :preflight_revalidated_sha256,
                            :preflight_revalidated_generated_at,
                            :preflight_revalidated_verification_mode,
                            :preflight_revalidated_snapshot_id,
                            :preflight_authorizing_report)""",
                        values,
                    )
                else:
                    conn.execute(
                        """UPDATE trial_run SET
                            started_at=:started_at, ends_at=:ends_at,
                            fingerprint=:fingerprint, policy=:policy,
                            model_fingerprint=:model_fingerprint,
                            experiment_id=:experiment_id, status='open',
                            closed_at=NULL, close_reason=NULL,
                            close_kind=NULL, legacy_archive_snapshot_id=NULL,
                            prediction_count=:prediction_count,
                            data_snapshot_id=:data_snapshot_id,
                            preflight_report_sha256=:preflight_report_sha256,
                            preflight_generated_at=:preflight_generated_at,
                            preflight_snapshot_id=:preflight_snapshot_id,
                            activation_reason=:activation_reason, activated_at=:activated_at,
                            preflight_original_sha256=:preflight_original_sha256,
                            preflight_original_generated_at=:preflight_original_generated_at,
                            preflight_original_verification_mode=:preflight_original_verification_mode,
                            preflight_original_snapshot_id=:preflight_original_snapshot_id,
                            preflight_revalidated_sha256=:preflight_revalidated_sha256,
                            preflight_revalidated_generated_at=:preflight_revalidated_generated_at,
                            preflight_revalidated_verification_mode=:preflight_revalidated_verification_mode,
                            preflight_revalidated_snapshot_id=:preflight_revalidated_snapshot_id,
                            preflight_authorizing_report=:preflight_authorizing_report
                           WHERE id=1""",
                        values,
                    )
        status = self.trial_status(now)
        status["idempotent_replay"] = bool(replay)
        return status

    @staticmethod
    def _window_prediction_count(
        conn, fingerprint, started_at, ends_at, *, experiment_id=None, closed_at=None
    ):
        try:
            start = _as_utc(datetime.fromisoformat(str(started_at).replace("Z", "+00:00")))
            end = _as_utc(datetime.fromisoformat(str(ends_at).replace("Z", "+00:00")))
            closed = (
                _as_utc(datetime.fromisoformat(str(closed_at).replace("Z", "+00:00")))
                if closed_at else None
            )
        except (TypeError, ValueError):
            return None
        if closed is not None and closed < end:
            end = closed
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(predictions)").fetchall()
        }
        has_experiment = "experiment_id" in columns
        select = "SELECT issued_at, experiment_id FROM predictions WHERE model_fingerprint=?" if has_experiment else "SELECT issued_at FROM predictions WHERE model_fingerprint=?"
        count = 0
        rows = conn.execute(select, (fingerprint,)).fetchall()
        for record in rows:
            if experiment_id is not None:
                if not has_experiment or record["experiment_id"] != experiment_id:
                    continue
            try:
                issued = _as_utc(datetime.fromisoformat(str(record["issued_at"]).replace("Z", "+00:00")))
            except (TypeError, ValueError):
                continue
            if start <= issued <= end:
                count += 1
        return count

    def close_legacy_trial(self, reason, now=None):
        """Close/archive a legacy trial row with insufficient identity.

        The historical row has no experiment_id and no seed snapshot. This
        procedure NEVER invents an experiment_id and NEVER assigns historical
        predictions to a modern experiment. It preserves the original row
        verbatim in an immutable snapshot and ``legacy_trial_archive`` row,
        then marks the legacy row closed with ``close_kind='legacy_unidentified'``
        so it cannot be reopened or extended. Idempotent: repeating the call
        returns the existing closure without overwriting its first reason/time.
        """
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("Se requiere un motivo para cerrar/archivar el trial legacy")
        now = _as_utc(now or datetime.now(timezone.utc))
        with self._transaction() as conn:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if not row:
                raise ValueError("No existe fila legacy en trial_run")
            record = dict(row)
            status = str(record.get("status") or "open").strip()
            if status == "closed" and str(record.get("close_kind") or "") == "legacy_unidentified":
                # Idempotent replay: preserve first closure and archive.
                return self.trial_status(now)
            if not is_legacy_unidentified(record):
                raise ValueError(
                    "La fila no es un trial legacy sin identidad suficiente; "
                    "use close_experiment(experiment_id, reason) para experimentos modernos"
                )
            if status not in ("open", "blocked", None, ""):
                raise ValueError(f"Estado legacy no cerrable de forma segura: {status}")
            columns = [
                str(info[1]) for info in conn.execute("PRAGMA table_info(trial_run)").fetchall()
            ]
            original_row_json = _canonical_report_json(record)
            original_row_sha = hashlib.sha256(original_row_json.encode("utf-8")).hexdigest()
            legacy_fp = str(record.get("fingerprint") or "")
            related_count = int(conn.execute(
                "SELECT COUNT(*) FROM predictions WHERE model_fingerprint=? AND experiment_id IS NULL",
                (legacy_fp,),
            ).fetchone()[0]) if legacy_fp else 0
            total_unlinked = int(conn.execute(
                "SELECT COUNT(*) FROM predictions WHERE experiment_id IS NULL"
            ).fetchone()[0])
            archive_label = f"legacy:trial_run:1:{now.strftime('%Y%m%dT%H%M%SZ')}"
            snapshot_payload = {
                "kind": "legacy_trial_archive",
                "archive_label": archive_label,
                "policy": LEGACY_ARCHIVE_POLICY,
                "source_table": "trial_run",
                "source_row_id": 1,
                "identity_status": "legacy_unidentified",
                "original_schema_columns": columns,
                "original_row": record,
                "original_row_sha256": original_row_sha,
                "closed_at": now.isoformat(),
                "close_reason": reason_text,
                "provenance": {
                    "note": (
                        "Historical legacy trial row lacking experiment_id and seed snapshot. "
                        "Original values preserved verbatim; no modern experiment_id is invented "
                        "and legacy predictions remain unattributed (experiment_id=NULL)."
                    ),
                    "experiment_id": None,
                    "seed_snapshot_present": False,
                    "legacy_fingerprint": legacy_fp or None,
                    "predictions_with_legacy_fingerprint_and_no_experiment_id": related_count,
                    "all_predictions_without_experiment_id": total_unlinked,
                    "legacy_predictions_attributed_to_new_experiment": 0,
                },
                "created_at": now.isoformat(),
            }
            cur = conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), "legacy_trial_archive", _canonical_report_json(snapshot_payload)),
            )
            snapshot_id = int(cur.lastrowid)
            conn.execute(
                """INSERT INTO legacy_trial_archive
                   (source_table, source_row_id, archive_label, identity_status,
                    original_row_json, original_row_sha256, original_schema_json,
                    closed_at, close_reason, closure_snapshot_id,
                    related_prediction_count, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    "trial_run", 1, archive_label, "legacy_unidentified",
                    original_row_json, original_row_sha,
                    _canonical_report_json({"columns": columns}),
                    now.isoformat(), reason_text, snapshot_id, related_count, now.isoformat(),
                ),
            )
            conn.execute(
                """UPDATE trial_run
                   SET status='closed', closed_at=?, close_reason=?,
                       close_kind='legacy_unidentified', legacy_archive_snapshot_id=?
                   WHERE id=1 AND status!='closed'""",
                (now.isoformat(), reason_text, snapshot_id),
            )
        return self.trial_status(now)

    def close_experiment(self, experiment_id, reason, now=None):
        """Cierra formalmente un experimento; idempotente (no pisa el primer cierre)."""
        if not experiment_id:
            raise ValueError("experiment_id requerido")
        reason_text = str(reason or "").strip()
        if not reason_text:
            raise ValueError("Se requiere un motivo de cierre")
        now = _as_utc(now or datetime.now(timezone.utc))
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT * FROM trial_run WHERE id=1 AND experiment_id=?", (experiment_id,)
            ).fetchone()
            if not row:
                raise ValueError("Experimento inexistente")
            if is_legacy_unidentified(row):
                raise ValueError("Trial legacy no tiene experiment_id moderno; use close_legacy_trial")
            if (row["status"] or "open") != "closed":
                count = self._window_prediction_count(
                    conn, row["fingerprint"], row["started_at"], row["ends_at"],
                    experiment_id=row["experiment_id"], closed_at=now.isoformat(),
                )
                if count is None:
                    count = int(row["prediction_count"] or 0)
                conn.execute(
                    """UPDATE trial_run
                       SET status='closed', closed_at=?, close_reason=?,
                           close_kind='modern_experiment', prediction_count=?
                       WHERE id=1 AND experiment_id=? AND status!='closed'""",
                    (now.isoformat(), reason_text, count, experiment_id),
                )
        return self.trial_status(now)

    def trial_status(self, now=None):
        now = _as_utc(now or datetime.now(timezone.utc))
        current_fp = model_fingerprint()
        legacy_archive_meta = None
        legacy_archive_snapshot_present = None
        conn = self._connect()
        legacy_trial_info = None
        preflight_info = None
        try:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            seed_present = None
            seed_kind = None
            if row is not None and row["data_snapshot_id"] not in (None, ""):
                seed = conn.execute(
                    "SELECT kind FROM snapshots WHERE id=?", (row["data_snapshot_id"],)
                ).fetchone()
                seed_present = seed is not None
                seed_kind = seed["kind"] if seed is not None else None
            if row is not None and row["legacy_archive_snapshot_id"] not in (None, ""):
                snap = conn.execute(
                    "SELECT id, kind, created_at, payload_json FROM snapshots WHERE id=?",
                    (row["legacy_archive_snapshot_id"],),
                ).fetchone()
                legacy_archive_snapshot_present = bool(snap and snap["kind"] == "legacy_trial_archive")
                legacy_archive_meta = {
                    "snapshot_id": row["legacy_archive_snapshot_id"],
                    "snapshot_kind": snap["kind"] if snap is not None else None,
                    "snapshot_present": legacy_archive_snapshot_present,
                    "snapshot_created_at": snap["created_at"] if snap is not None else None,
                }
                if snap is not None and snap["kind"] == "legacy_trial_archive":
                    try:
                        payload = json.loads(snap["payload_json"])
                    except (TypeError, ValueError):
                        payload = {}
                    provenance = payload.get("provenance") if isinstance(payload.get("provenance"), dict) else {}
                    legacy_archive_meta.update({
                        "archive_label": payload.get("archive_label"),
                        "policy": payload.get("policy"),
                        "identity_status": payload.get("identity_status"),
                        "original_row_sha256": payload.get("original_row_sha256"),
                        "original_row": payload.get("original_row"),
                        "original_schema_columns": payload.get("original_schema_columns"),
                        "provenance": provenance,
                    })
            if row is not None and (
                str(row["close_kind"] or "") == "legacy_unidentified"
                or trial_identity_status(row) == "legacy_unidentified"
                or row["legacy_archive_snapshot_id"] not in (None, "")
            ):
                legacy_trial_info = _legacy_archive_integrity(conn, row)
            preflight_info = build_preflight_status(conn, row, now)
        finally:
            conn.close()
        labels = {
            "not_started": "Aún no iniciado",
            "open": "Abierto",
            "closed": "Cerrado",
            "changed": "Cambiado",
            "blocked": "Bloqueado",
        }
        if not row:
            return dict(
                state="not_started", state_label=labels["not_started"], status=None,
                db_status=None, experiment_id=None, started_at=None, ends_at=None,
                closed_at=None, close_reason=None, prediction_count=0,
                data_snapshot_id=None, preflight_report_sha256=None,
                preflight_generated_at=None, preflight_snapshot_id=None,
                activation_reason=None, activated_at=None,
                preflight_original=None, preflight_revalidated=None,
                preflight_authorizing_report=None,
                preflight_original_sha256=None, preflight_original_generated_at=None,
                preflight_original_verification_mode=None,
                preflight_original_snapshot_id=None,
                preflight_revalidated_sha256=None, preflight_revalidated_generated_at=None,
                preflight_revalidated_verification_mode=None,
                preflight_revalidated_snapshot_id=None,
                day=0, days=config.TRIAL_DAYS, compatible=True, closed=False,
                open=False, paused=True, monetary_recommendations_paused=True,
                preflight_required=True, blocked=False, blocked_reasons=[],
                state_reasons=[], experimental=True,
                experimental_state="not_activated", experimental_state_label="Aún no activado",
                legacy_trial=None, preflight=preflight_info,
                record_kind="not_started", identity_status="not_applicable",
                legacy_unidentified=False, legacy_closed=False, legacy_archive=None,
                close_kind=None,
                message="Aún no iniciado: la ventana prospectiva requiere activación explícita",
            )
        same = row["fingerprint"] == current_fp
        status = row["status"] or "open"
        identity_status = trial_identity_status(row)
        legacy_unidentified = identity_status == "legacy_unidentified"
        close_kind = str(row["close_kind"] or "").strip() or None
        legacy_closed = bool(status == "closed" and close_kind == "legacy_unidentified")
        state, state_reasons = classify_trial_state(
            row, now=now, current_fingerprint=current_fp,
            seed_present=seed_present, seed_kind=seed_kind,
        )
        if legacy_closed and legacy_archive_snapshot_present is False:
            state, state_reasons = "blocked", ["legacy_archive_snapshot_missing"]
        if legacy_closed and legacy_trial_info and not legacy_trial_info.get("valid"):
            archive_issues = list(legacy_trial_info.get("issues") or [])
            state, state_reasons = "blocked", ["legacy_archive_integrity_error", *archive_issues]
        if legacy_closed:
            labels["closed"] = "Trial histórico cerrado y archivado; sin identidad prospectiva"
            messages_closed_override = (
                "Trial histórico cerrado y archivado; sin identidad prospectiva; "
                "no pertenece a un experimento moderno"
            )
        else:
            messages_closed_override = None
        start = _parse_iso(row["started_at"])
        if state == "open" and start is not None:
            day = min(config.TRIAL_DAYS, max(1, (now - start).days + 1))
        elif state == "closed" and start is not None:
            day = min(config.TRIAL_DAYS, max(1, (now - start).days + 1))
        else:
            day = 0
        messages = {
            "not_started": "Aún no iniciado: la ventana prospectiva requiere activación explícita",
            "open": "Prueba experimental abierta: ventaja aún no demostrada",
            "changed": "Modelo o parámetros cambiaron; recomendaciones pausadas",
            "closed": "Prueba cerrada: experimento finalizado; revisa resultados",
            "blocked": "Experimento bloqueado: condición necesaria ausente o estado inválido",
        }
        if state == "closed" and status != "closed":
            messages["closed"] = "Ventana cerrada: el experimento requiere cierre formal; recomendaciones pausadas"
        if messages_closed_override:
            messages["closed"] = messages_closed_override
        original_meta = None
        if row["preflight_original_sha256"] or row["preflight_original_snapshot_id"]:
            original_meta = {
                "role": "original_operator_report",
                "snapshot_kind": "preflight_report_original",
                "snapshot_id": row["preflight_original_snapshot_id"],
                "sha256": row["preflight_original_sha256"],
                "generated_at": row["preflight_original_generated_at"],
                "verification_mode": row["preflight_original_verification_mode"],
            }
        revalidated_meta = None
        if row["preflight_revalidated_sha256"] or row["preflight_revalidated_snapshot_id"]:
            revalidated_meta = {
                "role": "fresh_revalidation",
                "snapshot_kind": "preflight_report",
                "snapshot_id": row["preflight_revalidated_snapshot_id"],
                "sha256": row["preflight_revalidated_sha256"],
                "generated_at": row["preflight_revalidated_generated_at"],
                "verification_mode": row["preflight_revalidated_verification_mode"],
            }
        authorizing_report = None
        if row["preflight_authorizing_report"] or revalidated_meta:
            authorizing_report = {
                "role": row["preflight_authorizing_report"] or "fresh_revalidation",
                "snapshot_kind": "preflight_report",
                "snapshot_id": (
                    revalidated_meta["snapshot_id"] if revalidated_meta else row["preflight_snapshot_id"]
                ),
                "sha256": (
                    revalidated_meta["sha256"] if revalidated_meta else row["preflight_report_sha256"]
                ),
                "generated_at": (
                    revalidated_meta["generated_at"] if revalidated_meta else row["preflight_generated_at"]
                ),
                "verification_mode": (
                    revalidated_meta["verification_mode"] if revalidated_meta
                    else row["preflight_original_verification_mode"]
                ),
            }
        if legacy_closed and legacy_trial_info and legacy_trial_info.get("valid"):
            experimental_state, experimental_state_label = "not_activated", "Aún no activado"
        elif state == "open":
            experimental_state, experimental_state_label = "open", "Abierto"
        elif state == "changed":
            experimental_state, experimental_state_label = "paused_changed", "Pausado por cambio de modelo/configuración"
        elif state == "closed":
            experimental_state, experimental_state_label = "closed", "Cerrado"
        elif state == "blocked" or (legacy_closed and state == "blocked"):
            experimental_state, experimental_state_label = "paused_blocked", "Pausado por bloqueo operativo"
        else:
            experimental_state, experimental_state_label = "not_activated", "Aún no activado"
        return dict(
            state=state, state_label=labels[state], status=status, db_status=status,
            experimental_state=experimental_state,
            experimental_state_label=experimental_state_label,
            legacy_trial=legacy_trial_info,
            preflight=preflight_info,
            experiment_id=row["experiment_id"],
            started_at=row["started_at"], ends_at=row["ends_at"],
            closed_at=row["closed_at"], close_reason=row["close_reason"],
            prediction_count=int(row["prediction_count"] or 0),
            data_snapshot_id=row["data_snapshot_id"],
            preflight_report_sha256=row["preflight_report_sha256"],
            preflight_generated_at=row["preflight_generated_at"],
            preflight_snapshot_id=row["preflight_snapshot_id"],
            activation_reason=row["activation_reason"],
            activated_at=row["activated_at"],
            preflight_original=original_meta,
            preflight_revalidated=revalidated_meta,
            preflight_authorizing_report=authorizing_report,
            preflight_original_sha256=row["preflight_original_sha256"],
            preflight_original_generated_at=row["preflight_original_generated_at"],
            preflight_original_verification_mode=row["preflight_original_verification_mode"],
            preflight_original_snapshot_id=row["preflight_original_snapshot_id"],
            preflight_revalidated_sha256=row["preflight_revalidated_sha256"],
            preflight_revalidated_generated_at=row["preflight_revalidated_generated_at"],
            preflight_revalidated_verification_mode=row["preflight_revalidated_verification_mode"],
            preflight_revalidated_snapshot_id=row["preflight_revalidated_snapshot_id"],
            fingerprint=row["fingerprint"], model_fingerprint=row["fingerprint"],
            day=day, days=config.TRIAL_DAYS, compatible=same, policy=row["policy"],
            closed=bool(state == "closed" or status == "closed"), open=state == "open",
            paused=state != "open", monetary_recommendations_paused=state != "open",
            preflight_required=state in ("not_started", "blocked") or legacy_closed,
            blocked=state == "blocked", blocked_reasons=list(state_reasons) if state == "blocked" else [],
            state_reasons=list(state_reasons), experimental=True, message=messages[state],
            record_kind="legacy_unidentified" if legacy_unidentified else (
                "modern_experiment" if identity_status == "identified" else "incomplete_identity"
            ),
            identity_status=identity_status,
            legacy_unidentified=bool(legacy_unidentified),
            legacy_closed=bool(legacy_closed),
            legacy_archive=legacy_archive_meta,
            close_kind=close_kind,
        )
