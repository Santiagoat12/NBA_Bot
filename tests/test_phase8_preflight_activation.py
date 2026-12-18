"""Fase 8: preflight read-only, activación explícita y estados not_started."""
import copy
import hashlib
import json
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import config
from models.trial_policy import apply_trial_policy
from storage.db import Database
from tools.prospective_report import build_prospective_readiness_report
from tools.start_prospective_trial import (
    ActivationError,
    activate_from_preflight,
)
from tools.trial_preflight import (
    build_preflight_report,
    canonical_report_sha256,
    render_markdown,
)
from tools.freeze_baseline import freeze_baseline
from utils.model_identity import model_fingerprint

MATCH = "BOS_vs_LAL_2026-12-01"


def _match_key_for(now):
    start = now + timedelta(hours=4)
    return f"BOS_vs_LAL_{start.astimezone(ZoneInfo('America/New_York')).date().isoformat()}"


def _insert_snapshot(db, kind, payload, created_at):
    with db._transaction() as conn:
        conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (created_at.isoformat(), kind, json.dumps(payload, ensure_ascii=False, default=str)),
        )


def _seed_ready_fixtures(db, now):
    match_key = _match_key_for(now)
    event_start = (now + timedelta(hours=4)).isoformat()
    market = {
        "events": {
            match_key: {
                "start_time": event_start,
                "home_abbr": "BOS",
                "away_abbr": "LAL",
                "match_name": "Lakers @ Celtics",
            }
        },
        "props": [
            {
                "match_key": match_key,
                "player": "Test Player",
                "market": "player_points",
                "market_code": "player_points",
                "line": 20.5,
                "side": "over",
                "over_odds": 1.90,
                "under_odds": 1.90,
                "bookmaker": "BetPlay",
                "captured_at": now.isoformat(),
                "start_time": event_start,
            }
        ],
        "markets": [],
        "book_counts": {"BetPlay": 1},
        "errors": {},
        "scraper_stats": {},
    }
    player_stats = {
        "test player": {
            "player": "Test Player",
            "team": "BOS",
            "min_season": 32.0,
            "gp": 12,
            "minutes_logs": [32, 33, 31, 34, 32, 33, 31, 35, 32, 34, 33, 32],
            "game_logs": {
                "player_points": [20, 21, 22, 23, 24, 25, 20, 21, 22, 23, 24, 25],
                "player_rebounds": [5, 6, 5, 7, 6, 5, 6, 5, 6, 5, 6, 5],
                "player_assists": [4, 5, 4, 5, 4, 5, 4, 5, 4, 5, 4, 5],
                "player_threes": [2, 2, 1, 3, 2, 2, 1, 3, 2, 2, 1, 3],
                "player_pra": [29, 32, 31, 35, 34, 35, 30, 31, 32, 33, 34, 35],
            },
            "season": {
                "player_points": 22.0, "player_rebounds": 5.5,
                "player_assists": 4.5, "player_threes": 2.0, "player_pra": 32.0,
            },
            "volume_logs": {"fg3a": [5, 6, 4, 7, 5, 6, 5, 6, 4, 7, 5, 6]},
        }
    }
    team_metrics = {
        "BOS": {"pace": 100.0, "off_rtg": 114.0, "def_rtg": 108.0},
        "LAL": {"pace": 101.0, "off_rtg": 111.0, "def_rtg": 110.0},
    }
    player_std = {"test player": {"std": 5.0, "n": 12, "source": "empirical_direct"}}
    injuries = {
        "by_player": {},
        "by_team": {},
        "by_event": {
            match_key: {
                "teams": {"BOS": "submitted", "LAL": "submitted"},
                "by_team": {"BOS": [], "LAL": []},
            }
        },
        "official_report_at": now.isoformat(),
    }
    b2b = {"b2b_teams": [], "team_b2b_type": {}, "team_b2b_by_date": {}}
    payloads = {
        "colombia_raw": market,
        "player_stats": player_stats,
        "team_metrics": team_metrics,
        "player_std": player_std,
        "injuries": injuries,
        "b2b": b2b,
    }
    for kind, payload in payloads.items():
        _insert_snapshot(db, kind, payload, now)


def _fixture_probe(now):
    return {
        "verification_mode": "fixture",
        "verified": True,
        "sources": {
            "NBA": {
                "available": True, "final": True, "identity_valid": True,
                "game_id": "nba-fixture", "source": "NBA",
            },
            "ESPN": {
                "available": True, "final": True, "identity_valid": True,
                "game_id": "espn-fixture", "source": "ESPN",
            },
        },
        "comparison": {"comparable": True, "agree": True, "differences": []},
        "recent_final": {
            "match_key": "AAA_vs_BBB_2026-12-01",
            "start_time": (now - timedelta(hours=6)).isoformat(),
            "fixture": True,
        },
    }


def _make_ready_db(path, now):
    db = Database(str(path))
    _seed_ready_fixtures(db, now)
    return db


def _write_report(path, report):
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    return path


def _check(report, check_id):
    return next(item for item in report["checks"] if item["id"] == check_id)


def _pick(match_key, start, player="Test Player"):
    return {
        "kind": "prop", "player": player, "match_key": match_key,
        "market_code": "player_points", "side": "over", "line": 20.5,
        "bookmaker": "BetPlay", "odds": 1.9, "start_time": start.isoformat(),
        "model_probability": 0.65, "market_probability": 0.52,
        "push_probability": 0.0, "est_prob_pct": 65, "market_prob_pct": 52,
        "stats_prob_pct": 60, "needs_review": False, "market_style": "two_way",
        "bettable": True, "signal_status": "BETTABLE", "tier": "A",
    }


def _setup_refresh(monkeypatch, database, *, now, analysis_pick):
    from api import server
    from collectors import schedule_consensus

    monkeypatch.setattr(server, "db", database)
    raw = {
        "events": {
            "BOS_vs_LAL_2026-12-10": {
                "start_time": (now + timedelta(hours=5)).isoformat(),
                "provider": "fixture",
                "home_abbr": "BOS", "away_abbr": "LAL",
            }
        },
        "props": [],
        "markets": [],
        "book_counts": {},
        "errors": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {})
    monkeypatch.setattr(
        schedule_consensus, "reconcile_schedule", lambda data, official: data
    )
    monkeypatch.setattr(
        server, "run_full_analysis",
        lambda **kwargs: {
            "summary": {"version": config.VERSION},
            "tier_a": [analysis_pick], "tier_b": [], "tier_c": [],
            "parlays": [], "candidate_audit": [],
        },
    )
    return server


# ---------------------------------------------------------------------------
# 1. Sin inicios implícitos
# ---------------------------------------------------------------------------
def test_api_startup_new_db_does_not_create_trial_or_experiment_seed(tmp_path, monkeypatch):
    from api import server

    db_path = tmp_path / "api-new.sqlite"
    database = Database(str(db_path))
    monkeypatch.setattr(server, "db", database)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    with TestClient(server.app, headers={"Host": "localhost"}) as client:
        conn = database._connect()
        try:
            assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
            assert conn.execute(
                "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
            ).fetchone()[0] == 0
        finally:
            conn.close()
        trial = client.get("/api/trial").json()
        assert trial["state"] == "not_started"
        assert trial["state_label"] == "Aún no iniciado"
        assert trial["started_at"] is None and trial["ends_at"] is None
        assert trial["paused"] is True and trial["closed"] is False
        headers = {"Host": "localhost", "X-API-Token": "test-token"}
        report = client.get("/api/trial/report", headers=headers).json()
        assert report["trial"]["state"] == "not_started"
        assert report["calibration"]["n"] == 0
        assert "Aún no iniciado" in report["calibration"]["reason"]
        readiness = client.get("/api/analytics/prospective-readiness", headers=headers).json()
        assert readiness["experiment"]["state"] == "not_started"
        assert readiness["experiment"]["state_label"] == "Aún no iniciado"
        assert readiness["window_counts"]["inside_window"] == 0


def test_perform_refresh_before_activation_is_diagnostic_without_experiment_or_stake(
    tmp_path, monkeypatch
):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "refresh-before-activation.sqlite"
    database = Database(str(db_path))
    for kind, data in (
        ("player_stats", {"test player": {"game_logs": {"player_points": [20, 21, 22, 23, 24, 25]}}}),
        ("team_metrics", {"BOS": {"pace": 100.0}, "LAL": {"pace": 101.0}}),
        ("player_std", {"test player": {"std": 5.0}}),
    ):
        _insert_snapshot(database, kind, data, now)
    pick = _pick("BOS_vs_LAL_2026-12-10", now + timedelta(hours=3))
    server = _setup_refresh(monkeypatch, database, now=now, analysis_pick=pick)
    result = server.perform_refresh(False)
    assert result["ok"] is True
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
        ).fetchone()[0] == 0
        prediction = dict(conn.execute(
            "SELECT experiment_id, issued_at FROM predictions WHERE id=?",
            (pick["prediction_id"],),
        ).fetchone())
        assert prediction["experiment_id"] is None
        saved_picks = conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='picks' ORDER BY id DESC LIMIT 1"
        ).fetchone()
    finally:
        conn.close()
    analysis = json.loads(saved_picks[0])
    saved_pick = analysis["tier_a"][0]
    assert saved_pick["bettable"] is False
    assert saved_pick["signal_status"] == "PAPER_SIGNAL"
    assert saved_pick["payout"]["stake_cop"] == 0
    assert saved_pick["evidence_status"] == "experimental"
    assert analysis["summary"]["trial"]["state"] == "not_started"
    assert database.trial_status(now)["state"] == "not_started"
    validation = database.get_prediction_validation()
    assert validation["n"] == 0
    assert validation["experiment_state"] == "not_started"
    assert validation["diagnostic_predictions_excluded"] >= 1

    # Dynamic picks view also pauses stale diagnostic picks when not_started.
    monkeypatch.setattr(server, "_snapshot_fresh", lambda snap: True)
    payload = analysis
    from api import server as server_module
    monkeypatch.setattr(server_module.db, "get_latest_snapshot", lambda kind: {
        "id": 1, "created_at": now.isoformat(), "data": payload,
        "kind": kind,
    } if kind == "picks" else None)
    current = server_module._current_picks_payload()
    assert current["summary"]["trial"]["state"] == "not_started"
    assert current["tier_a"][0]["bettable"] is False
    assert current["tier_a"][0]["payout"]["stake_cop"] == 0

    report = build_prospective_readiness_report(
        db_path, now=now + timedelta(hours=1), bootstrap_samples=50
    )
    assert report["experiment"]["state"] == "not_started"
    assert report["window_counts"]["inside_window"] == 0
    assert report["population"]["predictions"] == 0


# ---------------------------------------------------------------------------
# 2. Preflight read-only, checks y casos bloqueados
# ---------------------------------------------------------------------------
def test_preflight_missing_db_is_blocked_and_does_not_create_db(tmp_path):
    missing = tmp_path / "does-not-exist.sqlite"
    report = build_preflight_report(
        missing, db_selected_explicitly=True,
        now=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
        provider_probe=_fixture_probe,
    )
    assert report["verdict"] == "BLOCKED"
    assert not missing.exists()
    assert report["summary"]["local_infrastructure"]["ready"] is False
    assert report["summary"]["real_providers"]["ready"] is False
    assert any("database_missing" in reason for reason in report["blocking_reasons"])
    assert _check(report, "local.database_exists")["reason"] == "database_missing"
    assert _check(report, "providers.r8_nba_espn_comparable_final")["status"] == "unverified"
    assert "local_infrastructure" in {c["category"] for c in report["checks"]}
    assert "real_providers" in {c["category"] for c in report["checks"]}
    # JSON/Markdown renderers work and expose READY/BLOCKED contract.
    markdown = render_markdown(report)
    assert "BLOCKED" in markdown and "proveedores reales" in markdown
    assert report["secrets_included"] is False


def test_preflight_readonly_temp_db_does_not_change_hash_rows_or_timestamps(tmp_path):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "readonly-preflight.sqlite"
    database = _make_ready_db(db_path, now)
    conn = database._connect()
    try:
        rows_before = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
        trial_before = conn.execute("SELECT * FROM trial_run").fetchall()
    finally:
        conn.close()
    hash_before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    hash_after = hashlib.sha256(db_path.read_bytes()).hexdigest()
    conn = sqlite3.connect(str(db_path))
    try:
        rows_after = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
        trial_after = conn.execute("SELECT * FROM trial_run").fetchall()
    finally:
        conn.close()
    assert hash_before == hash_after
    assert [tuple(r) for r in rows_before] == rows_after
    assert trial_before == trial_after == []
    assert report["database_unchanged"] is True
    assert report["read_only"] is True
    assert report["verdict"] == "READY"


def test_preflight_blocked_reasons_provider_availability_m0_timestamp_and_sources(tmp_path):
    now = datetime.now(timezone.utc)
    # Base valid fixtures, then mutate one condition per fresh DB.
    def make_db(name):
        db = _make_ready_db(tmp_path / f"{name}.sqlite", now)
        return db, tmp_path / f"{name}.sqlite"

    # Provider absent / live network unverified (not fixture-mocked as available).
    db, path = make_db("provider-absent")
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now,
        provider_probe=lambda n: {
            "verification_mode": "live", "verified": False,
            "sources": {"NBA": {"available": False}, "ESPN": {"available": False}},
            "comparison": {"comparable": False, "agree": False, "differences": []},
            "reason": "r8_live_probe_unverified:ConnectionError",
        },
    )
    assert report["verdict"] == "BLOCKED"
    assert _check(report, "providers.r8_nba_espn_comparable_final")["status"] == "unverified"
    assert "r8_live_probe_unverified" in _check(
        report, "providers.r8_nba_espn_comparable_final"
    )["reason"]

    # Single-source R8 evidence is blocked, never counted as agreement.
    db, path = make_db("r8-single")
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now,
        provider_probe=lambda n: {
            "verification_mode": "live", "verified": False,
            "sources": {
                "NBA": {"available": True, "final": True, "identity_valid": True},
                "ESPN": {"available": False},
            },
            "comparison": {"comparable": False, "agree": False, "differences": []},
        },
    )
    r8 = _check(report, "providers.r8_nba_espn_comparable_final")
    assert report["verdict"] == "BLOCKED"
    assert r8["status"] == "blocked" and r8["reason"] == "r8_single_provider_only"

    # Availability not_submitted blocks the source check (R7: never healthy).
    db, path = make_db("availability-not-submitted")
    match_key = _match_key_for(now)
    _insert_snapshot(
        db, "injuries",
        {"by_player": {}, "by_event": {match_key: {"teams": {"BOS": "not_submitted", "LAL": "not_submitted"}}}},
        now,
    )
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    source_check = _check(report, "providers.inference_sources_fresh")
    assert report["verdict"] == "BLOCKED"
    assert source_check["status"] == "blocked"
    assert source_check["details"]["sources"]["availability"]["status"] == "not_submitted"
    assert "availability:not_submitted" in source_check["reason"]

    # One-sided market blocks M0 claim with explicit coverage.
    db, path = make_db("m0-one-sided")
    match_key = _match_key_for(now)
    _insert_snapshot(
        db, "colombia_raw",
        {
            "events": {match_key: {"start_time": (now + timedelta(hours=4)).isoformat()}},
            "props": [{
                "match_key": match_key, "player": "Test Player", "market": "player_points",
                "line": 20.5, "over_odds": 1.9, "under_odds": None,
                "bookmaker": "BetPlay", "captured_at": now.isoformat(),
            }],
            "markets": [], "errors": {},
        },
        now,
    )
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    m0 = _check(report, "providers.m0_two_sided_market_evidence")
    assert report["verdict"] == "BLOCKED"
    assert m0["status"] == "blocked" and m0["reason"] == "market_one_sided_only"
    assert m0["details"]["one_sided"] == 1 and m0["details"]["valid_two_sided"] == 0
    assert m0["details"]["coverage_pct"] == 0.0

    # Quote timestamp after emission cutoff blocks M0 with specific reason.
    db, path = make_db("m0-late-timestamp")
    match_key = _match_key_for(now)
    _insert_snapshot(
        db, "colombia_raw",
        {
            "events": {match_key: {"start_time": (now + timedelta(hours=4)).isoformat()}},
            "props": [{
                "match_key": match_key, "player": "Test Player", "market": "player_points",
                "line": 20.5, "over_odds": 1.9, "under_odds": 1.9,
                "bookmaker": "BetPlay", "captured_at": (now + timedelta(hours=1)).isoformat(),
            }],
            "markets": [], "errors": {},
        },
        now,
    )
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    m0 = _check(report, "providers.m0_two_sided_market_evidence")
    assert report["verdict"] == "BLOCKED"
    assert m0["reason"] == "market_quote_timestamp_after_emission"
    assert m0["details"]["timestamp_after_emission"] == 1

    # Missing / stale / error sources are distinguished, never converted to ok.
    db, path = make_db("source-statuses")
    _insert_snapshot(db, "player_stats", {"p": {}}, now - timedelta(hours=20))
    _insert_snapshot(db, "team_metrics", {}, now)
    _insert_snapshot(db, "b2b", {"error": "network_down"}, now)
    conn = db._connect()
    try:
        # Replace fixture b2b ordered earlier with explicit error/new rows above by id.
        pass
    finally:
        conn.close()
    report = build_preflight_report(
        path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    sources = _check(report, "providers.inference_sources_fresh")["details"]["sources"]
    assert sources["player_stats"]["status"] == "stale"
    assert sources["team_metrics"]["status"] == "missing"
    assert sources["b2b"]["status"] == "error"


def test_preflight_rejects_legacy_schema_without_migrating(tmp_path):
    path = tmp_path / "legacy.sqlite"
    conn = sqlite3.connect(str(path))
    try:
        conn.execute("CREATE TABLE snapshots (id INTEGER PRIMARY KEY, payload_json TEXT)")
        conn.commit()
    finally:
        conn.close()
    before = hashlib.sha256(path.read_bytes()).hexdigest()
    report = build_preflight_report(
        path, db_selected_explicitly=True,
        now=datetime(2026, 12, 1, 12, tzinfo=timezone.utc),
        provider_probe=_fixture_probe,
    )
    after = hashlib.sha256(path.read_bytes()).hexdigest()
    assert report["verdict"] == "BLOCKED"
    assert _check(report, "local.database_schema")["status"] == "blocked"
    assert before == after


# ---------------------------------------------------------------------------
# 3. Activación atómica, idempotencia, vencimiento y rollback
# ---------------------------------------------------------------------------
def test_activation_fixture_valid_first_prediction_lineage_and_idempotency(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "activation.sqlite"
    database = _make_ready_db(db_path, now)
    # Pre-activation diagnostic prediction (must remain outside the experiment).
    pre_pick = _pick("BOS_vs_LAL_2026-12-11", now + timedelta(hours=6), player="Pre Player")
    database.record_predictions({
        "summary": {"version": config.VERSION},
        "tier_a": [pre_pick], "tier_b": [], "tier_c": [],
    })
    pre_id = pre_pick["prediction_id"]
    conn = database._connect()
    try:
        assert conn.execute(
            "SELECT experiment_id FROM predictions WHERE id=?", (pre_id,)
        ).fetchone()["experiment_id"] is None
    finally:
        conn.close()

    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    assert report["verdict"] == "READY"
    assert report["summary"]["local_ready"] is True
    assert report["summary"]["providers_ready"] is True
    report_path = _write_report(tmp_path / "preflight-ready.json", report)
    activate_at = datetime.now(timezone.utc)
    result = activate_from_preflight(
        report_path, "inicio controlado con fixtures", now=activate_at,
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    assert result["ok"] is True and result["activated"] is True
    assert result["idempotent_replay"] is False
    assert result["fixture_test_mode"] is True
    trial = result["trial"]
    exp_id = result["experiment_id"]
    assert trial["state"] == "open" and trial["status"] == "open"
    assert trial["started_at"] == activate_at.isoformat()
    assert trial["ends_at"] == (activate_at + timedelta(days=14)).isoformat()
    assert trial["fingerprint"] == model_fingerprint()
    assert trial["policy"] == config.MODEL_POLICY
    original_hash = canonical_report_sha256(report)
    assert trial["preflight_original_sha256"] == original_hash
    assert trial["preflight_revalidated_sha256"] != original_hash
    assert trial["preflight_report_sha256"] == trial["preflight_revalidated_sha256"]
    assert trial["preflight_original"]["snapshot_kind"] == "preflight_report_original"
    assert trial["preflight_revalidated"]["snapshot_kind"] == "preflight_report"
    assert trial["preflight_original"]["snapshot_id"] != trial["preflight_revalidated"]["snapshot_id"]
    assert trial["preflight_original_verification_mode"] == "fixture"
    assert trial["preflight_revalidated_verification_mode"] == "fixture"
    assert trial["preflight_authorizing_report"]["role"] == "fresh_revalidation"
    assert trial["preflight_authorizing_report"]["sha256"] == trial["preflight_revalidated_sha256"]
    assert trial["activation_reason"] == "inicio controlado con fixtures"
    assert trial["activated_at"] == activate_at.isoformat()
    conn = database._connect()
    try:
        seed = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?", (trial["data_snapshot_id"],)
        ).fetchone()
        assert seed["kind"] == "experiment_seed"
        original_snapshot = conn.execute(
            "SELECT kind, created_at, payload_json FROM snapshots WHERE id=?",
            (trial["preflight_original_snapshot_id"],),
        ).fetchone()
        assert original_snapshot["kind"] == "preflight_report_original"
        assert json.loads(original_snapshot["payload_json"]) == report
        preflight_snapshot = conn.execute(
            "SELECT kind, created_at, payload_json FROM snapshots WHERE id=?",
            (trial["preflight_snapshot_id"],),
        ).fetchone()
        assert preflight_snapshot["kind"] == "preflight_report"
        fresh_payload = json.loads(preflight_snapshot["payload_json"])
        assert fresh_payload["generated_at"] == activate_at.isoformat()
        assert fresh_payload["verdict"] == "READY"
        assert canonical_report_sha256(fresh_payload) == trial["preflight_revalidated_sha256"]
        assert fresh_payload["summary"]["real_providers"]["live_verified"] is False
        assert conn.execute("SELECT COUNT(*) FROM trial_history").fetchone()[0] == 0
        counts_before = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("trial_run", "trial_history", "snapshots", "predictions")
        }
        trial_row_before = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
    finally:
        conn.close()

    # Repeat exact same request: no duplicate, no date extension, no writes.
    replay = activate_from_preflight(
        report_path, "inicio controlado con fixtures", now=activate_at + timedelta(seconds=30),
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    assert replay["ok"] is True and replay["activated"] is False
    assert replay["idempotent_replay"] is True
    assert replay["experiment_id"] == exp_id
    assert replay["window"]["started_at"] == trial["started_at"]
    assert replay["window"]["ends_at"] == trial["ends_at"]
    conn = database._connect()
    try:
        counts_after = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("trial_run", "trial_history", "snapshots", "predictions")
        }
        assert counts_after == counts_before
        assert dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()) == trial_row_before
    finally:
        conn.close()

    # First prediction after activation is linked with experiment_id, window and
    # complete pre-inference lineage; the previous diagnostic one stays outside.
    post_pick = _pick("BOS_vs_LAL_2026-12-12", activate_at + timedelta(hours=4))
    server = _setup_refresh(monkeypatch, database, now=activate_at, analysis_pick=post_pick)
    refresh = server.perform_refresh(False)
    assert refresh["ok"] is True
    post_id = post_pick["prediction_id"]
    conn = database._connect()
    try:
        rows = {
            row["id"]: dict(row)
            for row in conn.execute(
                "SELECT id, experiment_id, issued_at, model_fingerprint FROM predictions "
                "WHERE id IN (?, ?)", (pre_id, post_id),
            ).fetchall()
        }
        assert rows[pre_id]["experiment_id"] is None
        assert rows[post_id]["experiment_id"] == exp_id
        issued = datetime.fromisoformat(rows[post_id]["issued_at"])
        assert datetime.fromisoformat(trial["started_at"]) <= issued <= datetime.fromisoformat(trial["ends_at"])
        lineage = conn.execute(
            "SELECT role, captured_at, issued_at FROM prediction_lineage WHERE prediction_id=?",
            (post_id,),
        ).fetchall()
    finally:
        conn.close()
    roles = {row["role"] for row in lineage}
    assert {
        "colombia_raw_provider", "colombia_market_input", "player_stats",
        "team_metrics", "player_std", "injuries", "b2b", "analysis_context",
    } <= roles
    assert all(datetime.fromisoformat(row["captured_at"]) <= datetime.fromisoformat(row["issued_at"]) for row in lineage)
    prospective = build_prospective_readiness_report(
        db_path, now=activate_at + timedelta(hours=1), bootstrap_samples=50
    )
    assert prospective["experiment"]["state"] == "open"
    assert prospective["window_counts"]["inside_window"] == 1
    assert prospective["lineage_audit"]["reconstructibility_counts"]["complete_verifiable"] == 1


def test_activation_rejects_stale_preflight_and_fingerprint_change_without_writes(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    # Stale report.
    db_path = tmp_path / "stale.sqlite"
    database = _make_ready_db(db_path, now)
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    assert report["verdict"] == "READY"
    report_path = _write_report(tmp_path / "stale-report.json", report)
    with pytest.raises(ActivationError, match="preflight_stale"):
        activate_from_preflight(
            report_path, "demasiado tarde", now=now + timedelta(minutes=20),
            provider_probe=_fixture_probe,
        )
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # Fingerprint changes between preflight and activation.
    db_path2 = tmp_path / "fingerprint.sqlite"
    database2 = _make_ready_db(db_path2, now)
    report2 = build_preflight_report(
        db_path2, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    report2_path = _write_report(tmp_path / "fingerprint-report.json", report2)
    monkeypatch.setattr(config, "K_EDGE", config.K_EDGE + 1)
    with pytest.raises(ActivationError, match="preflight_fingerprint_changed"):
        activate_from_preflight(
            report2_path, "cambio de fingerprint", now=now + timedelta(seconds=1),
            provider_probe=_fixture_probe,
        )
    conn = database2._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_activation_failure_halfway_rolls_back_completely(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "rollback.sqlite"
    database = _make_ready_db(db_path, now)
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    assert report["verdict"] == "READY"
    report_path = _write_report(tmp_path / "rollback-report.json", report)
    original = Database._insert_seed_snapshot

    def failing_seed(conn, started_at, fingerprint, policy, experiment_id, extra=None):
        original(conn, started_at, fingerprint, policy, experiment_id, extra=extra)
        raise RuntimeError("fallo simulado a mitad de activación")

    monkeypatch.setattr(Database, "_insert_seed_snapshot", staticmethod(failing_seed))
    with pytest.raises(ActivationError, match="activation_failed_rollback"):
        activate_from_preflight(
            report_path, "activación con rollback", now=now + timedelta(seconds=1),
            provider_probe=_fixture_probe, fixture_test_mode=True,
        )
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM trial_history").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
        ).fetchone()[0] == 0
    finally:
        conn.close()


def test_closed_experiment_requires_rebaseline_and_archives_before_new_activation(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "closed-cycle.sqlite"
    database = _make_ready_db(db_path, now)
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    report_path = _write_report(tmp_path / "cycle-report.json", report)
    first = activate_from_preflight(
        report_path, "primer trial fixture", now=now + timedelta(seconds=1),
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    first_id = first["experiment_id"]
    first_ends = first["trial"]["ends_at"]
    closed = database.close_experiment(first_id, "fin controlado", now=now + timedelta(seconds=2))
    assert closed["status"] == "closed"

    # Closed experiment without rebaseline blocks preflight and activation.
    preflight_closed = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now + timedelta(seconds=3),
        provider_probe=_fixture_probe,
    )
    assert preflight_closed["verdict"] == "BLOCKED"
    trial_check = _check(preflight_closed, "local.trial_state")
    assert trial_check["status"] == "blocked"
    assert trial_check["reason"] == "closed_experiment_requires_rebaseline"
    with pytest.raises(ActivationError) as excinfo:
        activate_from_preflight(
            _write_report(tmp_path / "closed-report.json", preflight_closed),
            "intento sin rebaseline", now=now + timedelta(seconds=4),
            provider_probe=_fixture_probe,
        )
    assert "preflight_verdict_not_ready" in str(excinfo.value) or "revalidation" in str(excinfo.value)
    conn = database._connect()
    try:
        current = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        assert current["experiment_id"] == first_id
        assert current["status"] == "closed"
        assert current["ends_at"] == first_ends
    finally:
        conn.close()

    # Existing explicit rebaseline flow permits archiving and creating a new trial.
    manifest = freeze_baseline(
        db_path=db_path, backup_dir=tmp_path / "backups", label="baseline",
        now=now + timedelta(seconds=3), fingerprint=model_fingerprint(),
        rebaseline=True, reason="nuevo baseline controlado",
    )
    assert manifest["rebaseline"] is True
    ready_after = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now + timedelta(seconds=5),
        provider_probe=_fixture_probe,
    )
    assert ready_after["verdict"] == "READY"
    assert ready_after["trial"]["state"] == "closed"
    assert ready_after["trial"]["can_activate_new_experiment"] is True
    after_report = _write_report(tmp_path / "after-rebaseline.json", ready_after)
    second = activate_from_preflight(
        after_report, "segundo trial tras rebaseline", now=now + timedelta(seconds=6),
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    assert second["activated"] is True
    assert second["experiment_id"] != first_id
    assert second["trial"]["started_at"] == (now + timedelta(seconds=6)).isoformat()
    conn = database._connect()
    try:
        history = [dict(r) for r in conn.execute("SELECT * FROM trial_history ORDER BY id").fetchall()]
        assert len(history) == 1
        assert history[0]["experiment_id"] == first_id
        assert history[0]["status"] == "closed"
        assert history[0]["rebaseline_snapshot_id"] == manifest["data_snapshot_id"]
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 1
    finally:
        conn.close()


def test_fingerprint_change_during_open_trial_pauses_without_closing_or_rewriting(tmp_path, monkeypatch):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "fingerprint-open.sqlite"
    database = _make_ready_db(db_path, now)
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    result = activate_from_preflight(
        _write_report(tmp_path / "fp-open.json", report), "inicio estable",
        now=now + timedelta(seconds=1), provider_probe=_fixture_probe,
        fixture_test_mode=True,
    )
    exp_id = result["experiment_id"]
    conn = database._connect()
    try:
        before = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
    finally:
        conn.close()
    # Persist a diagnostic picks snapshot that could otherwise look active.
    pick = _pick("BOS_vs_LAL_2026-12-12", now + timedelta(hours=5))
    analysis = {"tier_a": [pick], "tier_b": [], "tier_c": [], "parlays": [], "paper_parlays": []}
    database.save_snapshot("picks", analysis)
    monkeypatch.setattr(config, "K_EDGE", config.K_EDGE + 1)
    status = database.trial_status(now + timedelta(seconds=2))
    assert status["state"] == "changed"
    assert status["compatible"] is False
    assert status["paused"] is True and status["monetary_recommendations_paused"] is True
    apply_trial_policy(analysis, status)
    patched_pick = analysis["tier_a"][0]
    assert patched_pick["bettable"] is False
    assert patched_pick["signal_status"] == "PAPER_SIGNAL"
    assert patched_pick["payout"]["stake_cop"] == 0
    conn = database._connect()
    try:
        after = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        assert after == before
        assert after["experiment_id"] == exp_id
        assert after["status"] == "open"
        assert after["fingerprint"] == result["fingerprint"]
    finally:
        conn.close()


def test_preflight_cli_is_read_only_and_activation_requires_explicit_flag(tmp_path):
    root = Path(__file__).resolve().parents[1]
    missing = tmp_path / "cli-missing.sqlite"
    env = dict(__import__("os").environ)
    env["PYTHONPATH"] = str(root)
    preflight_proc = subprocess.run(
        [sys.executable, str(root / "tools" / "trial_preflight.py"),
         "--db", str(missing), "--format", "json"],
        capture_output=True, text=True, cwd=str(root), env=env, timeout=60,
    )
    assert preflight_proc.returncode == 0
    payload = json.loads(preflight_proc.stdout)
    assert payload["verdict"] == "BLOCKED"
    assert payload["db_selected_explicitly"] is True
    assert not missing.exists()
    assert payload["checks"]

    activate_proc = subprocess.run(
        [sys.executable, str(root / "tools" / "start_prospective_trial.py"),
         "--preflight", str(tmp_path / "missing-report.json"), "--reason", "sin flag"],
        capture_output=True, text=True, cwd=str(root), env=env, timeout=60,
    )
    assert activate_proc.returncode == 2
    assert "--activate" in activate_proc.stderr or "--activate" in activate_proc.stdout
    assert not missing.exists()

    rejected_proc = subprocess.run(
        [sys.executable, str(root / "tools" / "start_prospective_trial.py"),
         "--activate", "--preflight", str(tmp_path / "missing-report.json"),
         "--reason", "reporte inexistente"],
        capture_output=True, text=True, cwd=str(root), env=env, timeout=60,
    )
    assert rejected_proc.returncode == 1
    rejected = json.loads(rejected_proc.stdout)
    assert rejected["ok"] is False and rejected["error"] == "activation_rejected"
    assert not missing.exists()


# ---------------------------------------------------------------------------
# 4. Trazabilidad doble: reporte original + revalidación fresca, modo live
# ---------------------------------------------------------------------------
def _live_probe(now):
    probe = _fixture_probe(now)
    probe["verification_mode"] = "live"
    probe["recent_final"] = {
        "match_key": "AAA_vs_BBB_2026-12-01",
        "start_time": (now - timedelta(hours=6)).isoformat(),
    }
    return probe


def test_activation_operational_rejects_fixture_only_evidence_without_writes(tmp_path):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "fixture-not-operational.sqlite"
    database = _make_ready_db(db_path, now)
    report = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
    )
    assert report["verdict"] == "READY"
    assert report["decisive_provider_check"]["verification_mode"] == "fixture"
    assert report["decisive_provider_check"]["live_verified"] is False
    report_path = _write_report(tmp_path / "fixture-report.json", report)

    with pytest.raises(ActivationError, match="preflight_original_not_live_verified") as excinfo:
        activate_from_preflight(
            report_path, "intento operativo con fixtures", now=now + timedelta(seconds=1),
            provider_probe=_fixture_probe,
        )
    assert excinfo.value.details["required_mode"] == "live"
    assert excinfo.value.details["provider_check"]["verification_mode"] == "fixture"
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN "
            "('experiment_seed','preflight_report','preflight_report_original')"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # The explicit fixture-only test route refuses non-temporary DB paths.
    fake_report = copy.deepcopy(report)
    fake_report["db_path"] = "/home/usuario/proyectos/no-temp-fixture.sqlite"
    fake_path = _write_report(tmp_path / "fixture-non-temp.json", fake_report)
    with pytest.raises(ActivationError, match="fixture_test_mode_requires_temporary_test_database"):
        activate_from_preflight(
            fake_path, "fixture fuera de tmp", now=now + timedelta(seconds=1),
            db_path="/home/usuario/proyectos/no-temp-fixture.sqlite",
            provider_probe=_fixture_probe, fixture_test_mode=True,
        )


def test_activation_operational_live_persists_original_and_fresh_revalidation(tmp_path):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "live-operational.sqlite"
    database = _make_ready_db(db_path, now)
    original = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_live_probe,
    )
    assert original["verdict"] == "READY"
    assert original["decisive_provider_check"]["status"] == "passed"
    assert original["decisive_provider_check"]["verification_mode"] == "live"
    assert original["decisive_provider_check"]["live_verified"] is True
    assert original["summary"]["real_providers"]["verification_mode"] == "live"
    assert original["summary"]["real_providers"]["live_verified"] is True
    original_path = _write_report(tmp_path / "live-original.json", original)
    original_hash = canonical_report_sha256(original)

    activate_at = now + timedelta(seconds=15)
    result = activate_from_preflight(
        original_path, "inicio operativo con proveedores live",
        now=activate_at, provider_probe=_live_probe,
    )
    assert result["ok"] is True and result["activated"] is True
    assert result["fixture_test_mode"] is False
    assert result["preflight_original_probe_mode"] == "live"
    assert result["preflight_revalidation_probe_mode"] == "live"
    trial = result["trial"]
    assert trial["state"] == "open"
    assert trial["preflight_original"]["role"] == "original_operator_report"
    assert trial["preflight_revalidated"]["role"] == "fresh_revalidation"
    assert trial["preflight_authorizing_report"]["role"] == "fresh_revalidation"
    assert trial["preflight_original_sha256"] == original_hash
    assert trial["preflight_revalidated_sha256"] != original_hash
    assert trial["preflight_report_sha256"] == trial["preflight_revalidated_sha256"]
    assert trial["preflight_authorizing_report"]["sha256"] == trial["preflight_revalidated_sha256"]
    assert trial["preflight_authorizing_report"]["snapshot_id"] == trial["preflight_snapshot_id"]
    assert trial["preflight_original_verification_mode"] == "live"
    assert trial["preflight_revalidated_verification_mode"] == "live"
    original_snap_id = trial["preflight_original_snapshot_id"]
    revalidated_snap_id = trial["preflight_revalidated_snapshot_id"]
    assert original_snap_id != revalidated_snap_id
    assert trial["preflight_snapshot_id"] == revalidated_snap_id

    conn = database._connect()
    try:
        original_snap = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?", (original_snap_id,)
        ).fetchone()
        assert original_snap["kind"] == "preflight_report_original"
        assert json.loads(original_snap["payload_json"]) == original
        revalidated_snap = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?", (revalidated_snap_id,)
        ).fetchone()
        assert revalidated_snap["kind"] == "preflight_report"
        fresh_payload = json.loads(revalidated_snap["payload_json"])
        assert fresh_payload["generated_at"] == activate_at.isoformat()
        assert fresh_payload["verdict"] == "READY"
        assert fresh_payload["decisive_provider_check"]["verification_mode"] == "live"
        assert fresh_payload["checks"] and all(
            isinstance(check, dict) and check.get("status") == "passed"
            for check in fresh_payload["checks"] if check.get("required", True)
        )
        assert canonical_report_sha256(fresh_payload) == trial["preflight_revalidated_sha256"]
        row = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        assert row["preflight_original_sha256"] == original_hash
        assert row["preflight_revalidated_sha256"] == trial["preflight_revalidated_sha256"]
        assert row["preflight_original_snapshot_id"] == original_snap_id
        assert row["preflight_revalidated_snapshot_id"] == revalidated_snap_id
        assert row["preflight_authorizing_report"] == "fresh_revalidation"
        assert row["preflight_original_verification_mode"] == "live"
        assert row["preflight_revalidated_verification_mode"] == "live"
        counts_before = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("trial_run", "snapshots", "predictions")
        }
    finally:
        conn.close()

    # Original report snapshot is immutable, even through direct SQL.
    conn = database._connect()
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE snapshots SET payload_json='{}' WHERE id=?", (original_snap_id,)
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM snapshots WHERE id=?", (original_snap_id,))
        conn.rollback()
    finally:
        conn.close()

    # Idempotent replay of the exact original request does not rewrite windows.
    replay = activate_from_preflight(
        original_path, "inicio operativo con proveedores live",
        now=activate_at + timedelta(seconds=45), provider_probe=_live_probe,
    )
    assert replay["ok"] is True and replay["activated"] is False
    assert replay["idempotent_replay"] is True
    assert replay["preflight_original_sha256"] == original_hash
    assert replay["preflight_revalidated_sha256"] == trial["preflight_revalidated_sha256"]
    assert replay["window"]["started_at"] == trial["started_at"]
    conn = database._connect()
    try:
        counts_after = {
            table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("trial_run", "snapshots", "predictions")
        }
        assert counts_after == counts_before
    finally:
        conn.close()


def test_activation_revalidation_failure_keeps_original_ready_but_does_not_activate(tmp_path):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "revalidation-fails.sqlite"
    database = _make_ready_db(db_path, now)
    original = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now, provider_probe=_live_probe,
    )
    assert original["verdict"] == "READY"
    original_path = _write_report(tmp_path / "original-live.json", original)

    def failing_live_probe(at):
        probe = _live_probe(at)
        probe["verified"] = False
        probe["reason"] = "r8_live_probe_unverified:ConnectionError"
        return probe

    with pytest.raises(ActivationError, match="preflight_revalidation_failed") as excinfo:
        activate_from_preflight(
            original_path, "revalidación fallida", now=now + timedelta(seconds=5),
            provider_probe=failing_live_probe,
        )
    details = excinfo.value.details
    assert details["revalidation_provider_check"]["status"] == "blocked"
    assert details["revalidation_provider_check"]["verification_mode"] == "live"
    assert details["revalidation_provider_check"]["live_verified"] is False
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN "
            "('experiment_seed','preflight_report','preflight_report_original')"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # A report claiming READY but with non-live decisive evidence is rejected.
    forged = copy.deepcopy(original)
    forged["checks"] = [
        ({**check, "details": {**check.get("details", {}), "verification_mode": "fixture"}}
         if check.get("id") == "providers.r8_nba_espn_comparable_final" else check)
        for check in forged["checks"]
    ]
    forged["summary"]["real_providers"]["verification_mode"] = "fixture"
    forged["summary"]["real_providers"]["live_verified"] = False
    forged_path = _write_report(tmp_path / "forged-fixture.json", forged)
    with pytest.raises(ActivationError, match="preflight_original_not_live_verified"):
        activate_from_preflight(
            forged_path, "evidencia no live", now=now + timedelta(seconds=6),
            provider_probe=_live_probe,
        )
    conn = database._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
    finally:
        conn.close()
