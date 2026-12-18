"""Explicit, atomic activation of a prospective frozen trial.

Usage (only after obtaining a READY preflight report):
    python tools/start_prospective_trial.py --activate \
        --preflight reports/preflight.json --reason "..."

The API lifespan, dashboard requests, refreshes and schedulers never call this
module. Activation revalidates the operator's report, preserves both the
original and fresh revalidation reports immutably, requires the decisive
provider check to be ``live`` + passed for operational activation, requires the
existing --rebaseline flow for a closed experiment, and writes the trial row
plus experiment_seed/preflight snapshots in a single SQLite transaction.

The explicit fixture-only route is ``activate_from_preflight(...,
fixture_test_mode=True, provider_probe=...)``; it is restricted to temporary
test databases under pytest and is never available through the CLI.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence
from urllib.parse import quote

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config
from storage.trial import _as_utc, _parse_iso, _provider_check, classify_trial_state
from tools.trial_preflight import (
    PREFLIGHT_MAX_AGE_SECONDS,
    build_preflight_report,
    canonical_report_sha256,
)
from utils.model_identity import model_fingerprint


class ActivationError(ValueError):
    """Explicit activation rejection; no trial writes are made."""

    def __init__(self, message: str, details: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.details = dict(details or {})


def _read_trial_row_readonly(db_path: Path) -> Optional[Dict[str, Any]]:
    if not db_path.is_file():
        return None
    try:
        uri = f"file:{quote(db_path.resolve().as_posix(), safe='/:')}?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
    except sqlite3.Error:
        return None
    try:
        tables = {
            str(row[0]) for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "trial_run" not in tables:
            return None
        row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        if row is None:
            return None
        record = dict(row)
        seed_present = None
        seed_kind = None
        if record.get("data_snapshot_id") not in (None, "") and "snapshots" in tables:
            seed = conn.execute(
                "SELECT kind FROM snapshots WHERE id=?", (record["data_snapshot_id"],)
            ).fetchone()
            seed_present = seed is not None
            seed_kind = seed["kind"] if seed else None
        record["_seed_present"] = seed_present
        record["_seed_kind"] = seed_kind
        return record
    except sqlite3.Error:
        return None
    finally:
        conn.close()


def _preflight_meta_from_record(record: Mapping[str, Any]) -> Dict[str, Any]:
    original = None
    if record.get("preflight_original_sha256") or record.get("preflight_original_snapshot_id"):
        original = {
            "role": "original_operator_report",
            "snapshot_kind": "preflight_report_original",
            "snapshot_id": record.get("preflight_original_snapshot_id"),
            "sha256": record.get("preflight_original_sha256"),
            "generated_at": record.get("preflight_original_generated_at"),
            "verification_mode": record.get("preflight_original_verification_mode"),
        }
    revalidated = None
    if record.get("preflight_revalidated_sha256") or record.get("preflight_revalidated_snapshot_id"):
        revalidated = {
            "role": "fresh_revalidation",
            "snapshot_kind": "preflight_report",
            "snapshot_id": record.get("preflight_revalidated_snapshot_id"),
            "sha256": record.get("preflight_revalidated_sha256"),
            "generated_at": record.get("preflight_revalidated_generated_at"),
            "verification_mode": record.get("preflight_revalidated_verification_mode"),
        }
    authorizing = None
    if record.get("preflight_authorizing_report") or revalidated:
        authorizing = {
            "role": record.get("preflight_authorizing_report") or "fresh_revalidation",
            "snapshot_kind": "preflight_report",
            "snapshot_id": (
                revalidated["snapshot_id"] if revalidated else record.get("preflight_snapshot_id")
            ),
            "sha256": (
                revalidated["sha256"] if revalidated else record.get("preflight_report_sha256")
            ),
            "generated_at": (
                revalidated["generated_at"] if revalidated
                else record.get("preflight_generated_at")
            ),
            "verification_mode": (
                revalidated["verification_mode"] if revalidated
                else record.get("preflight_original_verification_mode")
            ),
        }
    return {
        "preflight_original": original,
        "preflight_revalidated": revalidated,
        "preflight_authorizing_report": authorizing,
        "preflight_original_sha256": record.get("preflight_original_sha256"),
        "preflight_original_generated_at": record.get("preflight_original_generated_at"),
        "preflight_original_verification_mode": record.get("preflight_original_verification_mode"),
        "preflight_original_snapshot_id": record.get("preflight_original_snapshot_id"),
        "preflight_revalidated_sha256": record.get("preflight_revalidated_sha256"),
        "preflight_revalidated_generated_at": record.get("preflight_revalidated_generated_at"),
        "preflight_revalidated_verification_mode": record.get("preflight_revalidated_verification_mode"),
        "preflight_revalidated_snapshot_id": record.get("preflight_revalidated_snapshot_id"),
    }


def _readonly_trial_summary(db_path: Path, now: datetime) -> Optional[Dict[str, Any]]:
    record = _read_trial_row_readonly(db_path)
    if record is None:
        return None
    current_fp = model_fingerprint()
    state, reasons = classify_trial_state(
        record, now=now, current_fingerprint=current_fp,
        seed_present=record.get("_seed_present"), seed_kind=record.get("_seed_kind"),
    )
    start = _parse_iso(record.get("started_at"))
    day = 0
    if state in ("open", "closed") and start is not None:
        day = min(config.TRIAL_DAYS, max(1, (now - start).days + 1))
    labels = {
        "not_started": "Aún no iniciado", "open": "Abierto", "closed": "Cerrado",
        "changed": "Cambiado", "blocked": "Bloqueado",
    }
    return {
        "state": state,
        "state_label": labels.get(state, state),
        "status": record.get("status"),
        "db_status": record.get("status"),
        "experiment_id": record.get("experiment_id"),
        "started_at": record.get("started_at"),
        "ends_at": record.get("ends_at"),
        "closed_at": record.get("closed_at"),
        "close_reason": record.get("close_reason"),
        "prediction_count": int(record.get("prediction_count") or 0),
        "data_snapshot_id": record.get("data_snapshot_id"),
        "preflight_report_sha256": record.get("preflight_report_sha256"),
        "preflight_generated_at": record.get("preflight_generated_at"),
        "preflight_snapshot_id": record.get("preflight_snapshot_id"),
        "activation_reason": record.get("activation_reason"),
        "activated_at": record.get("activated_at"),
        **_preflight_meta_from_record(record),
        "fingerprint": record.get("fingerprint"),
        "model_fingerprint": record.get("model_fingerprint") or record.get("fingerprint"),
        "policy": record.get("policy"),
        "day": day,
        "days": config.TRIAL_DAYS,
        "compatible": record.get("fingerprint") == current_fp,
        "open": state == "open",
        "closed": state == "closed",
        "paused": state != "open",
        "monetary_recommendations_paused": state != "open",
        "blocked": state == "blocked",
        "blocked_reasons": reasons if state == "blocked" else [],
        "state_reasons": reasons,
        "preflight_required": state in ("not_started", "blocked"),
        "experimental": True,
        "message": (
            "Prueba experimental abierta: ventaja aún no demostrada"
            if state == "open" else "Estado experimental fuera de ventana activa"
        ),
    }


def _validate_report_basic(
    report: Mapping[str, Any],
    *,
    now: datetime,
    current_fp: str,
    max_age_seconds: float,
) -> Dict[str, Any]:
    if not isinstance(report, Mapping):
        raise ActivationError("preflight_report_invalid_type")
    if report.get("verdict") != "READY":
        raise ActivationError("preflight_verdict_not_ready")
    if report.get("db_selected_explicitly") is not True:
        raise ActivationError("preflight_database_not_explicitly_selected")
    if report.get("secrets_included") not in (False, None):
        raise ActivationError("preflight_report_contains_secrets_flag")
    report_db = report.get("db_path")
    if not report_db:
        raise ActivationError("preflight_db_path_missing")
    if report.get("fingerprint") != current_fp:
        raise ActivationError("preflight_fingerprint_changed")
    if report.get("model_version") != config.VERSION:
        raise ActivationError("preflight_version_changed")
    if report.get("policy") != config.MODEL_POLICY:
        raise ActivationError("preflight_policy_changed")
    proposed = report.get("proposed_window") if isinstance(report.get("proposed_window"), Mapping) else {}
    if int(proposed.get("days") or 0) != int(config.TRIAL_DAYS) or int(config.TRIAL_DAYS) != 14:
        raise ActivationError("preflight_window_not_14_days")
    if proposed.get("fingerprint") and proposed.get("fingerprint") != current_fp:
        raise ActivationError("preflight_window_fingerprint_changed")
    generated = _parse_iso(report.get("generated_at"))
    if generated is None:
        raise ActivationError("preflight_generated_at_invalid")
    age = (now - generated).total_seconds()
    if age < -60:
        raise ActivationError("preflight_generated_at_in_future")
    if age > float(max_age_seconds):
        raise ActivationError("preflight_stale")
    checks = report.get("checks")
    if not isinstance(checks, list) or not checks:
        raise ActivationError("preflight_checks_missing")
    for check in checks:
        if not isinstance(check, Mapping):
            raise ActivationError("preflight_check_invalid")
        if check.get("required", True) and check.get("status") != "passed":
            raise ActivationError(f"preflight_check_not_passed:{check.get('id')}")
    summary = report.get("summary") if isinstance(report.get("summary"), Mapping) else {}
    if summary.get("local_ready") is not True or summary.get("providers_ready") is not True:
        raise ActivationError("preflight_summary_not_ready")
    return {
        "generated_at": generated,
        "age_seconds": round(age, 2),
        "report_db_path": str(Path(report_db).resolve()),
        "proposed_window": dict(proposed),
    }


def _provider_metadata(report: Mapping[str, Any]) -> Dict[str, Any]:
    check = _provider_check(dict(report))
    details = next(
        (
            c.get("details") or {}
            for c in (report.get("checks") or [])
            if isinstance(c, Mapping)
            and c.get("id") == "providers.r8_nba_espn_comparable_final"
        ),
        {},
    )
    mode = (
        (details or {}).get("verification_mode")
        or check.get("verification_mode")
        or ((report.get("summary") or {}).get("real_providers") or {}).get("verification_mode")
    )
    return {
        "id": "providers.r8_nba_espn_comparable_final",
        "status": check.get("status"),
        "verification_mode": mode,
        "live_verified": bool(check.get("status") == "passed" and mode == "live"),
        "reason": next(
            (
                c.get("reason")
                for c in (report.get("checks") or [])
                if isinstance(c, Mapping)
                and c.get("id") == "providers.r8_nba_espn_comparable_final"
            ),
            None,
        ),
    }


def _enforce_fixture_test_guard(selected_db: Path, provider_probe: Optional[Callable]) -> None:
    if provider_probe is None:
        raise ActivationError("fixture_test_mode_requires_explicit_provider_probe")
    if not os.environ.get("PYTEST_CURRENT_TEST"):
        raise ActivationError("fixture_test_mode_only_allowed_under_pytest")
    normalized = str(selected_db).replace("\\", "/").lower()
    temporary_markers = ("test_tmp", "/tmp/", "/temp/", "pytest", "/temporary/")
    if not any(marker in normalized for marker in temporary_markers):
        raise ActivationError("fixture_test_mode_requires_temporary_test_database")


def activate_from_preflight(
    preflight_path: str | Path,
    reason: str,
    *,
    db_path: Optional[str | Path] = None,
    now: Optional[datetime] = None,
    provider_probe: Optional[Callable[[datetime], Mapping[str, Any]]] = None,
    max_age_seconds: float = PREFLIGHT_MAX_AGE_SECONDS,
    fixture_test_mode: bool = False,
) -> Dict[str, Any]:
    """Validate a READY preflight report and atomically activate the trial.

    Operational activation (default) requires the decisive provider check in
    BOTH the original report and fresh revalidation to be ``passed`` and
    ``live``. Fixture reports cannot authorize a real trial. The explicit
    ``fixture_test_mode=True`` route is restricted to pytest temporary DBs and
    requires an injected provider probe.
    """
    reason_text = str(reason or "").strip()
    if not reason_text:
        raise ActivationError("activation_reason_required")
    report_path = Path(preflight_path)
    if not report_path.is_file():
        raise ActivationError("preflight_report_file_missing")
    try:
        report = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ActivationError("preflight_report_unreadable_json") from exc
    if not isinstance(report, dict):
        raise ActivationError("preflight_report_invalid_type")
    now = _as_utc(now or datetime.now(timezone.utc))
    current_fp = model_fingerprint()
    report_hash = canonical_report_sha256(report)
    report_db = report.get("db_path")
    if not report_db:
        raise ActivationError("preflight_db_path_missing")
    selected_db = Path(db_path).resolve() if db_path else Path(report_db).resolve()
    if selected_db != Path(report_db).resolve():
        raise ActivationError("preflight_db_path_mismatch")
    if fixture_test_mode:
        _enforce_fixture_test_guard(selected_db, provider_probe)

    # Idempotent replay: same original operator report + reason while trial is
    # open returns the existing trial unchanged (no duplicate/extend/writes).
    existing = _read_trial_row_readonly(selected_db)
    if existing is not None and str(existing.get("status") or "open") == "open":
        stored_original_hash = (
            existing.get("preflight_original_sha256")
            or existing.get("preflight_report_sha256")
        )
        same_request = (
            stored_original_hash == report_hash
            and existing.get("activation_reason") == reason_text
            and existing.get("fingerprint") == current_fp
            and existing.get("policy") == str(report.get("policy") or config.MODEL_POLICY)
            and report.get("verdict") == "READY"
        )
        if same_request:
            if existing.get("preflight_original_verification_mode") == "fixture" and not fixture_test_mode:
                raise ActivationError("fixture_test_trial_replay_requires_fixture_test_mode")
            trial = _readonly_trial_summary(selected_db, now)
            return {
                "ok": True,
                "activated": False,
                "idempotent_replay": True,
                "preflight_report_sha256": trial.get("preflight_report_sha256"),
                "preflight_original_sha256": report_hash,
                "preflight_revalidated_sha256": trial.get("preflight_revalidated_sha256"),
                "preflight_generated_at": report.get("generated_at"),
                "revalidated_at": now.isoformat(),
                "reason": reason_text,
                "experiment_id": trial.get("experiment_id"),
                "window": {
                    "started_at": trial.get("started_at"),
                    "ends_at": trial.get("ends_at"),
                    "days": config.TRIAL_DAYS,
                },
                "fingerprint": trial.get("fingerprint"),
                "policy": trial.get("policy"),
                "activation_reason": reason_text,
                "activated_at": trial.get("activated_at"),
                "preflight_original": trial.get("preflight_original"),
                "preflight_revalidated": trial.get("preflight_revalidated"),
                "preflight_authorizing_report": trial.get("preflight_authorizing_report"),
                "preflight_probe_mode": (
                    (trial.get("preflight_revalidated") or {}).get("verification_mode")
                ),
                "fixture_test_mode": bool(fixture_test_mode),
                "trial": trial,
            }
        raise ActivationError("experiment_already_open")

    _validate_report_basic(
        report, now=now, current_fp=current_fp, max_age_seconds=max_age_seconds,
    )
    original_provider = _provider_metadata(report)
    if original_provider["status"] != "passed":
        raise ActivationError(
            "preflight_original_provider_check_not_passed",
            {"provider_check": original_provider, "operational_activation": not fixture_test_mode},
        )
    if not fixture_test_mode and not original_provider["live_verified"]:
        raise ActivationError(
            "preflight_original_not_live_verified",
            {
                "provider_check": original_provider,
                "required_mode": "live",
                "operational_activation": True,
            },
        )
    if fixture_test_mode and original_provider["verification_mode"] not in ("live", "fixture"):
        raise ActivationError(
            "preflight_original_invalid_test_verification_mode",
            {"provider_check": original_provider, "fixture_test_mode": True},
        )

    fresh = build_preflight_report(
        selected_db, db_selected_explicitly=True, now=now, provider_probe=provider_probe,
    )
    fresh_summary = fresh.get("summary") or {}
    if fresh.get("verdict") != "READY":
        reasons = ";".join(fresh.get("blocking_reasons") or [])[:500]
        raise ActivationError(
            "preflight_revalidation_failed:" + (reasons or "blocked"),
            {
                "revalidation_report": fresh,
                "revalidation_summary": fresh_summary,
                "revalidation_provider_check": fresh.get("decisive_provider_check"),
                "blocking_reasons": list(fresh.get("blocking_reasons") or []),
            },
        )
    if fresh.get("fingerprint") != current_fp:
        raise ActivationError(
            "preflight_fingerprint_changed_during_revalidation",
            {"revalidation_report": fresh, "revalidation_summary": fresh_summary},
        )
    if fresh.get("model_version") != config.VERSION or fresh.get("policy") != config.MODEL_POLICY:
        raise ActivationError(
            "preflight_identity_changed_during_revalidation",
            {"revalidation_report": fresh, "revalidation_summary": fresh_summary},
        )
    if Path(str(fresh.get("db_path"))).resolve() != selected_db:
        raise ActivationError(
            "preflight_db_path_changed_during_revalidation",
            {"revalidation_report": fresh, "revalidation_summary": fresh_summary},
        )
    fresh_proposed = fresh.get("proposed_window") or {}
    if int(fresh_proposed.get("days") or 0) != int(config.TRIAL_DAYS) or int(config.TRIAL_DAYS) != 14:
        raise ActivationError(
            "preflight_window_changed_during_revalidation",
            {"revalidation_report": fresh, "revalidation_summary": fresh_summary},
        )
    fresh_provider = _provider_metadata(fresh)
    if fresh_provider["status"] != "passed":
        raise ActivationError(
            "preflight_revalidation_provider_check_not_passed",
            {
                "revalidation_report": fresh,
                "provider_check": fresh_provider,
                "operational_activation": not fixture_test_mode,
            },
        )
    if not fixture_test_mode and not fresh_provider["live_verified"]:
        raise ActivationError(
            "preflight_revalidation_not_live_verified",
            {
                "revalidation_report": fresh,
                "provider_check": fresh_provider,
                "required_mode": "live",
                "operational_activation": True,
            },
        )
    if fixture_test_mode and fresh_provider["verification_mode"] not in ("live", "fixture"):
        raise ActivationError(
            "preflight_revalidation_invalid_test_verification_mode",
            {"revalidation_report": fresh, "provider_check": fresh_provider},
        )
    fresh_generated = _parse_iso(fresh.get("generated_at"))
    if fresh_generated is None:
        raise ActivationError("preflight_revalidation_timestamp_invalid",
                              {"revalidation_report": fresh})
    fresh_age = (now - fresh_generated).total_seconds()
    if fresh_age < -60 or fresh_age > float(max_age_seconds):
        raise ActivationError(
            "preflight_revalidation_stale",
            {"age_seconds": round(fresh_age, 2), "max_age_seconds": max_age_seconds,
             "revalidation_report": fresh},
        )

    fresh_hash = canonical_report_sha256(fresh)
    from storage.db import Database
    try:
        database = Database(str(selected_db))
        trial = database.activate_experiment(
            report, fresh, reason_text,
            preflight_original_sha256=report_hash,
            preflight_revalidated_sha256=fresh_hash,
            now=now,
            test_fixture_mode=fixture_test_mode,
        )
    except ActivationError:
        raise
    except Exception as exc:
        raise ActivationError(f"activation_failed_rollback:{type(exc).__name__}:{exc}") from exc
    replay = bool(trial.get("idempotent_replay"))
    authorizing = trial.get("preflight_authorizing_report") or {}
    return {
        "ok": True,
        "activated": not replay,
        "idempotent_replay": replay,
        "preflight_report_sha256": fresh_hash,
        "preflight_original_sha256": report_hash,
        "preflight_revalidated_sha256": fresh_hash,
        "preflight_generated_at": report.get("generated_at"),
        "preflight_revalidated_generated_at": fresh.get("generated_at"),
        "revalidated_at": now.isoformat(),
        "reason": reason_text,
        "experiment_id": trial.get("experiment_id"),
        "window": {
            "started_at": trial.get("started_at"),
            "ends_at": trial.get("ends_at"),
            "days": config.TRIAL_DAYS,
        },
        "fingerprint": trial.get("fingerprint"),
        "policy": trial.get("policy"),
        "activation_reason": reason_text,
        "activated_at": trial.get("activated_at"),
        "preflight_original": trial.get("preflight_original"),
        "preflight_revalidated": trial.get("preflight_revalidated"),
        "preflight_authorizing_report": authorizing,
        "preflight_original_probe_mode": original_provider.get("verification_mode"),
        "preflight_revalidation_probe_mode": fresh_provider.get("verification_mode"),
        "preflight_probe_mode": fresh_provider.get("verification_mode"),
        "fixture_test_mode": bool(fixture_test_mode),
        "trial": trial,
    }


def render_activation_markdown(result: Mapping[str, Any]) -> str:
    if not result.get("ok"):
        return "# Activación rechazada\n\n" + f"- Error: `{result.get('error')}`\n- Motivo: `{result.get('reason')}`\n"
    original = result.get("preflight_original") or {}
    revalidated = result.get("preflight_revalidated") or {}
    authorizing = result.get("preflight_authorizing_report") or {}
    lines = [
        "# Activación explícita de experimento prospectivo",
        "",
        f"- Resultado: **{'READY / activado' if result.get('activated') else 'replay idempotente sin cambios'}**",
        f"- `experiment_id`: `{result.get('experiment_id')}`",
        f"- Ventana exacta: `{result['window']['started_at']}` → `{result['window']['ends_at']}` ({result['window']['days']} días)",
        f"- Fingerprint: `{result.get('fingerprint')}`",
        f"- Política: `{result.get('policy')}`",
        f"- Motivo: {result.get('reason')}",
        f"- Reporte original (SHA-256): `{original.get('sha256')}` · modo `{original.get('verification_mode')}` · snapshot `{original.get('snapshot_id')}`",
        f"- Revalidación fresca (SHA-256): `{revalidated.get('sha256')}` · modo `{revalidated.get('verification_mode')}` · snapshot `{revalidated.get('snapshot_id')}`",
        f"- Reporte que autoriza: `{authorizing.get('role')}` · SHA-256 `{authorizing.get('sha256')}` · snapshot `{authorizing.get('snapshot_id')}`",
        f"- Revalidado (UTC): `{result.get('revalidated_at')}`",
        f"- Modo de fixtures de prueba: `{result.get('fixture_test_mode')}`",
        "",
        "> La activación solo pudo ocurrir con `--activate`, preflight original + revalidación fresca y transacción atómica. No se ejecutaron apuestas ni operaciones financieras.",
        "",
    ]
    return "\n".join(lines)


def _public_rejection_details(details: Mapping[str, Any]) -> Dict[str, Any]:
    safe = {}
    for key in (
        "provider_check", "required_mode", "operational_activation", "blocking_reasons",
        "revalidation_summary", "revalidation_provider_check", "age_seconds",
        "max_age_seconds", "fixture_test_mode",
    ):
        if key in details:
            safe[key] = details[key]
    return safe


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Activación explícita de trial prospectivo congelado")
    parser.add_argument("--activate", action="store_true", help="Confirma la activación explícita")
    parser.add_argument("--preflight", required=True, help="Reporte JSON READY de tools/trial_preflight.py")
    parser.add_argument("--reason", required=True, help="Motivo auditable de activación")
    parser.add_argument("--db", default=None, help="DB seleccionada (debe coincidir con el reporte)")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO para pruebas reproducibles")
    parser.add_argument("--max-age-seconds", type=int, default=PREFLIGHT_MAX_AGE_SECONDS)
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--output", default=None)
    args = parser.parse_args(argv)
    if not args.activate:
        parser.error("La activación requiere --activate explícito; arrancar la API o refrescar nunca inicia un trial")
    now = _as_utc(args.now) if args.now else datetime.now(timezone.utc)
    try:
        result = activate_from_preflight(
            args.preflight, args.reason, db_path=args.db, now=now,
            max_age_seconds=args.max_age_seconds,
        )
    except ActivationError as exc:
        payload = {
            "ok": False,
            "activated": False,
            "idempotent_replay": False,
            "error": "activation_rejected",
            "reason": str(exc),
            "details": _public_rejection_details(exc.details),
        }
        text = json.dumps(payload, indent=2, ensure_ascii=False)
        if args.output:
            Path(args.output).write_text(text, encoding="utf-8")
        else:
            sys.stdout.write(text)
        return 1
    text = render_activation_markdown(result) if args.format == "markdown" else json.dumps(
        result, indent=2, ensure_ascii=False
    )
    if args.output:
        out = Path(args.output).resolve()
        if result.get("ok") and args.db and out == Path(args.db).resolve():
            raise SystemExit("--output no puede ser la base de datos")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
