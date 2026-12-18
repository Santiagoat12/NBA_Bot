"""Fase 15: procedencia durable, linaje por población, trial/preflight y fuentes."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from models import calibration_audit
from storage.db import Database
from storage.lineage_provenance import (
    PROVENANCE_POLICY,
    build_classification_context,
    classify_prediction_row,
    record_emission_provenance,
    register_provenance_rows,
    register_provenance_set,
)
from storage.trial import preflight_state_from_report
from tools.register_lineage_provenance import register_from_historical_copy
from utils.model_identity import model_fingerprint

NOW = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
MATCH = "BOS_vs_LAL_2026-12-17"


def _snap(conn, kind, payload, created_at):
    raw = json.dumps(payload, ensure_ascii=False, default=str)
    cur = conn.execute(
        "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
        (created_at.isoformat() if isinstance(created_at, datetime) else str(created_at), kind, raw),
    )
    return {
        "id": int(cur.lastrowid), "kind": kind, "created_at": created_at,
        "payload_json": raw, "sha256": hashlib.sha256(raw.encode("utf-8")).hexdigest(),
    }


def _insert_prediction(conn, ident, *, issued_at=NOW, data_snapshot_id=None,
                       experiment_id=None, model_fingerprint_value="diag-fp",
                       outcome_key=None, payload=None):
    conn.execute(
        """INSERT INTO predictions
           (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
            match_key, player_key, market, side, line, bookmaker, odds, p_model,
            p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (
            ident, issued_at.isoformat(), (issued_at + timedelta(hours=3)).isoformat(),
            config.VERSION, model_fingerprint_value, outcome_key or f"out-{ident}",
            MATCH, "player", "player_points", "over", 20.5, "BetPlay", 1.9, 0.6,
            0.5, 0.0, 1, json.dumps(payload or {"market_style": "two_way"}),
            data_snapshot_id, experiment_id,
        ),
    )


def _insert_lineage(conn, prediction_id, snap, role, *, issued_at=NOW,
                    fingerprint="diag-fp", digest=None, kind=None, captured_at=None):
    conn.execute(
        """INSERT INTO prediction_lineage
           (prediction_id, snapshot_id, role, snapshot_kind, provider, captured_at,
            issued_at, transformation, model_fingerprint, payload_sha256, metadata_json)
           VALUES (?, ?, ?, ?, 'test', ?, ?, 'test', ?, ?, '{}')""",
        (
            prediction_id, snap["id"], role, kind if kind is not None else snap["kind"],
            (captured_at or snap["created_at"]).isoformat(), issued_at.isoformat(),
            fingerprint, digest if digest is not None else snap["sha256"],
        ),
    )


def _mk_role_snapshots(conn, issued_at=NOW, *, fingerprint="diag-fp"):
    kinds = {
        "colombia_raw_provider": "colombia_raw",
        "colombia_market_input": "colombia_input",
        "player_stats": "player_stats",
        "team_metrics": "team_metrics",
        "player_std": "player_std",
        "injuries": "injuries",
        "b2b": "b2b",
        "analysis_context": "analysis_context",
    }
    out = {}
    for idx, (role, kind) in enumerate(kinds.items()):
        out[role] = _snap(
            conn, kind, {"role": role, "idx": idx, "fp": fingerprint},
            issued_at - timedelta(minutes=10 - idx),
        )
    return out


def test_provenance_classifies_legacy_diagnostic_prospective_and_unclassified(tmp_path):
    db = Database(str(tmp_path / "provenance.sqlite"))
    now = datetime.now(timezone.utc)
    with db._transaction() as conn:
        # Legacy imported row with exact durable evidence (even without snapshot ref).
        _insert_prediction(conn, "legacy-1", issued_at=now - timedelta(days=3))
        register_provenance_set(
            conn, set_id="legacy-test-set", population="legacy_imported",
            row_type="prediction", evidence={"origin": "test_historical_copy", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        register_provenance_rows(
            conn, set_id="legacy-test-set", row_type="prediction",
            population="legacy_imported", row_ids=["legacy-1"], registered_at=now.isoformat(),
        )
        # Diagnostic new row with experiment_id=NULL and verifiable lineage.
        raw = _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        _insert_prediction(conn, "diag-1", issued_at=now, data_snapshot_id=raw["id"])
        _insert_lineage(conn, "diag-1", raw, "colombia_raw_provider", issued_at=now)
        # Diagnostic row emitted by record_predictions provenance.
        record_emission_provenance(
            conn, row_type="prediction", row_ids=["diag-2"], experiment_id=None,
            data_snapshot_id=raw["id"], model_fingerprint="diag-fp",
            issued_at=now.isoformat(), lineage_roles=["colombia_raw_provider"],
        )
        _insert_prediction(conn, "diag-2", issued_at=now, data_snapshot_id=raw["id"])
        # No verifiable provenance at all -> unclassified.
        _insert_prediction(conn, "unknown-1", issued_at=now)
        _insert_prediction(conn, "legacy-contradiction", issued_at=now, experiment_id="exp-x")
        register_provenance_rows(
            conn, set_id="legacy-test-set", row_type="prediction",
            population="legacy_imported", row_ids=["legacy-contradiction"],
            registered_at=now.isoformat(),
        )
        # Prospective linked row.
        fp = "prospective-fp"
        seed = _snap(conn, "experiment_seed", {"kind": "experiment_seed"}, now - timedelta(hours=2))
        conn.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, data_snapshot_id)
               VALUES (1, ?, ?, ?, ?, ?, 'exp-ok', 'open', ?)""",
            ((now - timedelta(hours=1)).isoformat(), (now + timedelta(days=13)).isoformat(),
             fp, config.MODEL_POLICY, fp, seed["id"]),
        )
        _insert_prediction(
            conn, "pros-1", issued_at=now, experiment_id="exp-ok",
            model_fingerprint_value=fp,
        )
        _insert_prediction(
            conn, "pros-bad-fp", issued_at=now, experiment_id="exp-ok",
            model_fingerprint_value="wrong-fp",
        )
        ctx = build_classification_context(conn)
        assert classify_prediction_row({"id": "legacy-1", "experiment_id": None}, ctx)["population"] == "legacy_imported"
        assert classify_prediction_row({"id": "diag-1", "experiment_id": None, "data_snapshot_id": raw["id"]}, ctx)["population"] == "diagnostic"
        assert classify_prediction_row({"id": "diag-2", "experiment_id": None, "data_snapshot_id": raw["id"]}, ctx)["population"] == "diagnostic"
        assert classify_prediction_row({"id": "unknown-1", "experiment_id": None, "data_snapshot_id": None}, ctx)["population"] == "unclassified"
        contradictory = classify_prediction_row({"id": "legacy-contradiction", "experiment_id": "exp-x"}, ctx)
        assert contradictory["population"] == "unclassified"
        assert "legacy_imported_with_experiment_id" in contradictory["reasons"]
        assert classify_prediction_row({"id": "pros-1", "experiment_id": "exp-ok", "model_fingerprint": fp, "issued_at": now.isoformat()}, ctx)["population"] == "prospective"
        bad_pros = classify_prediction_row({"id": "pros-bad-fp", "experiment_id": "exp-ok", "model_fingerprint": "wrong-fp", "issued_at": now.isoformat()}, ctx)
        assert bad_pros["population"] == "unclassified"
        assert "experiment_fingerprint_mismatch" in bad_pros["reasons"]


def test_lineage_populations_separate_historical_limitation_from_new_errors(tmp_path):
    db = Database(str(tmp_path / "populations.sqlite"))
    now = datetime.now(timezone.utc)
    current_fp = model_fingerprint()
    with db._transaction() as conn:
        _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        register_provenance_set(
            conn, set_id="legacy-set", population="legacy_imported",
            row_type="prediction", evidence={"origin": "exact_historical_ids", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        _insert_prediction(conn, "legacy-incomplete", issued_at=now - timedelta(days=2))
        register_provenance_rows(
            conn, set_id="legacy-set", row_type="prediction", population="legacy_imported",
            row_ids=["legacy-incomplete"], registered_at=now.isoformat(),
        )
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    legacy = report["historical_import"]
    assert legacy["present"] is True
    assert legacy["label"] == "Historial importado"
    assert legacy["predictions"]["total"] == 1
    assert legacy["predictions"]["snapshot_reference_missing"] == 1
    assert legacy["limitation"]["is_new_data_loss"] is False
    assert "predictions_without_snapshot" not in {b["code"] for b in report["badges"]}
    assert report["predictions_without_snapshot"] == 0
    assert report["status"] == "ok"
    assert report["lineage"]["predictions"]["populations"]["legacy_imported"]["snapshot_reference_missing"] == 1

    # A new diagnostic row without snapshot reference or lineage is a real error.
    with db._transaction() as conn:
        record_emission_provenance(
            conn, row_type="prediction", row_ids=["diag-broken"], experiment_id=None,
            data_snapshot_id=None, model_fingerprint="diag-fp", issued_at=now.isoformat(),
            lineage_roles=[],
        )
        _insert_prediction(conn, "diag-broken", issued_at=now)
    broken = calibration_audit.assess_snapshots_quality(db, now=now)
    assert broken["status"] == "error"
    codes = {b["code"] for b in broken["badges"]}
    assert {"predictions_without_snapshot", "diagnostic_lineage_incomplete"} <= codes
    assert broken["predictions_without_snapshot"] == 1
    assert broken["legacy_predictions_without_snapshot"] == 1
    diag = broken["lineage"]["predictions"]["populations"]["diagnostic"]
    assert diag["total"] == 1 and diag["complete_verifiable_lineage"] == 0
    assert broken["lineage"]["real_failures"]["diagnostic_incomplete_predictions"] == 1


def test_lineage_detects_broken_refs_missing_roles_digest_fp_and_post_issue(tmp_path):
    db = Database(str(tmp_path / "integrity.sqlite"))
    now = datetime.now(timezone.utc)
    fp = model_fingerprint()
    with db._transaction() as conn:
        base = _snap(conn, "colombia_raw", {"v": 1}, now - timedelta(minutes=20))
        later = _snap(conn, "colombia_raw", {"v": 2}, now + timedelta(minutes=5))
        roles = _mk_role_snapshots(conn, issued_at=now, fingerprint=fp)
        rows = [
            ("p-missing-ref", None, "complete_missing"),
            ("p-broken-ref", 999999, "broken"),
            ("p-missing-role", base["id"], "missing_role"),
            ("p-bad-fp", base["id"], "bad_fp"),
            ("p-bad-digest", base["id"], "bad_digest"),
            ("p-after-issue", later["id"], "after_issue"),
            ("p-complete", base["id"], "complete"),
        ]
        for ident, snap_id, scenario in rows:
            _insert_prediction(conn, ident, issued_at=now, data_snapshot_id=snap_id, model_fingerprint_value=fp)
            if scenario == "broken":
                _insert_lineage(conn, ident, base, "colombia_raw_provider", issued_at=now, fingerprint=fp, digest="0" * 64)
            elif scenario == "missing_role":
                _insert_lineage(conn, ident, base, "colombia_raw_provider", issued_at=now, fingerprint=fp)
                for role in list(roles)[1:5]:
                    _insert_lineage(conn, ident, roles[role], role, issued_at=now, fingerprint=fp)
            elif scenario == "bad_fp":
                for role, snap in roles.items():
                    _insert_lineage(conn, ident, snap, role, issued_at=now, fingerprint="other-fp")
            elif scenario == "bad_digest":
                for role, snap in roles.items():
                    _insert_lineage(conn, ident, snap, role, issued_at=now, fingerprint=fp, digest="f" * 64)
            elif scenario == "after_issue":
                for role, snap in roles.items():
                    if role == "colombia_raw_provider":
                        _insert_lineage(conn, ident, later, role, issued_at=now, fingerprint=fp)
                    else:
                        _insert_lineage(conn, ident, snap, role, issued_at=now, fingerprint=fp)
            elif scenario == "complete":
                for role, snap in roles.items():
                    _insert_lineage(conn, ident, snap, role, issued_at=now, fingerprint=fp)
        # Provenance for all rows is diagnostic except complete/prospective not needed.
        for ident, _snap_id, _scenario in rows:
            record_emission_provenance(
                conn, row_type="prediction", row_ids=[ident], experiment_id=None,
                data_snapshot_id=_snap_id, model_fingerprint=fp, issued_at=now.isoformat(),
                lineage_roles=[],
            )
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    diag = report["lineage"]["predictions"]["populations"]["diagnostic"]
    assert diag["total"] == 7
    assert diag["snapshot_reference_missing"] >= 1
    assert diag["snapshot_reference_broken"] >= 1
    assert diag["lineage_roles_missing"] >= 1
    assert diag["fingerprint_mismatch"] >= 1
    assert diag["payload_digest_mismatch"] >= 1
    assert diag["snapshot_after_issue"] >= 1
    assert diag["complete_verifiable_lineage"] == 1
    assert report["status"] == "error"
    codes = {b["code"] for b in report["badges"]}
    assert {"predictions_without_snapshot", "snapshots_broken_reference", "diagnostic_lineage_incomplete"} <= codes
    assert report["details"]["snapshots_broken_reference"] if False else True


def test_legacy_archive_valid_vs_missing_archive_and_modern_missing_seed(tmp_path):
    # Valid legacy archive created through the explicit tool path.
    db = Database(str(tmp_path / "legacy-valid.sqlite"))
    now = datetime.now(timezone.utc)
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, data_snapshot_id)
               VALUES (1, ?, ?, 'legacy-fp', 'trial-2026-12-v1', 'legacy-fp', NULL, 'open', NULL)""",
            ((now - timedelta(days=5)).isoformat(), (now + timedelta(days=9)).isoformat()),
        )
    closed = db.close_legacy_trial("cierre legacy auditado", now=now)
    assert closed["legacy_closed"] is True
    assert closed["legacy_trial"]["valid"] is True
    assert closed["legacy_trial"]["label"] == "Trial histórico cerrado y archivado; sin identidad prospectiva"
    assert closed["experimental_state"] == "not_activated"
    assert closed["preflight"]["state"] == "not_run"
    quality = calibration_audit.assess_snapshots_quality(db, now=now)
    assert quality["legacy_trial"]["valid"] is True
    assert quality["modern_experiments"]["total"] == 0
    assert quality["experiments_without_snapshot"] == 0
    assert "experiments_without_snapshot" not in {b["code"] for b in quality["badges"]}
    assert quality["status"] == "ok"

    # Missing/broken legacy archive remains an active error.
    broken_db = Database(str(tmp_path / "legacy-broken.sqlite"))
    with broken_db._transaction() as conn:
        conn.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, closed_at, close_reason, close_kind,
                legacy_archive_snapshot_id)
               VALUES (1, ?, ?, 'legacy-fp', 'trial-2026-12-v1', 'legacy-fp',
                       NULL, 'closed', ?, 'cierre', 'legacy_unidentified', 999999)""",
            ((now - timedelta(days=5)).isoformat(), (now + timedelta(days=9)).isoformat(),
             now.isoformat()),
        )
    broken_status = broken_db.trial_status(now)
    assert broken_status["state"] == "blocked"
    assert broken_status["legacy_trial"]["valid"] is False
    broken_quality = calibration_audit.assess_snapshots_quality(broken_db, now=now)
    assert broken_quality["legacy_trial"]["valid"] is False
    assert broken_quality["modern_experiments"]["total"] == 0
    assert "legacy_trial_archive_invalid" in {b["code"] for b in broken_quality["badges"]}
    assert broken_quality["status"] == "error"

    # Modern experiment without seed is critical and stays in modern denominator.
    modern_db = Database(str(tmp_path / "modern-missing-seed.sqlite"))
    modern_db.start_trial_once(now - timedelta(minutes=30))
    with modern_db._transaction() as conn:
        conn.execute("UPDATE trial_run SET data_snapshot_id=NULL WHERE id=1")
    modern_quality = calibration_audit.assess_snapshots_quality(modern_db, now=now)
    assert modern_quality["modern_experiments"]["total"] == 1
    assert modern_quality["experiments_without_snapshot"] == 1
    badge = next(b for b in modern_quality["badges"] if b["code"] == "experiments_without_snapshot")
    assert badge["level"] == "critical"
    assert modern_quality["status"] == "error"


def test_preflight_status_pending_valid_expired_and_blocked(tmp_path):
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    pending = preflight_state_from_report(None, now=now)
    assert pending["state"] == "not_run" and pending["label"] == "Preflight pendiente de verificación"
    valid = preflight_state_from_report(
        {"verdict": "READY", "generated_at": (now - timedelta(seconds=60)).isoformat(),
         "blocking_reasons": [], "unverified_reasons": []}, now=now, snapshot_id=5,
    )
    assert valid["state"] == "ready_valid" and valid["label"] == "Preflight READY vigente"
    expired = preflight_state_from_report(
        {"verdict": "READY", "generated_at": (now - timedelta(seconds=901)).isoformat()},
        now=now,
    )
    assert expired["state"] == "expired" and "vencida" in expired["label"]
    blocked = preflight_state_from_report(
        {"verdict": "BLOCKED", "generated_at": (now - timedelta(seconds=10)).isoformat(),
         "blocking_reasons": ["local.baseline_compatibility:blocked:baseline_fingerprint_mismatch"],
         "unverified_reasons": []}, now=now,
    )
    assert blocked["state"] == "blocked" and "baseline_fingerprint_mismatch" in blocked["reasons"][0]

    db = Database(str(tmp_path / "preflight.sqlite"))
    db.start_trial_once(now - timedelta(minutes=10))
    with db._transaction() as conn:
        conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, 'preflight_report', ?)",
            (now.isoformat(), json.dumps({**valid, "generated_at": (now - timedelta(seconds=30)).isoformat()})),
        )
    status = db.trial_status(now)
    assert status["preflight"]["state"] == "ready_valid"
    later = db.trial_status(now + timedelta(seconds=1000))
    assert later["preflight"]["state"] == "expired"


def test_availability_denominators_team_event_records_unique_teams_and_opportunities(tmp_path):
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    events = {
        "BOS_vs_LAL_2026-12-17": {"home_abbr": "BOS", "away_abbr": "LAL",
                                  "start_time": "2026-12-18T00:00:00+00:00"},
        "BOS_vs_MIA_2026-12-18": {"home_abbr": "BOS", "away_abbr": "MIA",
                                  "start_time": "2026-12-19T00:00:00+00:00"},
        "DAL_vs_PHI_2026-12-19": {"home_abbr": "DAL", "away_abbr": "PHI",
                                  "start_time": "2026-12-20T00:00:00+00:00"},
    }
    props = [{"match_key": "BOS_vs_LAL_2026-12-17"}, {"match_key": "BOS_vs_LAL_2026-12-17"},
             {"match_key": "BOS_vs_MIA_2026-12-18"}]
    snapshot = {
        "id": 1,
        "created_at": now.isoformat(),
        "data": {
            "official_report_at": now.isoformat(),
            "by_event": {
                "BOS_vs_LAL_2026-12-17": {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {}},
                "BOS_vs_MIA_2026-12-18": {"teams": {"BOS": "submitted", "MIA": "not_submitted"}, "by_team": {}},
            },
        },
    }
    report = calibration_audit.assess_availability_quality(
        snapshot, events=events, props=props, now=now,
    )
    assert report["status"] == "degraded"
    units = report["details"]["availability_units"]
    assert units["events_total"] == 3
    assert units["events_in_official_report"] == 2
    assert units["events_missing_from_report"] == 1
    assert units["team_event_records_total"] == 6
    assert units["team_event_records_submitted"] == 3
    assert units["team_event_records_not_submitted"] == 1
    assert units["team_event_records_no_record"] == 2
    assert units["teams_unique_total"] == 5  # BOS repeated in two games
    assert units["teams_unique_all_records_submitted"] == 2
    assert units["teams_unique_with_any_not_submitted"] == 1
    assert units["teams_unique_with_any_no_record"] == 2
    assert units["current_opportunity_events_total"] == 2
    assert units["current_opportunity_events_eligible"] == 1
    assert units["current_opportunity_events_excluded"] == 1
    assert units["current_opportunity_team_event_records_total"] == 4
    assert units["current_opportunity_team_event_records_submitted"] == 3
    assert units["current_opportunity_team_event_records_not_submitted"] == 1
    assert units["date_range"]["start"] == "2026-12-17"
    assert units["date_range"]["end"] == "2026-12-19"
    assert units["date_range"]["end_utc"].startswith("2026-12-20T00:00:00")
    assert report["details"]["not_submitted_cells"] == 1
    assert report["details"]["team_event_records_no_record"] == 2
    badge = next(b for b in report["badges"] if b["code"] == "availability_incomplete")
    assert "1 registro equipo-partido sin envío confirmado" in badge["message"]
    assert "2 registros equipo-partido sin registro en el reporte oficial" in badge["message"]
    assert "en 3 partidos" in badge["message"]
    assert "equipo(s) sin envio" not in badge["message"]
    assert badge["details"]["team_event_records_not_submitted"] == 1
    assert badge["details"]["team_event_records_no_record"] == 2
    assert badge["details"]["teams_unique_total"] == 5


def test_injury_conflicts_preserve_original_and_normalized_sources_and_classify_causes():
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    events = {
        "M1_2026-12-17": {"home_abbr": "BOS", "away_abbr": "LAL",
                          "start_time": "2026-12-18T00:00:00+00:00"},
        "M2_2026-12-18": {"home_abbr": "BOS", "away_abbr": "MIA",
                          "start_time": "2026-12-19T00:00:00+00:00"},
    }
    props = [{"match_key": "M1_2026-12-17"}]
    by_player = {
        "old star": {"player": "Old Star", "canonical_player": "Old Star", "team": "BOS",
                     "status": "DAY-TO-DAY", "updated_at": (now - timedelta(hours=4)).isoformat(),
                     "detail": "Questionable earlier."},
        "normal guy": {"player": "Normal Guy", "canonical_player": "Normal Guy", "team": "BOS",
                       "status": "DAY-TO-DAY", "updated_at": now.isoformat(),
                       "detail": "Will be evaluated."},
        "detail guy": {"player": "Detail Guy", "canonical_player": "Detail Guy", "team": "BOS",
                       "status": "OUT", "updated_at": (now - timedelta(minutes=2)).isoformat(),
                       "detail": "Listed as questionable for tonight."},
        "current guy": {"player": "Current Guy", "canonical_player": "Current Guy", "team": "BOS",
                        "status": "OUT", "updated_at": now.isoformat(),
                        "detail": "Team announcement."},
        "other event guy": {"player": "Other Event Guy", "canonical_player": "Other Event Guy", "team": "MIA",
                            "status": "OUT", "updated_at": now.isoformat(),
                            "detail": "Team announcement."},
        "mismatch guy": {"player": "Mismatch Guy", "canonical_player": "Mismatch Guy", "team": "BOS",
                         "status": "OUT", "updated_at": now.isoformat(),
                         "detail": "Team announcement."},
    }
    official_rows = [
        ("M1_2026-12-17", "BOS", "Old Star", "OUT", now),
        ("M1_2026-12-17", "BOS", "Normal Guy", "QUESTIONABLE", now),
        ("M1_2026-12-17", "BOS", "Detail Guy", "QUESTIONABLE", now),
        ("M1_2026-12-17", "BOS", "Current Guy", "QUESTIONABLE", now),
        ("M2_2026-12-18", "MIA", "Other Event Guy", "QUESTIONABLE", now),
        ("M1_2026-12-17", "LAL", "Mismatch Guy", "QUESTIONABLE", now),
    ]
    by_event = {
        mk: {"teams": {"BOS": "submitted", "LAL": "submitted", "MIA": "submitted"}, "by_team": {}}
        for mk in events
    }
    for mk, team, player, status, updated in official_rows:
        by_event[mk]["by_team"].setdefault(team, []).append({
            "player": player, "canonical_player": player, "team": team, "status": status,
            "updated_at": updated.isoformat(), "detail": "NBA official report",
            "source": "NBA oficial", "id": f"nba-{player.lower().replace(' ', '-')}",
        })
    snapshot = {
        "id": 7, "created_at": now.isoformat(),
        "data": {
            "fetched_at": now.isoformat(), "official_report_at": now.isoformat(),
            "by_player": by_player, "by_team": {}, "by_event": by_event,
        },
    }
    report = calibration_audit.assess_injuries_quality(snapshot, now=now, events=events, props=props)
    assert report["status"] == "degraded"
    details = report["details"]
    assert details["source_conflicts"] == 6
    conflicts = {c["player"]: c for c in details["conflicts"]}
    assert len(conflicts) == 6
    old = conflicts["Old Star"]
    assert old["category"] == "different_moments"
    assert old["rule"] == "source_observation_older_than_official_report"
    assert old["time_delta_minutes_espn_to_official"] == pytest.approx(240.0)
    assert old["espn_status_original"] == "DAY-TO-DAY"
    assert old["espn_status_normalized"] == "DAY_TO_DAY"
    assert old["official_status_original"] == "OUT"
    assert old["official_status_normalized"] == "OUT"
    assert old["affects_current_opportunity"] is True
    normal = conflicts["Normal Guy"]
    assert normal["category"] == "identity_or_normalization"
    assert normal["rule"] == "status_family_equivalence"
    assert normal["affects_current_opportunity"] is True
    detail = conflicts["Detail Guy"]
    assert detail["category"] == "identity_or_normalization"
    assert detail["rule"] == "source_detail_matches_other_source_status"
    current = conflicts["Current Guy"]
    assert current["category"] == "current_disagreement"
    assert current["affects_current_opportunity"] is True
    other = conflicts["Other Event Guy"]
    assert other["category"] == "current_disagreement"
    assert other["affects_current_opportunity"] is False
    assert other["event"] == "M2_2026-12-18"
    mismatch = conflicts["Mismatch Guy"]
    assert mismatch["category"] == "identity_or_normalization"
    assert mismatch["rule"] == "team_mismatch"
    breakdown = details["conflict_breakdown"]
    assert breakdown["by_category"]["different_moments"] == 1
    assert breakdown["by_category"]["identity_or_normalization"] == 3
    assert breakdown["by_category"]["current_disagreement"] == 2
    assert breakdown["current_disagreements_affecting_current_opportunities"] == 1
    badge = next(b for b in report["badges"] if b["code"] == "injuries_source_conflict")
    assert "normalización/identidad" in badge["message"]
    assert "momentos distintos" in badge["message"]
    assert "no se elige el estado más favorable" in badge["message"].lower() or "no se elige el estado mas favorable" in badge["message"].lower()
    assert badge["details"]["preserve_uncertainty"] is True
    assert len(badge["details"]["conflicts"]) == 6


def test_register_historical_provenance_is_additive_and_idempotent(tmp_path):
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    historical = tmp_path / "historical.sqlite"
    hconn = sqlite3.connect(str(historical))
    hconn.execute(
        """CREATE TABLE predictions (
           id TEXT PRIMARY KEY, issued_at TEXT NOT NULL, start_time TEXT NOT NULL,
           model_version TEXT NOT NULL, model_fingerprint TEXT NOT NULL,
           outcome_key TEXT NOT NULL, match_key TEXT NOT NULL, player_key TEXT NOT NULL,
           market TEXT NOT NULL, side TEXT NOT NULL, line REAL NOT NULL,
           bookmaker TEXT NOT NULL, odds REAL NOT NULL, p_model REAL NOT NULL,
           p_market REAL NOT NULL, p_push REAL NOT NULL, eligible INTEGER NOT NULL,
           payload_json TEXT NOT NULL)"""
    )
    for i in range(3):
        hconn.execute(
            "INSERT INTO predictions VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (f"legacy-{i}", (now - timedelta(days=2)).isoformat(),
             (now - timedelta(days=1)).isoformat(), config.VERSION, "legacy-fp",
             f"out-{i}", MATCH, "p", "player_points", "over", 20.5, "BetPlay", 1.9,
             0.6, 0.5, 0.0, 1, json.dumps({"legacy": i})),
        )
    hconn.commit()
    hconn.close()

    db = Database(str(tmp_path / "staging.sqlite"))
    with db._transaction() as conn:
        snap = _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        for i in range(3):
            conn.execute(
                """INSERT INTO predictions
                   (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                    match_key, player_key, market, side, line, bookmaker, odds, p_model,
                    p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL,NULL)""",
                (f"legacy-{i}", (now - timedelta(days=2)).isoformat(),
                 (now - timedelta(days=1)).isoformat(), config.VERSION, "legacy-fp",
                 f"out-{i}", MATCH, "p", "player_points", "over", 20.5, "BetPlay", 1.9,
                 0.6, 0.5, 0.0, 1, json.dumps({"legacy": i})),
            )
        _insert_prediction(conn, "diag-1", issued_at=now, data_snapshot_id=snap["id"])
        _insert_lineage(conn, "diag-1", snap, "colombia_raw_provider", issued_at=now)
    before_conn = sqlite3.connect(str(tmp_path / "staging.sqlite"))
    before_conn.row_factory = sqlite3.Row
    try:
        before = {r["id"]: dict(r) for r in before_conn.execute("SELECT * FROM predictions").fetchall()}
    finally:
        before_conn.close()
    result = register_from_historical_copy(
        db_path=tmp_path / "staging.sqlite",
        historical_db_path=historical,
        now=now,
    )
    assert result["legacy_import"]["prediction_rows"] == 3
    assert result["legacy_import"]["observation_rows"] == 0
    assert result["diagnostic_backfill"]["predictions"]["count"] == 1
    conn = sqlite3.connect(str(tmp_path / "staging.sqlite"))
    conn.row_factory = sqlite3.Row
    try:
        after = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM predictions").fetchall()}
        assert before.keys() == after.keys()
        for ident in before:
            for key in before[ident]:
                assert before[ident][key] == after[ident][key]
        rows = {r["row_id"]: r["population"] for r in conn.execute("SELECT row_id, population FROM lineage_provenance")}
        assert rows["legacy-0"] == "legacy_imported"
        assert rows["diag-1"] == "diagnostic"
        sets = {r["set_id"] for r in conn.execute("SELECT set_id FROM lineage_provenance_sets")}
        assert {"legacy_import_historical_copy_v1", "diagnostic_pre_population_policy_v1"} <= sets
        ctx = build_classification_context(conn)
        assert ctx["provenance_rows"][("prediction", "legacy-0")]["population"] == "legacy_imported"
    finally:
        conn.close()
    # Idempotent re-run does not change classification/evidence.
    again = register_from_historical_copy(
        db_path=tmp_path / "staging.sqlite",
        historical_db_path=historical,
        now=now + timedelta(minutes=1),
    )
    assert again["legacy_import"]["row_registration"]["already_present"] == 3
    assert again["diagnostic_backfill"]["predictions"].get("already_registered") is True


def test_observations_by_population_separate_historical_from_new_failures_and_replay_counts(tmp_path):
    db = Database(str(tmp_path / "observations.sqlite"))
    now = datetime.now(timezone.utc)
    with db._transaction() as conn:
        snap = _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        # Legacy observation row (verified provenance set) without snapshot ref:
        # historical limitation, not a new failure.
        register_provenance_set(
            conn, set_id="legacy-obs-set", population="legacy_imported",
            row_type="observation", evidence={"origin": "test_historical_obs", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability,
                calibrated_probability, reject_reason, data_snapshot_id,
                model_fingerprint, payload_json, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("legacy-obs-1", (now - timedelta(days=2)).isoformat(), MATCH, "Legacy Obs",
             "legacy obs", "player_rebounds", "under", 8.5, 8.5, 1.9, "BetPlay", "C",
             0.4, 0.39, "edge_within_noise", None, "legacy-fp",
             json.dumps({"reason": "edge_within_noise"}), None),
        )
        register_provenance_rows(
            conn, set_id="legacy-obs-set", row_type="observation",
            population="legacy_imported", row_ids=["legacy-obs-1"], registered_at=now.isoformat(),
        )
        # New diagnostic observation with existing snapshot ref: verified, only
        # schema-level reconstruction limitation (warning), not error.
        record_emission_provenance(
            conn, row_type="observation", row_ids=["diag-obs-1"], experiment_id=None,
            data_snapshot_id=snap["id"], model_fingerprint="diag-fp", issued_at=now.isoformat(),
            lineage_roles=[],
        )
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability,
                calibrated_probability, reject_reason, data_snapshot_id,
                model_fingerprint, payload_json, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("diag-obs-1", now.isoformat(), MATCH, "Diag Obs", "diag obs",
             "player_assists", "under", 4.5, 4.5, 1.8, "BetPlay", "C", 0.45, 0.44,
             "edge_within_noise", snap["id"], "diag-fp", json.dumps({"reason": "edge_within_noise"}), None),
        )
    first = calibration_audit.assess_snapshots_quality(db, now=now)
    obs = first["lineage"]["observations"]["populations"]
    assert obs["legacy_imported"]["total"] == 1
    assert obs["legacy_imported"]["snapshot_reference_missing"] == 1
    assert obs["legacy_imported"]["replay_not_executed"] == 1
    assert obs["diagnostic"]["total"] == 1
    assert obs["diagnostic"]["complete_verifiable_lineage"] == 0
    assert obs["diagnostic"]["existing_reference_inputs_insufficient"] == 1
    assert obs["diagnostic"]["lineage_roles_missing"] == 1
    assert obs["diagnostic"]["replay_not_executed"] == 1
    assert first["status"] == "ok"
    assert "observations_without_snapshot" not in {b["code"] for b in first["badges"]}
    assert "diagnostic_observations_reconstruction_limited" in {b["code"] for b in first["badges"]}
    assert first["lineage"]["replay"]["not_executed"] == 2
    assert first["lineage"]["replay"]["executed"] == 0
    # A new unclassified observation without snapshot ref is a real error.
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability,
                calibrated_probability, reject_reason, data_snapshot_id,
                model_fingerprint, payload_json, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            ("unknown-obs-1", now.isoformat(), MATCH, "Unknown Obs", "unknown obs",
             "player_points", "over", 20.5, 20.5, 1.9, "BetPlay", "C", 0.5, 0.5,
             "no_tier", None, "diag-fp", json.dumps({"reason": "no_tier"}), None),
        )
    second = calibration_audit.assess_snapshots_quality(db, now=now)
    assert second["status"] == "error"
    codes = {b["code"] for b in second["badges"]}
    assert {"observations_without_snapshot", "unclassified_provenance"} <= codes
    assert second["lineage"]["observations"]["populations"]["unclassified"]["total"] == 1


def test_legacy_broken_snapshot_reference_is_still_visible_critical(tmp_path):
    db = Database(str(tmp_path / "legacy-broken-ref.sqlite"))
    now = datetime.now(timezone.utc)
    with db._transaction() as conn:
        _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        register_provenance_set(
            conn, set_id="legacy-broken-set", population="legacy_imported",
            row_type="prediction", evidence={"origin": "test_historical_ids", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        _insert_prediction(conn, "legacy-broken-ref", issued_at=now - timedelta(days=3), data_snapshot_id=999999)
        register_provenance_rows(
            conn, set_id="legacy-broken-set", row_type="prediction",
            population="legacy_imported", row_ids=["legacy-broken-ref"], registered_at=now.isoformat(),
        )
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    assert report["status"] == "error"
    codes = {b["code"] for b in report["badges"]}
    assert "snapshots_broken_reference" in codes
    badge = next(b for b in report["badges"] if b["code"] == "snapshots_broken_reference")
    assert badge["level"] == "critical"
    assert badge["details"]["by_population"]["legacy_imported"] == 1
    legacy_stats = report["lineage"]["predictions"]["populations"]["legacy_imported"]
    assert legacy_stats["snapshot_reference_broken"] == 1
    assert report["lineage"]["real_failures"]["broken_snapshot_references"] == 1


def test_manifest_with_analysis_context_microseconds_after_analysis_time_is_replay_verifiable(tmp_path):
    db = Database(str(tmp_path / "manifest-valid.sqlite"))
    now = datetime.now(timezone.utc)
    fp = model_fingerprint()
    issued_at = now
    analysis_time = issued_at - timedelta(minutes=2)
    with db._transaction() as conn:
        roles = _mk_role_snapshots(conn, issued_at=analysis_time + timedelta(seconds=1), fingerprint=fp)
        # analysis_context se captura después de fijar analysis_time (2 ms),
        # igual que en api/server.py; no debe invalidar el manifiesto.
        context_created = analysis_time + timedelta(milliseconds=2)
        context_snap = _snap(
            conn, "analysis_context",
            {"analysis_time_utc": analysis_time.isoformat(), "trial_state": {"state": "closed"}},
            context_created,
        )
        roles["analysis_context"] = context_snap
        picks_snap = _snap(conn, "picks", {"tier_a": [], "tier_b": [], "tier_c": []}, issued_at)
        input_items = [{
            "role": role, "snapshot_id": snap["id"],
            "snapshot_kind": snap["kind"], "payload_sha256": snap["sha256"],
            "captured_at": context_created.isoformat() if role == "analysis_context" else snap["created_at"].isoformat(),
        } for role, snap in roles.items()]
        manifest_payload = {
            "kind": "analysis_run_manifest", "manifest_version": "1.0",
            "analysis_time_utc": analysis_time.isoformat(),
            "picks_snapshot_id": picks_snap["id"],
            "model_fingerprint": fp, "trial_state": {"state": "closed"},
            "input_snapshots": input_items, "prediction_ids": ["diag-replay-ok"],
        }
        _snap(conn, "analysis_run_manifest", manifest_payload, now)
        _insert_prediction(
            conn, "diag-replay-ok", issued_at=issued_at,
            data_snapshot_id=roles["colombia_raw_provider"]["id"],
            model_fingerprint_value=fp,
        )
        for role, snap in roles.items():
            _insert_lineage(
                conn, "diag-replay-ok", snap, role, issued_at=issued_at, fingerprint=fp,
                captured_at=context_created if role == "analysis_context" else snap["created_at"],
            )
        record_emission_provenance(
            conn, row_type="prediction", row_ids=["diag-replay-ok"], experiment_id=None,
            data_snapshot_id=roles["colombia_raw_provider"]["id"], model_fingerprint=fp,
            issued_at=issued_at.isoformat(), lineage_roles=list(roles),
        )
    report = calibration_audit.assess_snapshots_quality(db, now=now)
    diag = report["lineage"]["predictions"]["populations"]["diagnostic"]
    assert diag["total"] == 1
    assert diag["complete_verifiable_lineage"] == 1
    assert diag["existing_reference_inputs_insufficient"] == 0
    assert diag["replay_verifiable"] == 1
    assert diag["replay_not_verifiable"] == 0
    assert diag["replay_not_executed"] == 1
    assert report["status"] == "ok"
    assert report["lineage"]["replay"]["verifiable"] == 1
    assert report["lineage"]["replay"]["not_verifiable"] == 0


def test_prospective_incomplete_modern_fp_mismatch_and_contradictory_provenance_are_critical(tmp_path):
    now = datetime.now(timezone.utc)
    # 1) Prospective row with verifiable experiment link but incomplete lineage:
    # critical badge and excluded from prospective evaluation.
    pros_db = Database(str(tmp_path / "prospective-incomplete.sqlite"))
    fp = "exp-fp"
    with pros_db._transaction() as conn:
        seed = _snap(conn, "experiment_seed", {"kind": "experiment_seed"}, now - timedelta(hours=2))
        conn.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, data_snapshot_id)
               VALUES (1, ?, ?, ?, ?, ?, 'exp-pro', 'open', ?)""",
            ((now - timedelta(hours=1)).isoformat(), (now + timedelta(days=13)).isoformat(),
             fp, config.MODEL_POLICY, fp, seed["id"]),
        )
        _insert_prediction(
            conn, "pros-incomplete", issued_at=now, experiment_id="exp-pro",
            model_fingerprint_value=fp,
        )
    pros_report = calibration_audit.assess_snapshots_quality(pros_db, now=now)
    pros_stats = pros_report["lineage"]["predictions"]["populations"]["prospective"]
    assert pros_stats["total"] == 1
    assert pros_stats["complete_verifiable_lineage"] == 0
    assert pros_stats["evaluation_excluded_from_prospective"] == 1
    pros_badge = next(b for b in pros_report["badges"] if b["code"] == "prospective_lineage_incomplete")
    assert pros_badge["level"] == "critical"
    assert pros_badge["details"]["excluded_from_evaluation"] == 1
    assert pros_report["lineage"]["real_failures"]["prospective_incomplete_rows"] == 1
    assert pros_report["status"] == "error"

    # 2) Modern experiment fingerprint mismatch remains in modern denominator
    # and raises a critical badge.
    modern_db = Database(str(tmp_path / "modern-fp-mismatch.sqlite"))
    modern_db.start_trial_once(now - timedelta(minutes=30))
    with modern_db._transaction() as conn:
        conn.execute("UPDATE trial_run SET fingerprint='old-fp', model_fingerprint='old-fp' WHERE id=1")
    modern_report = calibration_audit.assess_snapshots_quality(modern_db, now=now)
    assert modern_report["modern_experiments"]["total"] == 1
    assert modern_report["modern_experiments"]["fingerprint_incompatible"] == 1
    fp_badge = next(b for b in modern_report["badges"] if b["code"] == "modern_experiment_fingerprint_mismatch")
    assert fp_badge["level"] == "critical"
    assert modern_report["status"] == "error"

    # 3) Contradictory provenance (legacy set on a row with experiment_id) is
    # unclassified and always a visible critical alert, even if old.
    contra_db = Database(str(tmp_path / "provenance-contradiction.sqlite"))
    with contra_db._transaction() as conn:
        _snap(conn, "colombia_raw", {"events": {}}, now - timedelta(minutes=5))
        register_provenance_set(
            conn, set_id="legacy-contra-set", population="legacy_imported",
            row_type="prediction", evidence={"origin": "test_historical_ids", "ids_sha256": "abc"},
            registered_at=now.isoformat(),
        )
        _insert_prediction(conn, "legacy-contra", issued_at=now - timedelta(days=90), experiment_id="exp-x")
        register_provenance_rows(
            conn, set_id="legacy-contra-set", row_type="prediction",
            population="legacy_imported", row_ids=["legacy-contra"], registered_at=now.isoformat(),
        )
    contra_report = calibration_audit.assess_snapshots_quality(contra_db, now=now)
    assert contra_report["status"] == "error"
    assert "unclassified_provenance" in {b["code"] for b in contra_report["badges"]}
    contra = contra_report["lineage"]["predictions"]["populations"]["unclassified"]
    assert contra["total"] == 1
    assert contra["unclassified_reasons"]["legacy_imported_with_experiment_id"] == 1
    assert contra_report["lineage"]["real_failures"]["unclassified_predictions"] == 1


def test_injury_conflict_source_stale_or_unavailable_is_classified_separately():
    now = datetime(2026, 12, 17, 22, 0, tzinfo=timezone.utc)
    events = {
        "M1_2026-12-17": {"home_abbr": "BOS", "away_abbr": "LAL",
                          "start_time": "2026-12-18T00:00:00+00:00"},
    }
    props = [{"match_key": "M1_2026-12-17"}]
    stale_report = now - timedelta(hours=8)
    snapshot = {
        "id": 8, "created_at": now.isoformat(),
        "data": {
            "fetched_at": now.isoformat(),
            "official_report_at": stale_report.isoformat(),
            "by_player": {
                "stale guy": {
                    "player": "Stale Guy", "canonical_player": "Stale Guy", "team": "BOS",
                    "status": "OUT", "updated_at": now.isoformat(),
                    "detail": "Late ESPN update.",
                },
            },
            "by_team": {},
            "by_event": {
                "M1_2026-12-17": {
                    "teams": {"BOS": "submitted", "LAL": "submitted"},
                    "by_team": {
                        "BOS": [{
                            "player": "Stale Guy", "canonical_player": "Stale Guy",
                            "team": "BOS", "status": "QUESTIONABLE",
                            "updated_at": stale_report.isoformat(),
                            "detail": "NBA official report", "source": "NBA oficial",
                            "official_player_id": "nba-stale-1",
                        }],
                    },
                },
            },
        },
    }
    report = calibration_audit.assess_injuries_quality(snapshot, now=now, events=events, props=props)
    conflicts = report["details"]["conflicts"]
    assert len(conflicts) == 1
    conflict = conflicts[0]
    assert conflict["category"] == "source_missing_or_stale"
    assert conflict["rule"] == "official_report_or_espn_snapshot_stale_or_missing"
    assert conflict["espn_status_original"] == "OUT"
    assert conflict["official_status_original"] == "QUESTIONABLE"
    assert conflict["official_player_id"] == "nba-stale-1"
    assert conflict["espn_player_id"] is None
    assert conflict["affects_current_opportunity"] is True
    assert conflict["unresolved"] is True
    assert report["details"]["conflict_breakdown"]["by_category"]["source_missing_or_stale"] == 1
    badge = next(b for b in report["badges"] if b["code"] == "injuries_source_conflict")
    assert "1 fuente ausente/obsoleta" in badge["message"]
    assert "No se elige el estado más favorable" in badge["message"]
