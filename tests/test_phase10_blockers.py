"""Fase 10: cierre legacy/rebaseline, R8 oficial NBA Stats, availability R7 y M0 prepartido."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from collectors.results import (
    normalize_nba_stats_final,
    fetch_nba_final_candidate,
)
from storage.db import Database
from storage.settlement import compare_final_evidence
from tools.freeze_baseline import freeze_baseline
from tools.start_prospective_trial import ActivationError, activate_from_preflight
from tools.trial_preflight import build_preflight_report
from utils.availability_policy import (
    assess_availability_coverage,
    assess_event_availability,
    assess_pick_availability,
    annotate_market_availability,
)
from utils.prop_pipeline import audit_prop_pipeline
from utils.teams import normalize_name

MATCH = "BOS_vs_LAL_2026-12-01"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _insert_snapshot(db, kind, payload, created_at):
    with db._transaction() as conn:
        conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (created_at.isoformat(), kind, json.dumps(payload, ensure_ascii=False, default=str)),
        )


def _fixture_probe(now):
    return {
        "verification_mode": "fixture",
        "verified": True,
        "sources": {
            "NBA": {"available": True, "final": True, "identity_valid": True, "game_id": "nba-fixture", "source": "NBA"},
            "ESPN": {"available": True, "final": True, "identity_valid": True, "game_id": "espn-fixture", "source": "ESPN"},
        },
        "comparison": {"comparable": True, "agree": True, "differences": []},
        "recent_final": {"match_key": "AAA_vs_BBB_2026-12-01", "start_time": (now - timedelta(hours=6)).isoformat(), "fixture": True},
    }


def _live_fixture_probe(now):
    probe = _fixture_probe(now)
    probe["verification_mode"] = "live"
    probe["recent_final"].pop("fixture", None)
    return probe


def _seed_preflight_fixtures(db, now, *, events=None, props=None, injuries=None):
    event_start = (now + timedelta(hours=4)).isoformat()
    default_market = {
        "events": {MATCH: {"start_time": event_start, "home_abbr": "BOS", "away_abbr": "LAL", "match_name": "Lakers @ Celtics"}},
        "props": [{
            "match_key": MATCH, "player": "Test Player", "market": "player_points",
            "market_code": "player_points", "line": 20.5, "side": "over",
            "over_odds": 1.90, "under_odds": 1.90, "bookmaker": "BetPlay",
            "captured_at": now.isoformat(), "start_time": event_start,
        }],
        "markets": [], "book_counts": {"BetPlay": 1}, "errors": {}, "scraper_stats": {},
    }
    market = default_market if events is None and props is None else {
        "events": events if events is not None else default_market["events"],
        "props": props if props is not None else default_market["props"],
        "markets": [], "book_counts": {"BetPlay": 1}, "errors": {}, "scraper_stats": {},
    }
    player_stats = {
        "test player": {
            "player": "Test Player", "team": "BOS", "min_season": 32.0, "gp": 12,
            "minutes_logs": [32, 33, 31, 34, 32, 33, 31, 35, 32, 34, 33, 32],
            "game_logs": {
                "player_points": [20, 21, 22, 23, 24, 25, 20, 21, 22, 23, 24, 25],
                "player_rebounds": [5, 6, 5, 7, 6, 5, 6, 5, 6, 5, 6, 5],
                "player_assists": [4, 5, 4, 5, 4, 5, 4, 5, 4, 5, 4, 5],
                "player_threes": [2, 2, 1, 3, 2, 2, 1, 3, 2, 2, 1, 3],
                "player_pra": [29, 32, 31, 35, 34, 35, 30, 31, 32, 33, 34, 35],
            },
            "season": {"player_points": 22.0, "player_rebounds": 5.5, "player_assists": 4.5, "player_threes": 2.0, "player_pra": 32.0},
            "volume_logs": {"fg3a": [5, 6, 4, 7, 5, 6, 5, 6, 4, 7, 5, 6]},
        }
    }
    default_injuries = {
        "by_player": {}, "by_team": {},
        "by_event": {MATCH: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {"BOS": [], "LAL": []}}},
        "official_report_at": now.isoformat(),
    }
    for kind, payload in {
        "colombia_raw": market,
        "player_stats": player_stats,
        "team_metrics": {"BOS": {"pace": 100.0, "off_rtg": 114.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "off_rtg": 111.0, "def_rtg": 110.0}},
        "player_std": {"test player": {"std": 5.0, "n": 12, "source": "empirical_direct"}},
        "injuries": injuries if injuries is not None else default_injuries,
        "b2b": {"b2b_teams": [], "team_b2b_type": {}, "team_b2b_by_date": {}},
    }.items():
        _insert_snapshot(db, kind, payload, now)


def _make_legacy_db(path, now):
    started = (now - timedelta(days=5)).isoformat()
    ends = (now + timedelta(days=9)).isoformat()
    conn = sqlite3.connect(str(path))
    conn.execute(
        """CREATE TABLE trial_run (
           id INTEGER PRIMARY KEY CHECK(id=1), started_at TEXT NOT NULL,
           ends_at TEXT NOT NULL, fingerprint TEXT NOT NULL, policy TEXT NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO trial_run VALUES (1, ?, ?, ?, ?)",
        (started, ends, "legacy-fingerprint", "legacy-policy"),
    )
    conn.commit()
    conn.close()
    db = Database(str(path))
    # Predicción legacy sin experiment_id ni linaje moderno.
    with db._transaction() as c:
        c.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL)""",
            (
                "legacy-pred-1", (now - timedelta(days=4)).isoformat(),
                (now - timedelta(days=4) + timedelta(hours=2)).isoformat(),
                config.VERSION, "legacy-fingerprint", "legacy-key-1",
                "BOS_vs_LAL_2026-12-01", "test player", "player_points", "over", 20.5,
                "BetPlay", 1.9, 0.65, 0.52, 0.0, 1,
                json.dumps({"signal_status": "PAPER_SIGNAL", "payout": {"stake_cop": 0}}, ensure_ascii=False),
            ),
        )
    return db, started, ends


# ---------------------------------------------------------------------------
# 1. Legacy: cierre/archivo explícito sin identidad ficticia, rebaseline y preflight
# ---------------------------------------------------------------------------
def test_legacy_close_archive_rebaseline_and_no_identity_invention(tmp_path):
    db_path = tmp_path / "legacy-cycle.sqlite"
    db, started, ends = _make_legacy_db(db_path, NOW)
    _seed_preflight_fixtures(db, NOW)
    before_pred = dict(db._connect().execute("SELECT * FROM predictions WHERE id='legacy-pred-1'").fetchone())

    pre_open = build_preflight_report(db_path, db_selected_explicitly=True, now=NOW, provider_probe=_fixture_probe)
    trial_check = next(c for c in pre_open["checks"] if c["id"] == "local.trial_state")
    assert trial_check["status"] == "blocked" and trial_check["reason"] == "experiment_already_open"
    assert trial_check["details"]["legacy_unidentified"] is True

    closed_at = NOW + timedelta(seconds=10)
    status = db.close_legacy_trial("cierre legacy auditado: sin experiment_id ni semilla", now=closed_at)
    assert status["legacy_closed"] is True and status["legacy_unidentified"] is True
    assert status["identity_status"] == "legacy_unidentified"
    assert status["experiment_id"] is None and status["data_snapshot_id"] is None
    assert status["state"] == "closed" and status["closed"] is True
    assert status["closed_at"] == closed_at.isoformat()
    assert status["close_reason"] == "cierre legacy auditado: sin experiment_id ni semilla"
    # Valores originales preservados y predicciones intactas/no atribuidas.
    assert status["started_at"] == started and status["ends_at"] == ends
    assert status["fingerprint"] == "legacy-fingerprint" and status["policy"] == "legacy-policy"
    archive = status["legacy_archive"]
    assert archive["snapshot_kind"] == "legacy_trial_archive" and archive["snapshot_present"] is True
    assert archive["original_row"]["experiment_id"] is None
    assert archive["original_row_sha256"]
    assert archive["provenance"]["legacy_predictions_attributed_to_new_experiment"] == 0
    conn = db._connect()
    try:
        pred_after = dict(conn.execute("SELECT * FROM predictions WHERE id='legacy-pred-1'").fetchone())
        assert pred_after == before_pred and pred_after["experiment_id"] is None
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE kind='experiment_seed'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM trial_history").fetchone()[0] == 0
        archive_row = conn.execute("SELECT * FROM legacy_trial_archive").fetchone()
        assert archive_row["original_row_sha256"] == archive["original_row_sha256"]
        assert archive_row["closure_snapshot_id"] == archive["snapshot_id"]
    finally:
        conn.close()

    # Las predicciones legacy no se evalúan como evidencia prospectiva.
    validation = db.get_prediction_validation()
    assert validation["n"] == 0
    assert validation["experiment_state"] == "legacy_unidentified"
    assert validation["legacy_closed"] is True
    assert validation["legacy_predictions_excluded"] >= 1
    assert "legacy" in validation["reason"].lower()
    from tools.prospective_report import build_prospective_readiness_report
    informative = build_prospective_readiness_report(db_path, now=closed_at, bootstrap_samples=10)
    assert informative["experiment"]["legacy_closed"] is True
    assert informative["window_counts"]["inside_window"] == 0
    assert informative["window_counts"]["excluded_legacy_unidentified"] >= 1

    # Sin rebaseline, el preflight sigue bloqueando por rebaseline requerido.
    pre_closed = build_preflight_report(db_path, db_selected_explicitly=True, now=closed_at, provider_probe=_fixture_probe)
    trial_check = next(c for c in pre_closed["checks"] if c["id"] == "local.trial_state")
    assert trial_check["status"] == "blocked"
    assert trial_check["reason"] == "closed_experiment_requires_rebaseline"
    assert trial_check["details"]["legacy_closed"] is True
    assert trial_check["details"]["legacy_unidentified"] is True
    assert pre_closed["verdict"] == "BLOCKED"

    # Rebaseline explícito: snapshot semilla nuevo, fingerprint anterior legacy,
    # sin activar ni reabrir el trial legacy.
    manifest = freeze_baseline(
        db_path=db_path, backup_dir=tmp_path / "backups", label="baseline",
        now=closed_at + timedelta(seconds=5), rebaseline=True,
        reason="nuevo baseline controlado tras archivo legacy",
    )
    assert manifest["rebaseline"] is True
    assert manifest["previous_fingerprint"] == "legacy-fingerprint"
    assert manifest["model_fingerprint"] != "legacy-fingerprint"
    assert manifest["snapshot_kind"] == "rebaseline_seed"
    assert manifest["backup_path"] and Path(manifest["backup_path"]).exists()
    conn = sqlite3.connect(str(db_path))
    try:
        seed = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?", (manifest["data_snapshot_id"],)
        ).fetchone()
        assert seed[0] == "rebaseline_seed"
        seed_payload = json.loads(seed[1])
        assert seed_payload["previous_fingerprint"] == "legacy-fingerprint"
        assert seed_payload["reason"] == "nuevo baseline controlado tras archivo legacy"
        row = conn.execute("SELECT status, experiment_id, data_snapshot_id, close_kind FROM trial_run WHERE id=1").fetchone()
        assert row == ("closed", None, None, "legacy_unidentified")
        assert conn.execute("SELECT COUNT(*) FROM trial_history").fetchone()[0] == 0
    finally:
        conn.close()

    pre_ready = build_preflight_report(
        db_path, db_selected_explicitly=True, now=closed_at + timedelta(seconds=6),
        provider_probe=_live_fixture_probe,
    )
    assert pre_ready["verdict"] == "READY"
    trial_check = next(c for c in pre_ready["checks"] if c["id"] == "local.trial_state")
    assert trial_check["status"] == "passed"
    assert trial_check["details"]["legacy_closed"] is True
    assert trial_check["details"]["can_activate_new_experiment"] is True
    assert trial_check["details"]["legacy_archive_snapshot"]["kind"] == "legacy_trial_archive"
    # El preflight y el rebaseline no activan ni crean experiment_seed.
    conn = sqlite3.connect(str(db_path))
    try:
        assert conn.execute("SELECT COUNT(*) FROM snapshots WHERE kind='experiment_seed'").fetchone()[0] == 0
    finally:
        conn.close()

    # La activación operativa exige live; un READY con sonda live fixture-only en
    # modo fixture_test_mode sí crea un experimento moderno con identidad nueva,
    # sin atribuir la predicción legacy ni insertar un experiment_id ficticio.
    report_path = tmp_path / "preflight-ready.json"
    report_path.write_text(json.dumps(pre_ready, ensure_ascii=False), encoding="utf-8")
    with pytest.raises(ActivationError, match="preflight_original_not_live_verified"):
        # Sonda fixture no autoriza activación operativa.
        pre_fixture = build_preflight_report(
            db_path, db_selected_explicitly=True, now=closed_at + timedelta(seconds=7),
            provider_probe=_fixture_probe,
        )
        pre_fixture_path = tmp_path / "preflight-fixture.json"
        pre_fixture_path.write_text(json.dumps(pre_fixture, ensure_ascii=False), encoding="utf-8")
        activate_from_preflight(
            pre_fixture_path, "intento operativo con fixture", now=closed_at + timedelta(seconds=8),
            provider_probe=_fixture_probe,
        )
    activated = activate_from_preflight(
        report_path, "nuevo experimento tras archivo legacy", now=closed_at + timedelta(seconds=9),
        provider_probe=_live_fixture_probe, fixture_test_mode=True,
    )
    assert activated["activated"] is True
    assert activated["experiment_id"] and activated["experiment_id"] != "legacy-pred-1"
    conn = sqlite3.connect(str(db_path))
    try:
        new_row = conn.execute("SELECT experiment_id, status, close_kind, data_snapshot_id FROM trial_run WHERE id=1").fetchone()
        assert new_row[0] == activated["experiment_id"]
        assert new_row[1] == "open" and new_row[2] is None and new_row[3] is not None
        assert conn.execute("SELECT COUNT(*) FROM trial_history WHERE experiment_id LIKE '%legacy-fingerprint%'").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM legacy_trial_archive").fetchone()[0] == 1
        assert conn.execute("SELECT experiment_id FROM predictions WHERE id='legacy-pred-1'").fetchone()[0] is None
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. R8: segunda fuente oficial NBA Stats V3 (summary+boxscore) + raw inmutable
# ---------------------------------------------------------------------------
def _nba_stats_payloads(*, status=3, period=4, home_score=110, away_score=100, start="2026-12-17T00:00:00Z"):
    def players(points_list):
        out = []
        for i, (first, last, pts, reb, ast, threes, minutes, comment) in enumerate(points_list):
            out.append({
                "personId": 100 + i, "firstName": first, "familyName": last,
                "comment": comment,
                "statistics": {
                    "minutes": minutes, "points": pts, "reboundsTotal": reb,
                    "assists": ast, "threePointersMade": threes,
                },
            })
        return out
    summary = {
        "meta": {"version": 1, "time": "2026-12-16T19:10:00Z"},
        "boxScoreSummary": {
            "gameId": "0022600374", "gameStatus": status, "gameStatusText": "Final" if status == 3 else "In Progress",
            "period": period, "gameTimeUTC": start, "homeTeamId": 1, "awayTeamId": 2,
            "homeTeam": {"teamId": 1, "teamTricode": "BOS"}, "awayTeam": {"teamId": 2, "teamTricode": "LAL"},
        },
    }
    boxscore = {
        "meta": {"version": 1, "time": "2026-12-16T19:10:00Z"},
        "boxScoreTraditional": {
            "gameId": "0022600374",
            "homeTeam": {
                "teamId": 1, "teamCity": "Boston", "teamName": "Celtics", "teamTricode": "BOS",
                "statistics": {"points": home_score},
                "players": players([
                    ("Test", "Player", 25, 10, 5, 2, "30:00", ""),
                    ("Other", "Player", home_score - 25, 4, 3, 1, "25:00", ""),
                    ("Bench", "Player", 0, 0, 0, 0, "", "DNP - Coach's Decision"),
                ]),
            },
            "awayTeam": {
                "teamId": 2, "teamCity": "Los Angeles", "teamName": "Lakers", "teamTricode": "LAL",
                "statistics": {"points": away_score},
                "players": players([
                    ("Away", "Star", 20, 8, 6, 3, "34:00", ""),
                    ("Away", "Role", away_score - 20, 5, 2, 0, "28:00", ""),
                ]),
            },
        },
    }
    return summary, boxscore


def test_r8_nba_stats_v3_normalization_identity_score_boxscore_and_raw_immutability(tmp_path):
    summary, boxscore = _nba_stats_payloads()
    game = normalize_nba_stats_final(summary, boxscore, "BOS_vs_LAL_2026-12-16", "0022600374")
    assert game["source"] == "NBA" and game["final"] is True
    assert game["provider"] == "stats.nba.com BoxScoreTraditionalV3+BoxScoreSummaryV3"
    assert game["start_time"] == "2026-12-17T00:00:00+00:00"
    assert (game["home"], game["away"], game["home_score"], game["away_score"]) == ("BOS", "LAL", 110, 100)
    assert game["players"]["bench player"]["played"] is False
    assert game["players"]["test player"]["stats"]["player_points"] == 25
    assert game["provider_status_text"] == "Final"

    # Segunda fuente independiente (ESPN normalizado equivalente) coincide.
    espn_equiv = {**game, "source": "ESPN", "game_id": "espn-4019"}
    assert compare_final_evidence(game, espn_equiv)["agree"] is True
    changed = copy.deepcopy(espn_equiv)
    changed["players"]["test player"]["stats"]["player_points"] = 26
    assert compare_final_evidence(game, changed)["agree"] is False

    # No se infiere final por tiempo: gameStatus != 3 devuelve None.
    for status in (1, 2):
        s, b = _nba_stats_payloads(status=status)
        assert normalize_nba_stats_final(s, b, "BOS_vs_LAL_2026-12-16", "0022600374") is None
    # Identidad/boxscore incoherentes se rechazan.
    with pytest.raises(ValueError):
        normalize_nba_stats_final(summary, boxscore, "BOS_vs_LAL_2026-12-17", "0022600374")
    with pytest.raises(ValueError):
        normalize_nba_stats_final(summary, boxscore, "BOS_vs_LAL_2026-12-16", "999")
    bad = copy.deepcopy(boxscore)
    bad["boxScoreTraditional"]["homeTeam"]["statistics"]["points"] = 999
    with pytest.raises(ValueError):
        normalize_nba_stats_final(summary, bad, "BOS_vs_LAL_2026-12-16", "0022600374")
    incomplete = copy.deepcopy(summary)
    incomplete["boxScoreSummary"]["period"] = 3
    with pytest.raises(ValueError):
        normalize_nba_stats_final(incomplete, boxscore, "BOS_vs_LAL_2026-12-16", "0022600374")

    # Raw payload append-only + R8 pending/review/confirmed using normalized NBA/ESPN.
    db = Database(str(tmp_path / "r8-stats.sqlite"))
    r8_now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    raw_a = {"summary": summary, "boxscore": boxscore}
    saved = db.save_result_raw("BOS_vs_LAL_2026-12-16", "NBA", "0022600374", "stats.nba.com", raw_a, captured_at=r8_now)
    assert len(saved["payload_sha256"]) == 64
    conn = db._connect()
    try:
        row = conn.execute("SELECT source, payload_sha256 FROM result_raw_evidence").fetchone()
        assert row["source"] == "NBA" and row["payload_sha256"] == saved["payload_sha256"]
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE result_raw_evidence SET payload_json='{}'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM result_raw_evidence")
        conn.rollback()
    finally:
        conn.close()
    match_key = "BOS_vs_LAL_2026-12-16"
    assert not db.observe_result(match_key, game, r8_now)
    pending = dict(db._connect().execute("SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key,)).fetchone())
    assert pending["state"] == "pending" and pending["confirmed"] == 0 and "ESPN" in pending["reason"]
    disagree = copy.deepcopy(espn_equiv)
    disagree["home_score"] = 111
    assert not db.observe_result(match_key, disagree, r8_now + timedelta(seconds=1))
    review = dict(db._connect().execute("SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key,)).fetchone())
    assert review["state"] == "review" and review["confirmed"] == 0
    # Un partido distinto confirma con acuerdo.
    match_key2 = "BOS_vs_LAL_2026-12-14"
    s2, b2 = _nba_stats_payloads(start="2026-12-15T00:00:00Z")
    game2 = normalize_nba_stats_final(s2, b2, match_key2, "0022600374")
    espn2 = {**game2, "source": "ESPN", "game_id": "espn-2"}
    assert not db.observe_result(match_key2, game2, r8_now)
    assert db.observe_result(match_key2, espn2, r8_now + timedelta(seconds=1))
    assert db.official_game(match_key2)["home_score"] == 110
    evidence = db._connect().execute("SELECT source, COUNT(*) n FROM result_evidence WHERE match_key=? GROUP BY source", (match_key2,)).fetchall()
    assert {r["source"]: r["n"] for r in evidence} == {"NBA": 1, "ESPN": 1}


def test_fetch_nba_final_candidate_saves_raw_before_normalization(tmp_path, monkeypatch):
    from collectors import results

    summary, boxscore = _nba_stats_payloads()
    monkeypatch.setattr(results, "fetch_nba_stats_raw", lambda game_id, timeout=20: (summary, boxscore, 3))
    candidate = results.fetch_nba_final_candidate(
        "BOS_vs_LAL_2026-12-16", "0022600374",
        expected_start_time="2026-12-17T00:00:00+00:00",
    )
    assert candidate["normalized"] is not None and candidate["raw_payload_sha256"]
    assert candidate["normalized"]["raw_payload_sha256"] == candidate["raw_payload_sha256"]


# ---------------------------------------------------------------------------
# 3. Availability R7: alcance por equipo/partido, sin confundir cobertura con 98 %
# ---------------------------------------------------------------------------
def _availability_market():
    return {
        "events": {
            "BOS_vs_LAL_2026-12-01": {"home_abbr": "BOS", "away_abbr": "LAL"},
            "DAL_vs_PHI_2026-12-02": {"home_abbr": "PHI", "away_abbr": "DAL"},
        },
        "props": [
            {"match_key": "BOS_vs_LAL_2026-12-01", "player": "A"},
            {"match_key": "DAL_vs_PHI_2026-12-02", "player": "B"},
        ],
    }


def test_availability_policy_event_scope_and_temporal_rules():
    now = NOW
    injuries = {
        "official_report_at": now.isoformat(),
        "by_event": {
            "BOS_vs_LAL_2026-12-01": {"teams": {"BOS": "submitted", "LAL": "submitted"}},
            "DAL_vs_PHI_2026-12-02": {"teams": {"DAL": "not_submitted", "PHI": "submitted"}},
        },
    }
    coverage = assess_availability_coverage(_availability_market(), injuries, now)
    assert coverage["policy"] == "availability_both_teams_submitted_v1"
    assert coverage["status"] == "ok"
    assert coverage["report_events_total"] == 2
    assert coverage["report_events_eligible"] == 1
    assert coverage["report_events_excluded"] == 1
    assert list(coverage["report_excluded_event_keys"]) == ["DAL_vs_PHI_2026-12-02"]
    assert coverage["team_cells"] == {"submitted": 3, "not_submitted": 1, "missing": 0, "unknown": 0}
    # Solo DAL no envió reporte; PHI sí envió su celda, pero su partido queda excluido.
    assert coverage["excluded_teams"] == {"DAL": "availability_team_not_submitted"}
    assert coverage["opportunities_total"] == 2
    assert coverage["opportunities_eligible"] == 1
    assert coverage["opportunities_excluded"] == 1
    assert coverage["opportunity_exclusion_reasons"].get("availability_team_not_submitted") == 1
    assert "no es el umbral 98 %" in coverage["coverage_note"]

    annotated, cov2 = annotate_market_availability(_availability_market(), injuries, now)
    assert annotated["props"][0]["availability_eligible"] is True
    assert annotated["props"][1]["availability_eligible"] is False
    assert annotated["events"]["DAL_vs_PHI_2026-12-02"]["availability_reason"].startswith("availability_team_not_submitted")
    # La copia anotada no modifica la entrada original.
    assert "availability_eligible" not in _availability_market()["props"][0]

    # Equipo ausente del reporte → desconocido, nunca saludable.
    missing_team = {
        "official_report_at": now.isoformat(),
        "by_event": {"BOS_vs_LAL_2026-12-01": {"teams": {"BOS": "submitted"}}},
    }
    ev_missing = assess_event_availability(
        "BOS_vs_LAL_2026-12-01", {"home_abbr": "BOS", "away_abbr": "LAL"}, missing_team, now
    )
    assert ev_missing["eligible"] is False and "availability_team_report_missing" in ev_missing["reason"]
    assert assess_event_availability("BOS_vs_LAL_2026-12-01", {"home_abbr": "BOS", "away_abbr": "LAL"}, {"official_report_at": now.isoformat(), "by_event": {}}, now)["reason"] == "event_missing_in_official_report"

    # Error de proveedor, dato obsoleto y timestamp futuro.
    err = assess_event_availability("BOS_vs_LAL_2026-12-01", {"home_abbr": "BOS", "away_abbr": "LAL"}, {"availability_error": "network down"}, now)
    assert err["eligible"] is False and err["official_report_status"] == "error"
    stale_data = {"official_report_at": (now - timedelta(minutes=181)).isoformat(), "by_event": injuries["by_event"]}
    stale = assess_event_availability("BOS_vs_LAL_2026-12-01", {"home_abbr": "BOS", "away_abbr": "LAL"}, stale_data, now)
    assert stale["eligible"] is False and stale["official_report_status"] == "stale"
    future = {"official_report_at": (now + timedelta(minutes=20)).isoformat(), "by_event": injuries["by_event"]}
    assert assess_event_availability("BOS_vs_LAL_2026-12-01", {"home_abbr": "BOS", "away_abbr": "LAL"}, future, now)["official_report_status"] == "error"

    # Reporte posterior a issued_at no vuelve elegible la predicción.
    event = {"home_abbr": "BOS", "away_abbr": "LAL"}
    late_report = assess_pick_availability(
        "BOS_vs_LAL_2026-12-01", (now - timedelta(minutes=10)).isoformat(), event, injuries, now
    )
    assert late_report["eligible"] is False and late_report["reason"] == "availability_report_after_issued_at"
    on_time = assess_pick_availability(
        "BOS_vs_LAL_2026-12-01", (now + timedelta(minutes=1)).isoformat(), event, injuries, now
    )
    assert on_time["eligible"] is True


def test_preflight_partial_availability_excludes_only_affected_event(tmp_path, monkeypatch):
    db_path = tmp_path / "partial-avail.sqlite"
    now = NOW
    db = Database(str(db_path))
    _seed_preflight_fixtures(db, now, injuries={
        "by_player": {}, "by_team": {}, "official_report_at": now.isoformat(),
        "by_event": {
            MATCH: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {"BOS": [], "LAL": []}},
            "DAL_vs_PHI_2026-12-02": {"teams": {"DAL": "not_submitted", "PHI": "submitted"}, "by_team": {}},
        },
    })
    report = build_preflight_report(db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    assert report["verdict"] == "READY"
    source_check = next(c for c in report["checks"] if c["id"] == "providers.inference_sources_fresh")
    assert source_check["status"] == "passed"
    avail = source_check["details"]["sources"]["availability"]
    assert avail["status"] == "ok"
    assert avail["policy"] == "availability_both_teams_submitted_v1"
    assert avail["coverage"]["report_events_eligible"] == 1
    assert avail["coverage"]["report_events_excluded"] == 1
    assert avail["coverage"]["excluded_teams"] == {"DAL": "availability_team_not_submitted"}

    # Si solo hay eventos sin reporte, R7 bloquea availability y M0 no tiene elegibles.
    db2_path = tmp_path / "all-not-submitted.sqlite"
    db2 = Database(str(db2_path))
    _seed_preflight_fixtures(db2, now, injuries={
        "by_player": {}, "by_team": {}, "official_report_at": now.isoformat(),
        "by_event": {MATCH: {"teams": {"BOS": "not_submitted", "LAL": "not_submitted"}, "by_team": {}}},
    })
    report2 = build_preflight_report(db2_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    source_check2 = next(c for c in report2["checks"] if c["id"] == "providers.inference_sources_fresh")
    m0_check2 = next(c for c in report2["checks"] if c["id"] == "providers.m0_two_sided_market_evidence")
    assert source_check2["status"] == "blocked"
    assert source_check2["details"]["sources"]["availability"]["status"] == "not_submitted"
    assert m0_check2["status"] == "blocked"
    assert m0_check2["reason"] == "no_availability_eligible_pregame_props"


# ---------------------------------------------------------------------------
# 4. M0 / props prepartido: embudo trazable y sin contar live como evidencia
# ---------------------------------------------------------------------------
def test_prop_pipeline_trace_counts_reasons_and_m0_power_devig():
    now = NOW
    start = now + timedelta(hours=2)
    start_later = now + timedelta(days=1)
    events = {
        "BOS_vs_LAL_2026-12-01": {"start_time": start.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL", "game_state": "pre",
                                   "schedule_verification": {"status": "confirmed"}},
        "DAL_vs_PHI_2026-12-02": {"start_time": start_later.isoformat(), "home_abbr": "PHI", "away_abbr": "DAL", "game_state": "pre",
                                   "schedule_verification": {"status": "confirmed"}},
        "BKN_vs_NYK_2026-12-03": {"start_time": (start_later + timedelta(days=1)).isoformat(), "home_abbr": "NYK", "away_abbr": "BKN", "game_state": "pre",
                                   "schedule_conflict": True, "schedule_verification": {"status": "conflict"}},
    }
    base = {"match_key": "BOS_vs_LAL_2026-12-01", "player": "Test Player", "market": "player_points", "line": 20.5,
            "over_odds": 1.90, "under_odds": 1.95, "bookmaker": "BetPlay",
            "captured_at": (now - timedelta(minutes=2)).isoformat(), "start_time": start.isoformat()}
    props = [
        base,
        {**base, "player": "Live", "is_live": True},
        {**base, "player": "OneSided", "under_odds": None},
        {**base, "player": "Future", "captured_at": (now + timedelta(hours=1)).isoformat()},
        {**base, "match_key": "DAL_vs_PHI_2026-12-02", "player": "Affected"},
        {**base, "player": "MissingOdds", "over_odds": None, "under_odds": None},
        {**base, "player": "InvalidOdds", "over_odds": 1.0, "under_odds": 1.9},
        {**base, "player": "MissingLine", "line": None},
        {**base, "player": "MissingBook", "bookmaker": ""},
        {**base, "player": "MissingTime", "captured_at": None},
        {"match_key": "BOS_vs_LAL_2026-12-01", "player": "MissingEvent", "match_key": "XXX_vs_YYY_2026-12-04", "captured_at": now.isoformat()},
        {**base, "match_key": "BKN_vs_NYK_2026-12-03", "player": "Conflict"},
    ]
    market = {"events": events, "props": props}
    injuries = {
        "official_report_at": now.isoformat(),
        "by_event": {
            "BOS_vs_LAL_2026-12-01": {"teams": {"BOS": "submitted", "LAL": "submitted"}},
            "DAL_vs_PHI_2026-12-02": {"teams": {"DAL": "not_submitted", "PHI": "submitted"}},
            "BKN_vs_NYK_2026-12-03": {"teams": {"BKN": "submitted", "NYK": "submitted"}},
        },
    }
    raw = {"events": events, "props": props}
    player_stats = {
        normalize_name(name): {"player": name, "team": team, "player_id": f"id-{i}"}
        for i, (name, team) in enumerate([
            ("Test Player", "BOS"), ("Live", "BOS"), ("OneSided", "BOS"),
            ("Future", "BOS"), ("Affected", "PHI"), ("MissingOdds", "BOS"),
            ("InvalidOdds", "BOS"), ("MissingLine", "BOS"), ("MissingBook", "BOS"),
            ("MissingTime", "BOS"), ("Conflict", "NYK"),
        ])
    }
    roster_meta = {"snapshot_id": 1, "captured_at": now.isoformat()}
    audit = audit_prop_pipeline(
        market, injuries, now, raw_market_data=raw,
        player_stats=player_stats, roster_meta=roster_meta,
    )
    c = audit["counts"]
    assert c["props_received_raw"] == 12 and c["props_normalized"] == 12
    assert c["events_total"] == 3 and c["events_with_props"] == 3
    assert c["live_excluded"] == 1
    assert c["pregame_candidates"] == 9
    assert c["availability_eligible_pregame"] == 8
    assert c["valid_two_sided"] == 1 and c["m0_calculable"] == 1
    ex = audit["exclusions"]
    assert ex["live"] == 1
    assert ex["availability_team_not_submitted"] == 1
    assert ex["missing_event"] == 1
    assert ex["schedule_conflict"] == 1
    assert ex["one_sided"] == 1
    assert ex["missing_odds"] == 1
    assert ex["invalid_odds"] == 1
    assert ex["missing_line"] == 1
    assert ex["missing_bookmaker"] == 1
    assert ex["timestamp_missing_or_invalid"] == 1
    assert ex["timestamp_after_emission"] == 1
    m0 = audit["m0"]
    assert m0["valid_two_sided"] == 1 and m0["method"].startswith("power_devig")
    assert m0["no_vig_fair_prob_sum_errors"] == 0
    assert m0["coverage_pct_of_pregame"] == 11.11
    assert m0["avg_overround_vig_pct"] is not None
    sample = m0["sample_contracts"][0]
    assert sample["match_key"] == "BOS_vs_LAL_2026-12-01"
    assert sample["p_over_novig"] + sample["p_under_novig"] == pytest.approx(1.0, abs=1e-6)
    assert sample["captured_at"] < now.isoformat()
    assert audit["events"]["schedule_conflicts"] == 1
    # No se mutó el payload de entrada.
    assert "availability_eligible" not in market["events"]["BOS_vs_LAL_2026-12-01"]


def test_preflight_m0_all_live_is_not_reported_as_total_absence(tmp_path):
    db_path = tmp_path / "live-only.sqlite"
    now = NOW
    db = Database(str(db_path))
    start = now - timedelta(minutes=30)
    _seed_preflight_fixtures(
        db, now,
        events={MATCH: {"start_time": start.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL", "is_live": True}},
        props=[{
            "match_key": MATCH, "player": "Test Player", "market": "player_points",
            "market_code": "player_points", "line": 20.5, "side": "over",
            "over_odds": 1.90, "under_odds": None, "bookmaker": "BetPlay",
            "captured_at": now.isoformat(), "start_time": start.isoformat(), "is_live": True,
        }],
    )
    report = build_preflight_report(db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    m0 = next(c for c in report["checks"] if c["id"] == "providers.m0_two_sided_market_evidence")
    assert m0["status"] == "blocked"
    assert m0["reason"] == "no_pregame_props"
    assert m0["details"]["total_contracts"] == 1
    assert m0["details"]["live_excluded"] == 1
    assert m0["details"]["pregame_props"] == 0
    assert m0["details"]["valid_two_sided"] == 0
    assert "live_excluded" in m0["details"]["pipeline"]["counts"]
    assert m0["details"]["pipeline"]["counts"]["live_excluded"] == 1


def test_refresh_filters_availability_excluded_props_and_keeps_diagnostic_lineage(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus

    now = datetime.now(timezone.utc)
    start_dt = now + timedelta(hours=4)
    from zoneinfo import ZoneInfo
    match_date = start_dt.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    match_key = f"BOS_vs_LAL_{match_date}"
    away_key = f"DAL_vs_PHI_{match_date}"
    db = Database(str(tmp_path / "refresh-availability.sqlite"))
    monkeypatch.setattr(server, "db", db)
    _insert_snapshot(db, "player_stats", {"test player": {
        "player": "Test Player", "team": "BOS", "min_season": 32.0,
        "game_logs": {"player_points": [20, 21, 22, 23, 24, 25]},
        "season": {"player_points": 22.0},
    }}, now)
    _insert_snapshot(db, "team_metrics", {"BOS": {"pace": 100.0}, "LAL": {"pace": 101.0}}, now)
    _insert_snapshot(db, "player_std", {"test player": {"std": 5.0, "n": 12}}, now)
    start = start_dt.isoformat()
    raw = {
        "events": {
            match_key: {"start_time": start, "home_abbr": "BOS", "away_abbr": "LAL", "provider": "original"},
            away_key: {"start_time": start, "home_abbr": "PHI", "away_abbr": "DAL", "provider": "original"},
        },
        "props": [
            {"match_key": match_key, "player": "Test Player", "market": "player_points", "line": 20.5,
             "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay", "captured_at": now.isoformat(), "start_time": start},
            {"match_key": away_key, "player": "Affected Player", "market": "player_points", "line": 20.5,
             "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay", "captured_at": now.isoformat(), "start_time": start},
        ],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    import collectors.availability as avail_mod
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events: {
        **injuries,
        "official_report_at": now.isoformat(),
        "by_event": {
            match_key: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {"BOS": [], "LAL": []}},
            away_key: {"teams": {"DAL": "not_submitted", "PHI": "submitted"}, "by_team": {}},
        },
    })
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db: {"games": []})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)
    captured = {}
    pick = {
        "kind": "prop", "player": "Test Player", "match_key": match_key,
        "market_code": "player_points", "side": "over", "line": 20.5, "bookmaker": "BetPlay", "odds": 1.9,
        "start_time": start, "model_probability": 0.65, "market_probability": 0.52,
        "push_probability": 0.0, "est_prob_pct": 65, "market_prob_pct": 52, "stats_prob_pct": 60,
        "needs_review": False, "market_style": "two_way", "bettable": True, "signal_status": "BETTABLE", "tier": "A",
    }

    def fake_analysis(**kwargs):
        captured["props"] = kwargs["colombia_data"]["props"]
        return {"summary": {"version": config.VERSION}, "tier_a": [pick], "tier_b": [], "tier_c": [],
                "parlays": [], "candidate_audit": []}

    monkeypatch.setattr(server, "run_full_analysis", fake_analysis)
    from zoneinfo import ZoneInfo
    bogota = ZoneInfo("America/Bogota")
    scope_day = "today" if start_dt.astimezone(bogota).date() == now.astimezone(bogota).date() else "tomorrow"
    result = server.perform_refresh(False, scope_day=scope_day)
    assert result["ok"] is True
    # El análisis solo recibe el prop del partido con ambos equipos reportados.
    assert [p["player"] for p in captured["props"]] == ["Test Player"]
    assert captured["props"][0]["availability_eligible"] is True
    conn = db._connect()
    try:
        raw_snap = conn.execute(
            "SELECT id, payload_json FROM snapshots WHERE kind='colombia_raw' ORDER BY id LIMIT 1"
        ).fetchone()
        input_snap = conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='colombia_input' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        raw_json = json.loads(raw_snap["payload_json"])
        input_json = json.loads(input_snap["payload_json"])
        assert len(raw_json["props"]) == 2 and "availability_eligible" not in raw_json["props"][0]
        assert len(input_json["props"]) == 2
        assert input_json["props"][1]["availability_eligible"] is False
        pred = conn.execute("SELECT experiment_id, payload_json FROM predictions").fetchone()
        assert pred["experiment_id"] is None
        payload = json.loads(pred["payload_json"])
        assert payload["signal_status"] == "PAPER_SIGNAL" and payload["payout"]["stake_cop"] == 0
        lineage = conn.execute("SELECT role FROM prediction_lineage WHERE prediction_id=?", (pick["prediction_id"],)).fetchall()
        assert {"colombia_raw_provider", "colombia_market_input", "analysis_context"} <= {r["role"] for r in lineage}
        saved_picks = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='picks' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0])
        assert saved_picks["summary"]["availability_coverage"]["report_events_excluded"] == 1
        assert saved_picks["summary"]["props_funnel"]["counts"]["valid_two_sided"] == 1
        assert saved_picks["summary"]["availability_excluded_from_analysis"] == 1
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. API slate: date range, props funnel and per-event availability
# ---------------------------------------------------------------------------
def test_api_slate_exposes_single_or_multi_day_range_props_funnel_and_availability(tmp_path, monkeypatch):
    from api import server

    now = datetime.now(timezone.utc)
    from zoneinfo import ZoneInfo
    start1 = now + timedelta(hours=2)
    start2 = now + timedelta(days=2)
    date1 = start1.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    date2 = start2.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    key1 = f"BOS_vs_LAL_{date1}"
    key2 = f"DAL_vs_PHI_{date2}"
    db = Database(str(tmp_path / "slate-api.sqlite"))
    monkeypatch.setattr(server, "db", db)
    market = {
        "events": {
            key1: {"start_time": start1.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL",
                   "home_team": "Boston Celtics", "away_team": "Los Angeles Lakers",
                   "game_state": "pre", "schedule_verification": {"status": "confirmed"}},
            key2: {"start_time": start2.isoformat(), "home_abbr": "PHI", "away_abbr": "DAL",
                   "home_team": "Philadelphia 76ers", "away_team": "Dallas Mavericks",
                   "game_state": "pre", "schedule_verification": {"status": "confirmed"}},
        },
        "props": [
            {"match_key": key1, "player": "Test Player", "market": "player_points",
             "line": 20.5, "over_odds": 1.9, "under_odds": 1.95, "bookmaker": "BetPlay",
             "captured_at": (now - timedelta(minutes=3)).isoformat(), "start_time": start1.isoformat()},
            {"match_key": key2, "player": "Other", "market": "player_points",
             "line": 20.5, "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay",
             "captured_at": (now - timedelta(minutes=3)).isoformat(), "start_time": start2.isoformat()},
            {"match_key": key1, "player": "Live Prop", "market": "player_points",
             "line": 20.5, "over_odds": 1.9, "under_odds": None, "bookmaker": "BetPlay",
             "captured_at": now.isoformat(), "start_time": start1.isoformat(), "is_live": True},
        ],
        "markets": [], "book_counts": {"BetPlay": 3}, "errors": {}, "scraper_stats": {},
    }
    _insert_snapshot(db, "player_stats", {
        "test player": {"player": "Test Player", "team": "BOS", "player_id": "p1"},
        "other": {"player": "Other", "team": "PHI", "player_id": "p2"},
        "live prop": {"player": "Live Prop", "team": "BOS", "player_id": "p3"},
    }, now)
    _insert_snapshot(db, "colombia_raw", market, now)
    _insert_snapshot(db, "injuries", {
        "official_report_at": now.isoformat(),
        "by_event": {
            key1: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {}},
            key2: {"teams": {"DAL": "not_submitted", "PHI": "submitted"}, "by_team": {}},
        },
    }, now)
    _insert_snapshot(db, "b2b", {"team_b2b_by_date": {date1: {"BOS": "b2b"}, date2: {"PHI": "3in4"}}}, now)
    # petición sin token: api_slate devuelve payload público en games
    payload = server.api_slate()
    assert payload["count"] == 2
    assert payload["date_range"]["is_single_day"] is False
    assert len(payload["date_range"]["distinct_dates"]) == 2
    ps = payload["props_summary"]
    assert ps["policy"] == "availability_both_teams_submitted_v1"
    assert ps["received_props"] == 3
    assert ps["live_excluded"] == 1
    assert ps["pregame_candidates"] == 2
    assert ps["availability_eligible_pregame"] == 1
    assert ps["pregame_eligible"] == 1
    assert ps["valid_two_sided"] == 1
    assert ps["m0_calculable"] == 1
    assert ps["m0_avg_overround_vig_pct"] is not None
    assert ps["identity"]["unique_offers_verified"] == 3
    avail = payload["availability_summary"]
    assert avail["report_events_eligible"] == 1 and avail["report_events_excluded"] == 1
    assert avail["excluded_teams"] == {"DAL": "availability_team_not_submitted"}
    games = {g["match_key"]: g for g in payload["games"]}
    assert games[key1]["availability_eligible"] is True
    assert games[key1]["props_pregame_count"] == 1
    assert games[key1]["props_live_count"] == 1
    assert games[key2]["availability_eligible"] is False
    assert "availability_team_not_submitted" in games[key2]["availability_reason"]

    # Un solo día → is_single_day True.
    db2 = Database(str(tmp_path / "slate-single.sqlite"))
    monkeypatch.setattr(server, "db", db2)
    _insert_snapshot(db2, "player_stats", {
        "test player": {"player": "Test Player", "team": "BOS", "player_id": "p1"},
        "live prop": {"player": "Live Prop", "team": "BOS", "player_id": "p3"},
    }, now)
    market_single = copy.deepcopy(market)
    market_single["events"] = {key1: market["events"][key1]}
    market_single["props"] = [market["props"][0]]
    _insert_snapshot(db2, "colombia_raw", market_single, now)
    _insert_snapshot(db2, "injuries", {
        "official_report_at": now.isoformat(),
        "by_event": {key1: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {}}},
    }, now)
    single = server.api_slate()
    assert single["date_range"]["is_single_day"] is True
