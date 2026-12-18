"""Fase UX: contrato de diagnósticos, trazabilidad y estados de observabilidad."""
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from models import calibration_audit
from storage.db import Database
from utils.model_identity import active_model_registry, model_fingerprint

ROOT = Path(__file__).resolve().parents[1]
REQUIRED_BADGE_KEYS = {
    "source", "code", "level", "message", "observed_at", "details",
    "snapshot_id", "captured_at", "age_seconds", "age_hours",
    "availability_status", "experiment_id", "model_version",
    "model_fingerprint", "scope",
}


def _assert_badges(badges):
    for badge in badges:
        assert REQUIRED_BADGE_KEYS <= set(badge), badge
        assert badge["level"] in calibration_audit.BADGE_LEVELS
        assert badge["availability_status"] in calibration_audit.AVAILABILITY_STATES
        assert badge["scope"] in calibration_audit.SCOPE_VALUES
        assert isinstance(badge["details"], dict)
        datetime.fromisoformat(badge["observed_at"].replace("Z", "+00:00"))


def _seed_diagnostic_db(tmp_path):
    db = Database(str(tmp_path / "observability.sqlite"))
    now = datetime.now(timezone.utc)
    trial = db.start_trial_once(now - timedelta(hours=1))
    match_key = "BOS_vs_LAL_2026-12-16"
    colombia = {
        "events": {
            match_key: {
                "home_abbr": "BOS", "away_abbr": "LAL",
                "start_time": (now + timedelta(hours=3)).isoformat(),
                "schedule_verification": {
                    "status": "confirmed", "difference_minutes": 1.0,
                    "tolerance_minutes": 20.0,
                },
                "schedule_conflict": False,
            }
        },
        "props": [{"match_key": match_key}],
        "markets": [{"match_key": match_key}],
        "book_counts": {"BetPlay": 4},
        "errors": {},
    }
    raw_snapshot_id = db.save_snapshot("colombia_raw", colombia)
    db.save_colombia_raw(colombia, captured_at=now.isoformat())
    db.save_snapshot(
        "injuries",
        {
            "fetched_at": now.isoformat(),
            "by_player": {"p": {"player": "P", "status": "OUT", "updated_at": now.isoformat()}},
            "by_team": {"BOS": [{"player": "P", "status": "OUT", "updated_at": now.isoformat()}]},
            "official_report_at": now.isoformat(),
            "by_event": {match_key: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {}}},
        },
    )
    current_fp = model_fingerprint()
    with db._transaction() as conn:
        rows = [
            (
                "pred-resolved", (now - timedelta(minutes=20)).isoformat(),
                (now + timedelta(hours=2)).isoformat(), "WON", 22.0,
                {
                    "market_style": "two_way", "player": "Test Player",
                    "stats_prob_pct": 75.0, "model_probability": 0.80,
                    "market_prob_pct": 52.0, "market_probability": 0.52,
                    "projection": 20.0, "std": 2.0, "p05": 15.0, "p95": 25.0,
                    "reject_reason": None,
                },
                raw_snapshot_id,
            ),
            (
                "pred-pending", (now - timedelta(minutes=10)).isoformat(),
                (now + timedelta(hours=2)).isoformat(), None, None,
                {
                    "market_style": "two_way", "player": "Pending Player",
                    "stats_prob_pct": 60.0, "model_probability": 0.65,
                    "market_prob_pct": 50.0, "market_probability": 0.50,
                    "projection": 18.0, "std": 3.0,
                },
                raw_snapshot_id,
            ),
        ]
        for ident, issued, start, result, actual, payload, snapshot_id in rows:
            conn.execute(
                """INSERT INTO predictions
                   (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                    match_key, player_key, market, side, line, bookmaker, odds, p_model,
                    p_market, p_push, eligible, payload_json, data_snapshot_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ident, issued, start, config.VERSION, current_fp, f"outcome-{ident}",
                    match_key, payload["player"].lower(), "player_points", "over", 20.5,
                    "BetPlay", 1.9, payload["model_probability"], payload["market_probability"],
                    0.0, 1, json.dumps(payload), snapshot_id,
                ),
            )
            if result is not None:
                conn.execute(
                    """INSERT INTO prediction_results
                       (prediction_id, actual_value, result, settled_at, source)
                       VALUES (?, ?, ?, ?, 'NBA')""",
                    (ident, actual, result, now.isoformat()),
                )
        for ident, reason, raw_p, cal_p, class_line in [
            ("obs-1", "edge_within_noise", 0.41, 0.38, 8.5),
            ("obs-2", "needs_review", 0.60, 0.65, 20.5),
        ]:
            payload = {
                "reason": reason, "market_probability": 0.47, "projection": 9.0,
                "std": 2.5, "market_prob_pct": 47.0,
            }
            conn.execute(
                """INSERT INTO prediction_observations
                   (id, issued_at, match_key, player, player_key, market, side, line,
                    market_line, odds, bookmaker, tier, raw_probability, calibrated_probability,
                    reject_reason, data_snapshot_id, model_fingerprint, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    ident, (now - timedelta(minutes=5)).isoformat(), match_key,
                    f"Obs {ident}", f"obs {ident}", "player_rebounds", "under",
                    class_line, class_line, 1.9, "BetPlay", "B", raw_p, cal_p,
                    reason, raw_snapshot_id, current_fp, json.dumps(payload),
                ),
            )
    return db, now, trial, raw_snapshot_id, match_key


def test_diagnostics_contract_badges_and_prediction_traceability(tmp_path):
    db, now, trial, raw_snapshot_id, match_key = _seed_diagnostic_db(tmp_path)
    report = db.get_diagnostic_report(now=now, limit=100)
    assert {
        "generated_at", "observed_at", "scope", "experiment", "model",
        "experiment_id", "model_version", "model_fingerprint",
        "calibration", "data_quality", "predictions", "observations",
    } <= set(report)
    assert report["scope"] == "global"
    assert report["experiment"]["experiment_id"] == trial["experiment_id"]
    assert report["experiment_id"] == trial["experiment_id"]
    assert report["model_version"] == config.VERSION
    assert report["model_fingerprint"] == model_fingerprint()
    assert report["model"]["current_fingerprint"] == model_fingerprint()

    quality = report["data_quality"]
    assert {"colombia_raw", "injuries", "availability", "schedule", "snapshots"} <= set(quality["sources"])
    for source, source_report in quality["sources"].items():
        assert {
            "source", "status", "availability_status", "observed_at", "snapshot_id",
            "captured_at", "age_seconds", "fresh", "details", "badges",
            "experiment_id", "model_version", "model_fingerprint",
        } <= set(source_report), source
        _assert_badges(source_report["badges"])
    _assert_badges(quality["badges"])
    assert quality["experiment_id"] == trial["experiment_id"]
    assert quality["model_version"] == config.VERSION
    assert quality["model_fingerprint"] == model_fingerprint()
    assert quality["sources"]["colombia_raw"]["availability_status"] == "available"
    assert quality["sources"]["availability"]["availability_status"] == "available"
    assert quality["sources"]["colombia_raw"]["raw_payload_integrity_ok"] is True

    calibration = report["calibration"]
    assert calibration["scope"] == "global"
    assert calibration["experiment_id"] == trial["experiment_id"]
    assert calibration["model_version"] == config.VERSION
    assert calibration["n_resolved"] == 1
    assert calibration["n_pending"] == 1
    assert calibration["pending_excluded_from_metrics"] is True
    assert calibration["sample_status"] == "insufficient_sample"
    assert calibration["metric_status"] == "diagnostic_only_insufficient_sample"
    assert calibration["min_calibration_sample"] == 250
    assert calibration["evaluated_period"]["start"]
    assert calibration["evaluated_period"]["end"]
    assert calibration["segments"]["accepted"]["n_pending"] == 1
    assert calibration["segments"]["pending"]["n"] == 1
    assert calibration["segments"]["pending"]["metric_status"] == "not_computable_pending_results"
    assert calibration["segments"]["pending"]["brier_score"] is None
    assert calibration["segments"]["rejected"]["n"] == 1
    assert calibration["segments"]["rejected"]["sample_status"] == "no_results_evaluable"
    assert calibration["segments"]["observational"]["n"] == 1
    assert calibration["segments"]["observational"]["probability_source"] == "calibrated_probability_recorded_diagnostic"
    assert calibration["rejections"]["by_reason"]["edge_within_noise"]["count"] == 1
    assert calibration["rejections"]["by_reason"]["needs_review"]["classification"] == "observational"

    predictions = {row["id"]: row for row in report["predictions"]}
    resolved = predictions["pred-resolved"]
    assert resolved["issued_at"] == (now - timedelta(minutes=20)).isoformat()
    assert resolved["snapshot_id"] == raw_snapshot_id
    assert resolved["snapshot_present"] is True
    assert resolved["snapshot_kind"] == "colombia_raw"
    assert resolved["captured_at"]
    assert resolved["raw_probability"] == pytest.approx(0.75)
    assert resolved["decision_probability"] == pytest.approx(0.80)
    assert resolved["calibrated_probability"] is None
    assert resolved["market_probability"] == pytest.approx(0.52)
    assert resolved["line"] == 20.5
    assert resolved["model_version"] == config.VERSION
    assert resolved["model_fingerprint"] == model_fingerprint()
    assert resolved["experiment_id"] is None  # no inventar historial no registrado
    assert resolved["resolution_status"] == "WON"
    assert resolved["probability_labels"]["calibrated_probability"].startswith("solo diagnostico")
    pending = predictions["pred-pending"]
    assert pending["resolution_status"] == "pending"
    assert pending["result"] is None
    assert pending["model_version"] == config.VERSION

    observations = {row["id"]: row for row in report["observations"]}
    rejected = observations["obs-1"]
    assert rejected["rejection_reason"] == "edge_within_noise"
    assert rejected["rejection_classification"] == "rejected"
    assert rejected["raw_probability"] == pytest.approx(0.41)
    assert rejected["calibrated_probability"] == pytest.approx(0.38)
    assert rejected["market_probability"] == pytest.approx(0.47)
    assert rejected["line"] == 8.5
    assert rejected["snapshot_id"] == raw_snapshot_id
    assert rejected["snapshot_present"] is True
    assert rejected["resolution_status"] == "not_evaluated"
    assert observations["obs-2"]["rejection_classification"] == "observational"


def test_pending_excluded_and_no_results_are_not_zero():
    now = datetime.now(timezone.utc)
    rows = [{
        "id": "pending-1", "outcome_key": "o1", "issued_at": (now - timedelta(minutes=5)).isoformat(),
        "start_time": (now + timedelta(hours=1)).isoformat(), "p_model": 0.7, "p_market": 0.5,
        "payload_json": json.dumps({"projection": 20.0, "std": 2.0}),
    }]
    observations = [
        {"reject_reason": "edge_within_noise", "raw_probability": 0.4, "calibrated_probability": 0.42},
        {"reject_reason": "needs_review", "raw_probability": 0.6, "calibrated_probability": 0.62},
    ]
    report = calibration_audit.compute_calibration_audit(rows, observations, now=now)
    assert report["n_predictions"] == 1
    assert report["n_resolved"] == 0
    assert report["n_pending"] == 1
    assert report["brier_score"] is None
    assert report["log_loss"] is None
    assert report["ece"] is None
    assert report["sample_status"] == "no_resolved_results"
    assert report["metric_status"] == "not_computable_no_results"
    assert report["segments"]["pending"]["n"] == 1
    assert report["segments"]["pending"]["brier_score"] is None
    assert report["segments"]["resolved"]["n"] == 0
    assert report["segments"]["rejected"]["sample_status"] == "no_results_evaluable"
    assert report["segments"]["observational"]["sample_status"] == "no_results_evaluable"
    assert report["interval_coverage_p05_p95"]["n"] == 0
    assert report["interval_coverage_p05_p95"]["coverage"] is None


def test_missing_not_submitted_not_consulted_and_r7_contract(tmp_path):
    now = datetime.now(timezone.utc)
    events = {"M": {"home_abbr": "BOS", "away_abbr": "LAL"}}

    not_consulted = calibration_audit.assess_colombia_raw_quality(None, now=now)
    assert not_consulted["status"] == "missing"
    assert not_consulted["availability_status"] == "not_consulted"
    assert not_consulted["missing_rate"] == 1.0 and not_consulted["ok"] is False
    _assert_badges(not_consulted["badges"])

    availability_missing = calibration_audit.assess_availability_quality(None, events=events, now=now)
    assert availability_missing["availability_status"] == "not_consulted"
    assert availability_missing["missing_means_healthy"] is False
    assert availability_missing["r7_missing_is_never_healthy"] is True
    assert availability_missing["ok"] is False
    assert availability_missing["not_submitted_rate"] == 0.0  # no es saludable pese al 0
    _assert_badges(availability_missing["badges"])

    partial = {
        "created_at": now.isoformat(),
        "data": {
            "official_report_at": now.isoformat(),
            "by_event": {"M": {"teams": {"BOS": "submitted", "LAL": "not_submitted"}, "by_team": {}}},
        },
    }
    partial_report = calibration_audit.assess_availability_quality(partial, events=events, now=now)
    assert partial_report["availability_status"] == "partial"
    assert partial_report["missing_rate"] == pytest.approx(0.5)
    assert partial_report["not_submitted_rate"] == pytest.approx(0.5)
    assert partial_report["details"]["not_submitted_cells"] == 1
    assert partial_report["missing_means_healthy"] is False
    assert "availability_incomplete" in {b["code"] for b in partial_report["badges"]}
    _assert_badges(partial_report["badges"])

    failed = {
        "created_at": now.isoformat(),
        "data": {"availability_error": "Reporte oficial no disponible"},
    }
    failed_report = calibration_audit.assess_availability_quality(failed, events=events, now=now)
    assert failed_report["status"] == "error"
    assert failed_report["availability_status"] == "failed"
    assert failed_report["error_rate"] == 1.0 and failed_report["missing_rate"] == 1.0
    assert failed_report["ok"] is False
    _assert_badges(failed_report["badges"])

    stale = {
        "created_at": (now - timedelta(hours=12)).isoformat(),
        "data": {"official_report_at": (now - timedelta(hours=12)).isoformat(),
                 "by_event": {"M": {"teams": {"BOS": "submitted", "LAL": "submitted"}}}},
    }
    stale_report = calibration_audit.assess_availability_quality(stale, events=events, now=now)
    assert stale_report["status"] == "stale" and stale_report["availability_status"] == "stale"
    assert stale_report["fresh"] is False
    _assert_badges(stale_report["badges"])

    conflict = calibration_audit.assess_schedule_quality({
        "created_at": now.isoformat(),
        "data": {"events": {"M": {
            "start_time": (now + timedelta(hours=2)).isoformat(),
            "schedule_conflict": True,
            "schedule_verification": {
                "status": "conflict", "difference_minutes": 45.0,
                "tolerance_minutes": 20.0,
            },
        }}},
    }, now=now)
    assert conflict["availability_status"] == "conflict"
    assert conflict["ok"] is False
    _assert_badges(conflict["badges"])

    # Reporte parcial: fuentes faltantes no se convierten en estado saludable.
    db = Database(str(tmp_path / "partial-quality.sqlite"))
    db.save_snapshot("colombia_raw", {"events": {}, "props": [], "markets": [], "book_counts": {}, "errors": {}})
    quality = db.get_data_quality_report(now=now)
    assert quality["ok"] is False
    assert quality["sources"]["injuries"]["availability_status"] == "not_consulted"
    assert quality["sources"]["availability"]["availability_status"] == "not_consulted"
    assert quality["sources"]["schedule"]["availability_status"] in calibration_audit.AVAILABILITY_STATES
    _assert_badges(quality["badges"])


def test_diagnostics_endpoints_contract_and_error_response(tmp_path, monkeypatch):
    from api import server

    db, now, _, _, _ = _seed_diagnostic_db(tmp_path)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    paths = [getattr(route, "path", "") for route in server.app.routes]
    for path in ("/api/analytics/calibration-audit", "/api/analytics/data-quality", "/api/analytics/diagnostics"):
        assert paths.count(path) == 1
    with TestClient(
        server.app,
        headers={"X-API-Token": "test-token", "Host": "127.0.0.1"},
    ) as client:
        calibration = client.get("/api/analytics/calibration-audit")
        quality = client.get("/api/analytics/data-quality")
        diagnostics = client.get("/api/analytics/diagnostics")
        assert calibration.status_code == 200 and calibration.json()["sample_status"] == "insufficient_sample"
        assert quality.status_code == 200 and "snapshots" in quality.json()["sources"]
        assert diagnostics.status_code == 200
        body = diagnostics.json()
        assert {"experiment", "model", "calibration", "data_quality", "predictions", "observations"} <= set(body)

    # Fallos explícitos 503: nunca 200 con lista vacía como si todo estuviera bien.
    def boom(*args, **kwargs):
        raise RuntimeError("diagnostico roto para prueba")

    monkeypatch.setattr(db, "get_calibration_audit", boom)
    monkeypatch.setattr(db, "get_data_quality_report", boom)
    monkeypatch.setattr(db, "get_diagnostic_report", boom)
    with TestClient(
        server.app, headers={"X-API-Token": "test-token", "Host": "127.0.0.1"},
        raise_server_exceptions=False,
    ) as client:
        for path in ("/api/analytics/calibration-audit", "/api/analytics/data-quality", "/api/analytics/diagnostics"):
            response = client.get(path)
            assert response.status_code == 503, path
            payload = response.json()
            assert payload["ok"] is False
            assert payload["error"] == "diagnostics_unavailable"
            assert "diagnostico roto" in payload["detail"]


def test_observability_assets_are_wired_in_dashboard():
    index = (ROOT / "api" / "static" / "index.html").read_text(encoding="utf-8")
    for asset in (
        "/static/observability.css",
        "/static/observability_logic.js",
        "/static/observability.js",
    ):
        assert asset in index
    for filename in ("observability.css", "observability_logic.js", "observability.js"):
        assert (ROOT / "api" / "static" / filename).exists()
    assert "Cruda (stats) / Mercado / Decisión final" in index
    assert "solo diagnóstico" in index.lower()


def test_active_weights_decision_document_and_no_production_wiring(tmp_path):
    doc_path = ROOT / "docs" / "ACTIVE_WEIGHTS_DECISION.md"
    assert doc_path.exists()
    text = doc_path.read_text(encoding="utf-8")
    for expected in (
        "MARKET_STAT_WEIGHTS", "active_weights", "desconectado",
        "require_selection_split", "test", "rollback", "250", "M3–M8",
    ):
        assert expected in text
    db = Database(str(tmp_path / "active-weights.sqlite"))
    assert active_model_registry(db) is None
    assert config.MARKET_STAT_WEIGHTS["player_points"] == 0.36
    assert config.WEIGHT_STATS == 0.45
