"""Fase 14: baseline/rebaseline compatibility guards and deterministic offline replay."""
from __future__ import annotations

import copy
import hashlib
import json
import os
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

import config
from storage.baseline import validate_baseline_compatibility
from storage.db import Database
from tools.freeze_baseline import freeze_baseline
from tools.replay_analysis import replay_run
from tools.start_prospective_trial import ActivationError, activate_from_preflight
from tools.trial_preflight import build_preflight_report
from utils.model_identity import model_fingerprint


def _sha(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _insert(db: Database, kind: str, payload: dict, created_at: datetime):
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


def _seed_ready_db(db_path: Path, now: datetime):
    db = Database(str(db_path))
    start = now + timedelta(hours=4)
    match_key = f"BOS_vs_LAL_{start.astimezone(ZoneInfo('America/New_York')).date().isoformat()}"
    market = {
        "events": {match_key: {"start_time": start.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL", "match_name": "Lakers @ Celtics"}},
        "props": [{
            "match_key": match_key, "player": "Test Player", "canonical_player": "Test Player",
            "market": "player_points", "market_code": "player_points", "line": 20.5,
            "over_odds": 1.90, "under_odds": 1.90, "bookmaker": "BetPlay",
            "captured_at": (now - timedelta(minutes=1)).isoformat(), "start_time": start.isoformat(),
        }],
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
    injuries = {
        "by_player": {}, "by_team": {}, "official_report_at": now.isoformat(),
        "by_event": {match_key: {"teams": {"BOS": "submitted", "LAL": "submitted"}, "by_team": {"BOS": [], "LAL": []}}},
    }
    for kind, payload in {
        "colombia_raw": market,
        "player_stats": player_stats,
        "team_metrics": {"BOS": {"pace": 100.0, "off_rtg": 114.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "off_rtg": 111.0, "def_rtg": 110.0}},
        "player_std": {"test player": {"std": 5.0, "n": 12, "source": "empirical_direct"}},
        "injuries": injuries,
        "b2b": {"b2b_teams": [], "team_b2b_type": {}, "team_b2b_by_date": {}},
    }.items():
        _insert(db, kind, payload, now)
    return db, match_key


def _closed_with_baseline(tmp_path: Path, name="baseline.sqlite"):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / name
    db, match_key = _seed_ready_db(db_path, now)
    first = db.start_trial_once(now - timedelta(minutes=5))
    db.close_experiment(first["experiment_id"], "cierre previo a rebaseline", now=now - timedelta(minutes=2))
    manifest = freeze_baseline(
        db_path=db_path, backup_dir=tmp_path / "backups", label="rebaseline",
        now=now - timedelta(seconds=10), rebaseline=True,
        reason="compatibilidad obligatoria de baseline",
    )
    return db_path, db, manifest, now, match_key


# ---------------------------------------------------------------------------
# Baseline compatibility
# ---------------------------------------------------------------------------
def test_compatible_baseline_passes_preflight_and_is_not_age_invalidated(tmp_path):
    db_path, db, manifest, now, _ = _closed_with_baseline(tmp_path)
    manifest_written = json.loads(Path(manifest["manifest_path"]).read_text(encoding="utf-8"))
    assert manifest_written["integrity_check"] == "ok"
    assert manifest_written["foreign_key_check"] == []
    assert manifest_written["manifest_path"] == manifest["manifest_path"]
    assert Path(manifest["backup_path"]).is_file()

    conn = db._connect()
    try:
        result = validate_baseline_compatibility(
            conn, db_path=db_path,
            current_fingerprint=model_fingerprint(),
            current_version=config.VERSION,
            current_policy=config.MODEL_POLICY,
            trial_record=dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()),
        )
    finally:
        conn.close()
    assert result["passed"] is True and result["status"] == "passed"
    assert result["selected_snapshot_id"] == manifest["data_snapshot_id"]
    assert result["selected_snapshot_kind"] == "rebaseline_seed"
    assert result["backup_sha256_verified"] is True
    assert result["manifest_sha256"] and result["backup_sha256_actual"] == manifest["backup_sha256"]
    assert result["checks"]["manifest"] is True and result["checks"]["backup"] is True
    assert result["checks"]["snapshot_fingerprint"] is True
    assert result["checks"]["snapshot_version"] is True
    assert result["checks"]["snapshot_policy"] is True

    report = build_preflight_report(db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    assert report["verdict"] == "READY"
    bc = next(c for c in report["checks"] if c["id"] == "local.baseline_compatibility")
    assert bc["status"] == "passed" and bc["reason"] is None
    assert bc["details"]["selected_snapshot_id"] == manifest["data_snapshot_id"]
    assert report["trial"]["can_activate_new_experiment"] is True

    # Age alone never invalidates an identity-compatible frozen baseline:
    # build an old closed trial + old valid rebaseline and validate at a later date.
    old_path = tmp_path / "old-baseline.sqlite"
    old_db = Database(str(old_path))
    old_now = datetime(2020, 1, 2, 12, 0, tzinfo=timezone.utc)
    with old_db._transaction() as c:
        c.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, closed_at, close_reason, prediction_count)
               VALUES (1, ?, ?, ?, ?, ?, 'old-exp', 'closed', ?, 'closed old', 0)""",
            ((old_now - timedelta(days=5)).isoformat(), (old_now - timedelta(days=1)).isoformat(),
             "a" * 64, config.MODEL_POLICY, "a" * 64, old_now.isoformat()),
        )
    old_manifest = freeze_baseline(
        db_path=old_path, backup_dir=tmp_path / "backups", label="rebaseline-old",
        now=old_now + timedelta(minutes=1), rebaseline=True,
        reason="baseline antiguo compatible",
    )
    old_conn = old_db._connect()
    try:
        old_result = validate_baseline_compatibility(
            old_conn, db_path=old_path,
            current_fingerprint=model_fingerprint(),
            current_version=config.VERSION,
            current_policy=config.MODEL_POLICY,
            trial_record=dict(old_conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()),
        )
    finally:
        old_conn.close()
    assert old_result["passed"] is True
    assert old_manifest["data_snapshot_id"] == old_result["selected_snapshot_id"]


def test_baseline_identity_mismatches_version_policy_and_config(tmp_path):
    db_path, db, manifest, now, _ = _closed_with_baseline(tmp_path)
    conn = db._connect()
    try:
        row = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        fp = model_fingerprint()
        wrong_fp = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint="f" * 64,
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
        assert wrong_fp["passed"] is False
        assert "baseline_fingerprint_mismatch" in wrong_fp["reasons"]
        wrong_version = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=fp,
            current_version="9.9.9", current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
        assert "baseline_version_mismatch" in wrong_version["reasons"]
        wrong_policy = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=fp,
            current_version=config.VERSION, current_policy="other-policy",
            trial_record=row,
        )
        assert "baseline_policy_mismatch" in wrong_policy["reasons"]
    finally:
        conn.close()

    # Effective config change alters the fingerprint and must block preflight.
    old_k_edge = config.K_EDGE
    try:
        config.K_EDGE = old_k_edge + 1
        report = build_preflight_report(
            db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe,
        )
        assert report["verdict"] == "BLOCKED"
        bc = next(c for c in report["checks"] if c["id"] == "local.baseline_compatibility")
        assert bc["status"] == "blocked"
        assert "baseline_fingerprint_mismatch" in (bc["reason"] or "")
        assert any("baseline_fingerprint_mismatch" in r for r in report["blocking_reasons"])
        assert report["trial"]["can_activate_new_experiment"] is False
        trial_check = next(c for c in report["checks"] if c["id"] == "local.trial_state")
        assert trial_check["status"] == "blocked"
        assert "baseline_fingerprint_mismatch" in (trial_check["reason"] or "")
    finally:
        config.K_EDGE = old_k_edge


def test_invalid_snapshot_manifest_and_backup_inconsistencies_block(tmp_path):
    # Invalid manual snapshot (no valid payload/manifest/provenance).
    bad_path = tmp_path / "bad-snapshot.sqlite"
    bad_db = Database(str(bad_path))
    now = datetime.now(timezone.utc)
    with bad_db._transaction() as c:
        c.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, closed_at, close_reason, prediction_count)
               VALUES (1, ?, ?, ?, ?, ?, NULL, 'closed', ?, 'legacy', 0)""",
            ((now - timedelta(days=5)).isoformat(), (now - timedelta(days=1)).isoformat(),
             "a" * 64, config.MODEL_POLICY, "a" * 64, now.isoformat()),
        )
        c.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, 'rebaseline_seed', ?)",
            (now.isoformat(), json.dumps({"kind": "rebaseline_seed", "label": "bad"})),
        )
    bc = bad_db._connect()
    try:
        row = dict(bc.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        res = validate_baseline_compatibility(
            bc, db_path=bad_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
    finally:
        bc.close()
    assert res["passed"] is False
    assert "baseline_snapshot_fingerprint_invalid" in res["reasons"]
    assert "baseline_manifest_missing" in res["reasons"]
    assert "baseline_rebaseline_reason_missing" in res["reasons"]

    # Inconsistent manifest fingerprint, backup sha and mutated backup.
    db_path, db, manifest, _, _ = _closed_with_baseline(tmp_path, "manifest.sqlite")
    manifest_path = Path(manifest["manifest_path"])
    backup_path = Path(manifest["backup_path"])
    original_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    conn = db._connect()
    try:
        row = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        os.chmod(manifest_path, 0o644)
        tampered = copy.deepcopy(original_manifest)
        tampered["model_fingerprint"] = "0" * 64
        manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
        res_manifest = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
        assert "baseline_manifest_mismatch" in res_manifest["reasons"]

        tampered = copy.deepcopy(original_manifest)
        tampered["backup_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(tampered), encoding="utf-8")
        res_sha = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
        assert "baseline_backup_sha256_mismatch" in res_sha["reasons"]

        manifest_path.write_text(json.dumps(original_manifest), encoding="utf-8")
        os.chmod(backup_path, 0o644)
        backup_path.write_bytes(backup_path.read_bytes() + b"tampered")
        res_backup = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
        assert "baseline_backup_sha256_mismatch" in res_backup["reasons"]
    finally:
        conn.close()


def test_insufficient_rebaseline_and_reuse_are_blocked(tmp_path):
    now = datetime.now(timezone.utc)
    db_path = tmp_path / "reuse.sqlite"
    db, _ = _seed_ready_db(db_path, now)
    first = db.start_trial_once(now - timedelta(minutes=5))
    db.close_experiment(first["experiment_id"], "cierre 1", now=now - timedelta(minutes=2))
    conn = db._connect()
    try:
        row = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        none_res = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row,
        )
    finally:
        conn.close()
    assert none_res["passed"] is False
    assert "baseline_rebaseline_required" in none_res["reasons"]

    manifest = freeze_baseline(
        db_path=db_path, backup_dir=tmp_path / "backups", label="rebaseline",
        now=now, rebaseline=True, reason="rebaseline válido para segundo trial",
    )
    pre = build_preflight_report(db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    assert pre["verdict"] == "READY"
    # Reusing the same rebaseline to replace a later experiment is blocked.
    report_path = tmp_path / "pre.json"
    report_path.write_text(json.dumps(pre, ensure_ascii=False), encoding="utf-8")
    second = activate_from_preflight(
        report_path, "segundo trial", now=now + timedelta(seconds=1),
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    assert second["activated"] is True
    db.close_experiment(second["experiment_id"], "cierre 2", now=now + timedelta(seconds=2))
    conn = db._connect()
    try:
        row2 = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        reused = validate_baseline_compatibility(
            conn, db_path=db_path, current_fingerprint=model_fingerprint(),
            current_version=config.VERSION, current_policy=config.MODEL_POLICY,
            trial_record=row2,
        )
    finally:
        conn.close()
    assert reused["passed"] is False
    assert "baseline_rebaseline_not_after_previous_seed" in reused["reasons"]
    assert "baseline_rebaseline_already_consumed" in reused["reasons"]
    pre2 = build_preflight_report(
        db_path, db_selected_explicitly=True, now=now + timedelta(seconds=3),
        provider_probe=_fixture_probe,
    )
    assert pre2["verdict"] == "BLOCKED"
    trial_check = next(c for c in pre2["checks"] if c["id"] == "local.trial_state")
    assert trial_check["status"] == "blocked"


def test_activation_transaction_rejects_identity_change_even_with_ready_report(tmp_path, monkeypatch):
    db_path, db, manifest, now, _ = _closed_with_baseline(tmp_path, "activation-change.sqlite")
    report = build_preflight_report(db_path, db_selected_explicitly=True, now=now, provider_probe=_fixture_probe)
    assert report["verdict"] == "READY"
    report_path = tmp_path / "ready.json"
    report_path.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")

    # First verify a clean activation works and records baseline metadata.
    prepared = copy.deepcopy(report)
    prepared_path = tmp_path / "ready-clean.json"
    prepared_path.write_text(json.dumps(prepared, ensure_ascii=False), encoding="utf-8")
    clean = activate_from_preflight(
        prepared_path, "activación limpia", now=now + timedelta(seconds=1),
        provider_probe=_fixture_probe, fixture_test_mode=True,
    )
    assert clean["activated"] is True
    conn = db._connect()
    try:
        seed_id = conn.execute("SELECT data_snapshot_id FROM trial_run WHERE id=1").fetchone()[0]
        seed_payload = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (seed_id,)
        ).fetchone()[0])
        assert seed_payload["baseline_validation"]["passed"] is True
        assert seed_payload["baseline_validation"]["selected_snapshot_id"] == manifest["data_snapshot_id"]
    finally:
        conn.close()

    # Second closed cycle with fresh baseline; then inject a fingerprint change
    # between report validation and the activation transaction.
    clean_exp = db.trial_status(now + timedelta(seconds=2))["experiment_id"]
    db.close_experiment(clean_exp, "cierre", now=now + timedelta(seconds=2))
    manifest2 = freeze_baseline(
        db_path=db_path, backup_dir=tmp_path / "backups", label="rebaseline",
        now=now + timedelta(seconds=3), rebaseline=True,
        reason="segundo rebaseline explícito",
    )
    now2 = now + timedelta(seconds=4)
    report2 = build_preflight_report(db_path, db_selected_explicitly=True, now=now2, provider_probe=_fixture_probe)
    assert report2["verdict"] == "READY"
    report2_path = tmp_path / "ready2.json"
    report2_path.write_text(json.dumps(report2, ensure_ascii=False), encoding="utf-8")

    import storage.trial as trial_module
    real_fp = trial_module.model_fingerprint
    calls = {"n": 0}
    def changing_fp():
        calls["n"] += 1
        return real_fp() if calls["n"] == 1 else "e" * 64
    monkeypatch.setattr(trial_module, "model_fingerprint", changing_fp)
    with pytest.raises(ActivationError) as excinfo:
        activate_from_preflight(
            report2_path, "cambio en transacción", now=now2 + timedelta(seconds=1),
            provider_probe=_fixture_probe, fixture_test_mode=True,
        )
    assert "baseline_incompatible" in str(excinfo.value)
    conn = db._connect()
    try:
        row = dict(conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone())
        assert row["status"] == "closed" and row["experiment_id"] == clean_exp
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind='preflight_report' AND id>?",
            (manifest2["data_snapshot_id"],),
        ).fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Deterministic offline replay
# ---------------------------------------------------------------------------
def test_replay_reconstructs_new_run_exactly_and_detects_divergence(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus

    now = datetime.now(timezone.utc)
    start = now + timedelta(hours=4)
    date_et = start.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    match_key = f"LAL_vs_MIN_{date_et}"
    db_path = tmp_path / "replay-run.sqlite"
    db = Database(str(db_path))
    monkeypatch.setattr(server, "db", db)
    stats = {
        "test player": {
            "player": "Test Player", "team": "MIN", "player_id": "p1", "min_season": 32.0, "gp": 12,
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
    with db._transaction() as conn:
        for kind, payload in {
            "player_stats": stats,
            "team_metrics": {"MIN": {"pace": 100.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "def_rtg": 110.0}},
            "player_std": {"test player": {"std": 5.0, "n": 12}},
        }.items():
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), kind, json.dumps(payload)),
            )
    base = {
        "match_key": match_key, "home_abbr": "MIN", "away_abbr": "LAL",
        "player": "Test Player", "canonical_player": "Test Player",
        "market": "player_points", "line": 20.5, "line_label": "20.5",
        "over_odds": 1.9, "under_odds": 1.95, "bookmaker": "BetPlay",
        "captured_at": now.isoformat(), "start_time": start.isoformat(), "is_live": False,
        "source_format": "over_under", "period": "full_game_including_overtime", "overtime_included": True,
        "rules_signature": "player_points|kambi_full_game_including_overtime",
    }
    raw = {
        "events": {match_key: {"start_time": start.isoformat(), "home_abbr": "MIN", "away_abbr": "LAL", "game_state": "pre"}},
        "props": [
            dict(base),
            {**base, "source_format": "threshold_yes_no", "line_label": "21+", "under_odds": None,
             "captured_at": (now + timedelta(seconds=1)).isoformat()},
            {**base, "player": "Rival Player", "canonical_player": "Rival Player"},
        ],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    import collectors.availability as avail_mod
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events: {
        **injuries, "official_report_at": now.isoformat(),
        "by_event": {match_key: {"teams": {"MIN": "submitted", "LAL": "submitted"}, "by_team": {"MIN": [], "LAL": []}}},
    })
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db: {"games": []})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)
    scope_day = "today" if start.astimezone(ZoneInfo("America/Bogota")).date() == now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    refresh = server.perform_refresh(False, scope_day=scope_day)
    assert refresh["ok"] is True
    manifest_id = refresh["analysis_run_manifest_snapshot_id"]
    picks_id = refresh["picks_snapshot_id"]
    before_hash = _sha(db_path)

    result = replay_run(db_path, manifest_snapshot_id=manifest_id)
    assert result["status"] == "reproducible" and result["reproducible"] is True, json.dumps({
        "reasons": result.get("reasons"),
        "missing": result.get("missing_inputs"),
        "difference_counts": (result.get("comparison") or {}).get("difference_counts"),
        "props_funnel_diffs": ((result.get("comparison") or {}).get("m0_dedupe_audit") or {}).get("differences"),
        "pred_db": (result.get("comparison") or {}).get("predictions_vs_db"),
    }, ensure_ascii=False, default=str)[:5000]
    assert result["missing_inputs"] == [] and result["reasons"] == []
    assert result["fingerprint"]["compatible"] is True
    assert result["comparison"]["total_differences"] == 0
    assert result["comparison"]["candidate_universe"]["saved_count"] == result["comparison"]["candidate_universe"]["replay_count"]
    assert result["comparison"]["picks"]["matched"] == result["comparison"]["picks"]["saved_count"]
    assert result["comparison"]["picks"]["matched"] >= 1
    assert result["comparison"]["model_probabilities_projection_uncertainty"]["max_abs_numeric_diff"] <= 1e-9
    assert result["comparison"]["m0_dedupe_audit"]["differences_count"] == 0
    assert result["comparison"]["input_refs"]["all_payload_hashes_match_manifest"] is True
    assert result["comparison"]["predictions_vs_db"]["differences_count"] == 0
    observations_cmp = result["comparison"]["observations_vs_db"]
    assert observations_cmp["compared"] is True
    assert observations_cmp["status"] == "matched"
    assert observations_cmp["saved_rows_count"] > 0
    assert observations_cmp["replay_rows_count"] == observations_cmp["saved_rows_count"]
    assert observations_cmp["matched"] == observations_cmp["saved_rows_count"]
    assert observations_cmp["reason_counts_match"] is True
    assert observations_cmp["populations_saved"] == observations_cmp["populations_replay"]
    assert observations_cmp["lineage_ok"] is True
    assert observations_cmp["lineage_linked"] == observations_cmp["saved_rows_count"]
    assert observations_cmp["max_abs_numeric_diff"] <= 1e-9
    # Resolve the same manifest by picks snapshot id as run identifier.
    by_picks = replay_run(db_path, picks_snapshot_id=picks_id)
    assert by_picks["status"] == "reproducible"
    # Replay never writes DB.
    assert _sha(db_path) == before_hash

    # Divergence detection: perturb one replay probability above tolerance.
    import tools.replay_analysis as replay_mod
    real_run = replay_mod.run_full_analysis
    def drifted(*args, **kwargs):
        out = real_run(*args, **kwargs)
        for bucket in ("tier_a", "tier_b", "tier_c"):
            for pick in out.get(bucket) or []:
                pick["model_probability"] = float(pick["model_probability"]) + 0.01
                return out
        out["summary"]["tier_b_count"] = int(out["summary"].get("tier_b_count") or 0) + 1
        return out
    monkeypatch.setattr(replay_mod, "run_full_analysis", drifted)
    divergent = replay_run(db_path, manifest_snapshot_id=manifest_id)
    assert divergent["status"] == "divergent" and divergent["reproducible"] is False
    assert divergent["comparison"]["total_differences"] > 0
    assert divergent["comparison"]["model_probabilities_projection_uncertainty"]["max_abs_numeric_diff"] > 1e-9


def test_replay_reports_not_reproducible_for_missing_or_incompatible_inputs(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus

    # Build one valid run then test incomplete manifest and identity mismatch.
    now = datetime.now(timezone.utc)
    start = now + timedelta(hours=4)
    date_et = start.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    match_key = f"LAL_vs_MIN_{date_et}"
    db_path = tmp_path / "replay-missing.sqlite"
    db = Database(str(db_path))
    monkeypatch.setattr(server, "db", db)
    stats = {"test player": {
        "player": "Test Player", "team": "MIN", "player_id": "p1", "min_season": 32.0, "gp": 12,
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
    }}
    with db._transaction() as conn:
        for kind, payload in {
            "player_stats": stats,
            "team_metrics": {"MIN": {"pace": 100.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "def_rtg": 110.0}},
            "player_std": {"test player": {"std": 5.0, "n": 12}},
        }.items():
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), kind, json.dumps(payload)),
            )
    raw = {
        "events": {match_key: {"start_time": start.isoformat(), "home_abbr": "MIN", "away_abbr": "LAL", "game_state": "pre"}},
        "props": [{
            "match_key": match_key, "home_abbr": "MIN", "away_abbr": "LAL",
            "player": "Test Player", "canonical_player": "Test Player",
            "market": "player_points", "line": 20.5, "line_label": "20.5",
            "over_odds": 1.9, "under_odds": 1.95, "bookmaker": "BetPlay",
            "captured_at": now.isoformat(), "start_time": start.isoformat(), "is_live": False,
            "source_format": "over_under", "period": "full_game_including_overtime", "overtime_included": True,
            "rules_signature": "player_points|kambi_full_game_including_overtime",
        }],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    import collectors.availability as avail_mod
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events: {
        **injuries, "official_report_at": now.isoformat(),
        "by_event": {match_key: {"teams": {"MIN": "submitted", "LAL": "submitted"}, "by_team": {"MIN": [], "LAL": []}}},
    })
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db: {"games": []})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)
    scope_day = "today" if start.astimezone(ZoneInfo("America/Bogota")).date() == now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    refresh = server.perform_refresh(False, scope_day=scope_day)
    assert refresh["ok"] is True
    manifest_id = refresh["analysis_run_manifest_snapshot_id"]
    picks_id = refresh["picks_snapshot_id"]

    # Fingerprint mismatch (code/config changed after run) -> not_reproducible.
    import tools.replay_analysis as replay_mod
    monkeypatch.setattr(replay_mod, "model_fingerprint", lambda: "0" * 64)
    fp_mismatch = replay_run(db_path, manifest_snapshot_id=manifest_id)
    assert fp_mismatch["status"] == "not_reproducible"
    assert "fingerprint_mismatch" in fp_mismatch["reasons"]
    monkeypatch.undo()

    # Incomplete manifest snapshot (missing trial state/time) -> not_reproducible.
    conn = db._connect()
    try:
        row = dict(conn.execute("SELECT payload_json FROM snapshots WHERE id=?", (manifest_id,)).fetchone())
        payload = json.loads(row["payload_json"])
        payload.pop("trial_state", None)
        payload.pop("analysis_time_utc", None)
        with db._transaction() as c:
            cur = c.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, 'analysis_run_manifest', ?)",
                (now.isoformat(), json.dumps(payload)),
            )
            incomplete_id = int(cur.lastrowid)
    finally:
        conn.close()
    incomplete = replay_run(db_path, manifest_snapshot_id=incomplete_id)
    assert incomplete["status"] == "not_reproducible"
    assert incomplete["manifest_status"] == "incomplete"
    assert "manifest_trial_state_missing" in incomplete["missing_inputs"]
    assert "manifest_analysis_time_missing" in incomplete["missing_inputs"]

    # Legacy picks snapshot without input manifest / lineage -> explicit missing inputs.
    with db._transaction() as c:
        cur = c.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, 'picks', ?)",
            (now.isoformat(), json.dumps({"summary": {}, "tier_a": [], "tier_b": [], "tier_c": [], "candidate_audit": []})),
        )
        legacy_picks = int(cur.lastrowid)
    legacy = replay_run(db_path, picks_snapshot_id=legacy_picks)
    assert legacy["status"] == "not_reproducible"
    assert legacy["manifest_status"] == "missing"
    assert "analysis_run_manifest_snapshot" in legacy["missing_inputs"]


# ---------------------------------------------------------------------------
# Public API privacy (Fase 14 local smoke regression)
# ---------------------------------------------------------------------------
def test_public_picks_endpoint_sanitizes_private_paths_and_sensitive_keys(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api import server

    db = Database(str(tmp_path / "public-picks.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "API_TOKEN", "public-test-token")
    db.save_snapshot(
        "picks",
        {
            "summary": {
                "version": config.VERSION,
                "model_fingerprint": model_fingerprint(),
                "trial": {"state": "closed"},
            },
            "db_path": "/home/usuario/private/staging.sqlite",
            "sample_json": {"mock": True, "db_path": "/home/usuario/private/staging.sqlite"},
            "tier_a": [{
                "selection": "Real Player",
                "match_key": "A_vs_B_2026-12-02",
                "start_time": "2099-01-01T00:00:00+00:00",
                "source_refs": [{"snapshot_id": 1857, "path": "/home/usuario/proyectos/private.sqlite"}],
                "analysis_context": {
                    "log_path": "/home/usuario/proyectos/logs/x.log",
                    "sample_json": {"mock": True},
                },
                "note": "raw=/mnt/c/private/data.json",
            }],
            "tier_b": [],
            "tier_c": [],
            "parlays": [],
        },
    )
    with TestClient(server.app, headers={"Host": "127.0.0.1"}) as client:
        response = client.get("/api/nba/picks")
    assert response.status_code == 200
    body = response.json()
    assert "db_path" not in body and "sample_json" not in body
    assert "/home/" not in response.text and "/mnt/c/" not in response.text
    pick = body["tier_a"][0]
    assert pick["selection"] == "Real Player"
    assert pick["source_refs"][0]["path"] == "<private-path>"
    assert "log_path" not in pick["analysis_context"]
    assert "sample_json" not in pick["analysis_context"]
    assert pick["note"] == "raw=<private-path>"
    assert body["summary"]["version"] == config.VERSION
    assert "trial" in body["summary"]
