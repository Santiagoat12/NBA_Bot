"""Fase 7: integridad experimental, R8 independiente, linaje y observaciones."""
import copy
import hashlib
import json
import os
import shutil
import sqlite3
import stat
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from models import backtest
from storage.db import Database
from storage.settlement import compare_final_evidence
from tools.prospective_report import (
    _funnel_diagnostics,
    _lineage_audit,
    build_prospective_readiness_report,
)
from utils.model_identity import model_fingerprint

ROOT = Path(__file__).resolve().parents[1]
REAL_BACKUP = ROOT / "data" / "backups" / "baseline-20261216T005559Z.sqlite"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _pick(match_key, *, start, player="Test Player", market="player_points", side="over",
          line=20.5, p_model=0.65, p_market=0.52):
    return {
        "kind": "prop", "player": player, "match_key": match_key,
        "market_code": market, "side": side, "line": line, "bookmaker": "BetPlay",
        "odds": 1.9, "start_time": start.isoformat() if isinstance(start, datetime) else start,
        "model_probability": p_model, "market_probability": p_market,
        "push_probability": 0.0, "est_prob_pct": p_model * 100,
        "market_prob_pct": p_market * 100, "stats_prob_pct": p_model * 100,
        "needs_review": False, "market_style": "two_way", "bettable": True,
        "signal_status": "BETTABLE", "tier": "A",
    }


def _game(match_key, *, source="NBA", start_time, home="BOS", away="LAL",
          home_score=110, away_score=100, player_points=25, game_id=None):
    return {
        "match_key": match_key, "game_id": game_id or (f"nba-{match_key}" if source == "NBA" else f"espn-{match_key}"),
        "source": source, "final": True, "start_time": start_time.isoformat(),
        "home": home, "away": away, "home_score": home_score, "away_score": away_score,
        "players": {
            "test player": {
                "played": True,
                "stats": {
                    "player_points": player_points, "player_rebounds": 5,
                    "player_assists": 4, "player_threes": 2,
                    "player_pra": player_points + 9, "player_pr": player_points + 5,
                    "player_pa": player_points + 4, "player_ra": 9,
                },
            },
            "obs player": {
                "played": True,
                "stats": {
                    "player_points": player_points, "player_rebounds": 5,
                    "player_assists": 4, "player_threes": 2,
                    "player_pra": player_points + 9, "player_pr": player_points + 5,
                    "player_pa": player_points + 4, "player_ra": 9,
                },
            },
            "other player": {
                "played": False, "stats": {},
            },
        },
        "source_url": f"https://example.invalid/{source}/{match_key}",
    }


def _patch_prediction_clock(monkeypatch, fixed_dt):
    import storage.predictions as predictions_module

    class Fixed(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_dt if tz else fixed_dt.replace(tzinfo=None)

    monkeypatch.setattr(predictions_module, "datetime", Fixed)


def _insert_prediction_sql(
    db, ident, *, issued, start, match_key, experiment_id=None, fingerprint=None,
    result=None, settled_at=None, result_source="NBA", actual=25, snapshot_id=None,
    line=20.5, side="over", player_key="test player", outcome_key=None,
):
    if snapshot_id is None:
        conn = db._connect()
        try:
            row = conn.execute("SELECT data_snapshot_id FROM trial_run WHERE id=1").fetchone()
            snapshot_id = row["data_snapshot_id"] if row else None
        finally:
            conn.close()
    if fingerprint is None:
        fingerprint = model_fingerprint()
    if outcome_key is None:
        outcome_key = f"outcome-{ident}"
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ident, issued.isoformat(), start.isoformat(), config.VERSION, fingerprint,
                outcome_key, match_key, player_key, "player_points", side, line,
                "BetPlay", 1.9, 0.65, 0.52, 0.0, 1,
                json.dumps({"market_style": "two_way", "line": line}),
                snapshot_id, experiment_id,
            ),
        )
        if result:
            conn.execute(
                """INSERT INTO prediction_results
                   (prediction_id, actual_value, result, settled_at, source)
                   VALUES (?,?,?,?,?)""",
                (ident, actual, result, (settled_at or start).isoformat(), result_source),
            )
            payload = {
                "match_key": match_key, "final": True, "source": result_source,
                "game_id": f"game-{match_key}",
            }
            raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
            conn.execute(
                """INSERT OR REPLACE INTO result_games
                   (match_key, payload_json, digest, first_seen, checked_at, confirmed, state, reason)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (
                    match_key, raw, hashlib.sha256(raw.encode()).hexdigest(),
                    NOW.isoformat(), NOW.isoformat(), 1, "confirmed", "test",
                ),
            )


def _result_game(match_key, source="NBA"):
    return {
        "match_key": match_key, "final": True, "source": source,
        "game_id": f"game-{source}-{match_key}",
    }


def _insert_observation(db, ident, *, issued, match_key, player="Obs Player",
                        player_key="obs player", market="player_points", side="over",
                        line=20.5, raw=0.55, calibrated=0.52, reason="edge_within_noise",
                        fingerprint=None, snapshot_id=None, experiment_id=None):
    if fingerprint is None:
        fingerprint = model_fingerprint()
    if snapshot_id is None:
        conn = db._connect()
        try:
            row = conn.execute("SELECT data_snapshot_id FROM trial_run WHERE id=1").fetchone()
            snapshot_id = row["data_snapshot_id"] if row else None
        finally:
            conn.close()
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability, calibrated_probability,
                reject_reason, data_snapshot_id, model_fingerprint, payload_json, experiment_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ident, issued.isoformat(), match_key, player, player_key, market, side,
                line, line, 1.9, "BetPlay", "B", raw, calibrated, reason, snapshot_id,
                fingerprint, "{}", experiment_id,
            ),
        )


def _row_dicts(conn, sql, params=()):
    return [dict(row) for row in conn.execute(sql, params).fetchall()]


def _schema_snapshot(path):
    conn = sqlite3.connect(str(path))
    try:
        tables = sorted(
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        columns = {
            table: [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            for table in tables
        }
        triggers = sorted(
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        indexes = sorted(
            row[0] for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        return tables, columns, triggers, indexes
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 1. P0: cierre de experimento y vínculo durable
# ---------------------------------------------------------------------------
def test_closed_experiment_keeps_valid_window_prediction_and_counts_coherent(
    tmp_path, monkeypatch
):
    from api import server

    db_path = tmp_path / "closed.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    ends = datetime.fromisoformat(trial["ends_at"])
    pick_start = NOW + timedelta(hours=3)
    match_key = "BOS_vs_LAL_2026-12-01"
    _patch_prediction_clock(monkeypatch, NOW + timedelta(hours=1))
    analysis = {"tier_a": [_pick(match_key, start=pick_start)], "tier_b": [], "tier_c": []}
    db.record_predictions(analysis)
    pred_id = analysis["tier_a"][0]["prediction_id"]
    conn = db._connect()
    try:
        row = conn.execute(
            "SELECT experiment_id, issued_at FROM predictions WHERE id=?", (pred_id,)
        ).fetchone()
    finally:
        conn.close()
    assert row["experiment_id"] == trial["experiment_id"]

    closed = db.close_experiment(trial["experiment_id"], "fin de ventana", now=ends)
    assert closed["status"] == "closed"
    again = db.close_experiment(trial["experiment_id"], "otro motivo", now=ends + timedelta(hours=5))
    assert again["closed_at"] == closed["closed_at"]
    assert again["ends_at"] == trial["ends_at"]

    # Resultado confirmado DESPUÉS del cierre: sigue contando en el experimento.
    game_start = pick_start
    nba = _game(match_key, source="NBA", start_time=game_start, player_points=25)
    espn = _game(match_key, source="ESPN", start_time=game_start, player_points=25)
    observed_at = ends + timedelta(hours=1)
    assert not db.observe_result(match_key, nba, observed_at)
    assert db.observe_result(match_key, espn, observed_at + timedelta(seconds=5))
    counts = db.apply_official_result(match_key)
    assert counts["predictions"] == 1

    validation = db.get_prediction_validation()
    assert validation["n"] == 1
    assert validation["experiment_status"] == "closed"
    assert validation["excluded"] == 0
    assert validation["brier_model"] == pytest.approx((0.65 - 1.0) ** 2)

    report = build_prospective_readiness_report(
        db_path, now=ends + timedelta(hours=2), bootstrap_samples=50
    )
    assert report["experiment"]["state"] == "closed"
    assert report["window_counts"]["inside_window"] == 1
    assert report["population"]["resolved"] == 1
    assert report["r8_audit"]["confirmed_results_won_lost"] == 1
    assert report["experiment"]["prediction_count_recorded_matches"] is True

    # Una predicción posterior al cierre queda excluida y sin vínculo durable.
    _patch_prediction_clock(monkeypatch, ends + timedelta(hours=2))
    late_analysis = {
        "tier_a": [_pick("BOS_vs_LAL_2026-12-16", start=ends + timedelta(hours=3))],
        "tier_b": [], "tier_c": [],
    }
    db.record_predictions(late_analysis)
    late_id = late_analysis["tier_a"][0]["prediction_id"]
    conn = db._connect()
    try:
        late = conn.execute(
            "SELECT experiment_id FROM predictions WHERE id=?", (late_id,)
        ).fetchone()
    finally:
        conn.close()
    assert late["experiment_id"] is None
    after_late = db.get_prediction_validation()
    assert after_late["n"] == 1
    assert after_late["excluded"] == 1
    assert after_late["brier_model"] == validation["brier_model"]

    report2 = build_prospective_readiness_report(
        db_path, now=ends + timedelta(days=1), bootstrap_samples=50
    )
    assert report2["window_counts"]["inside_window"] == 1
    assert report2["window_counts"]["excluded_after_window"] == 1
    assert report2["population"]["resolved"] == 1

    # Coherencia con GET /api/trial/report y endpoint de preparación.
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    with TestClient(server.app, headers={"Host": "localhost"}) as client:
        headers = {"Host": "localhost", "X-API-Token": "test-token"}
        trial_report = client.get("/api/trial/report", headers=headers).json()
        readiness = client.get("/api/analytics/prospective-readiness", headers=headers).json()
        assert trial_report["trial"]["status"] == "closed"
        assert trial_report["calibration"]["n"] == 1
        assert readiness["window_counts"]["inside_window"] == 1
        assert readiness["population"]["resolved"] == 1

    # Reiniciar no reabre ni extiende el experimento cerrado.
    restarted = Database(str(db_path)).start_trial_once(ends + timedelta(days=30))
    assert restarted["status"] == "closed"
    assert restarted["closed_at"] == closed["closed_at"]
    assert restarted["ends_at"] == trial["ends_at"]


def test_other_experiment_id_fingerprint_and_unlinked_do_not_contaminate(tmp_path):
    db_path = tmp_path / "membership.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    exp_id = trial["experiment_id"]
    issued = NOW + timedelta(hours=1)
    start = NOW + timedelta(hours=2)
    _insert_prediction_sql(
        db, "valid", issued=issued, start=start,
        match_key="AAA_vs_BBB_2026-12-01", experiment_id=exp_id,
        result="WON", settled_at=NOW + timedelta(hours=4), actual=25,
    )
    _insert_prediction_sql(
        db, "other-exp", issued=issued, start=start,
        match_key="AAA_vs_BBB_2026-12-02", experiment_id="exp-other",
        result="WON", settled_at=NOW + timedelta(hours=4), actual=25,
    )
    _insert_prediction_sql(
        db, "other-fp", issued=issued, start=start,
        match_key="AAA_vs_BBB_2026-12-03", experiment_id=exp_id,
        fingerprint="f" * 64, result="WON", settled_at=NOW + timedelta(hours=4), actual=25,
    )
    _insert_prediction_sql(
        db, "legacy-unlinked", issued=issued, start=start,
        match_key="AAA_vs_BBB_2026-12-04", experiment_id=None,
        result="WON", settled_at=NOW + timedelta(hours=4), actual=25,
    )
    validation = db.get_prediction_validation()
    assert validation["n"] == 1
    assert validation["excluded"] == 2  # other-exp + legacy-unlinked; other-fp not even selected
    assert validation["excluded_experiment_id_mismatch"] == 1
    assert validation["excluded_unlinked_experiment"] == 1
    report = build_prospective_readiness_report(db_path, now=NOW + timedelta(days=1), bootstrap_samples=50)
    assert report["window_counts"]["inside_window"] == 1
    assert report["window_counts"]["excluded_experiment_id_mismatch"] == 1
    assert report["window_counts"]["excluded_unlinked_experiment"] == 1
    assert report["window_counts"]["excluded_fingerprint_mismatch"] == 1
    assert report["population"]["predictions"] == 1
    assert report["population"]["resolved"] == 1


def test_repeated_close_and_evaluation_are_deterministic(tmp_path):
    db = Database(str(tmp_path / "repeat-close.sqlite"))
    trial = db.start_trial_once(NOW)
    ends = datetime.fromisoformat(trial["ends_at"])
    _insert_prediction_sql(
        db, "inside", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-01", experiment_id=trial["experiment_id"],
        result="WON", settled_at=ends + timedelta(hours=1), actual=25,
    )
    first = db.close_experiment(trial["experiment_id"], "cierre", now=ends)
    second = db.close_experiment(trial["experiment_id"], "distinto", now=ends + timedelta(days=2))
    assert first["closed_at"] == second["closed_at"] == ends.isoformat()
    assert first["prediction_count"] == second["prediction_count"] == 1
    one = db.get_prediction_validation()
    two = db.get_prediction_validation()
    assert one == two
    assert one["n"] == 1 and one["brier_model"] == pytest.approx((0.65 - 1.0) ** 2)


# ---------------------------------------------------------------------------
# 2. P0: referencia temporal del backtest
# ---------------------------------------------------------------------------
def _backtest_entry(name, base, dates):
    n = len(dates)
    points = [float(base + (i % 5)) for i in range(n)]
    rebounds = [float(5 + (i % 3)) for i in range(n)]
    assists = [float(3 + (i % 2)) for i in range(n)]
    threes = [float(1 + (i % 3)) for i in range(n)]
    pra = [p + r + a for p, r, a in zip(points, rebounds, assists)]
    return {
        "player": name, "min_season": 32.0, "gp": n,
        "season": {
            "player_points": sum(points) / n, "player_rebounds": sum(rebounds) / n,
            "player_assists": sum(assists) / n, "player_threes": sum(threes) / n,
            "player_pra": sum(pra) / n,
        },
        "game_logs": {
            "player_points": points, "player_rebounds": rebounds,
            "player_assists": assists, "player_threes": threes, "player_pra": pra,
        },
        "minutes_logs": [32.0 + (i % 4) for i in range(n)],
        "volume_logs": {"fg3a": [5.0 + (i % 3) for i in range(n)]},
        "game_dates": list(dates),
    }


def test_backtest_point_in_time_baseline_ignores_future_and_test_outcomes():
    dates = [f"2026-11-{day:02d}" for day in range(1, 13)]
    data = {
        "alpha": _backtest_entry("Alpha", 20, dates),
        "beta": _backtest_entry("Beta", 14, dates),
    }
    before = backtest.run_walk_forward_backtest(copy.deepcopy(data))
    assert before["baseline_policy"]["name"] == "expanding_point_in_time_climatology"
    first_date = sorted(before["by_date"])[0]
    assert before["by_date"][first_date]["baseline_probability"] == 0.5

    # Mutar solo resultados del bloque test (últimas dos fechas) no cambia
    # referencia ni métricas de fechas anteriores ni de train/val.
    mutated_test = copy.deepcopy(data)
    for entry in mutated_test.values():
        for idx in range(10, 12):
            entry["game_logs"]["player_points"][idx] = 90.0 if idx % 2 else 0.0
            entry["game_logs"]["player_pra"][idx] = 150.0 if idx % 2 else 0.0
    after_test = backtest.run_walk_forward_backtest(mutated_test)
    unaffected_dates = sorted(before["by_date"])[:-2]
    assert unaffected_dates
    for date in unaffected_dates:
        assert after_test["by_date"][date] == before["by_date"][date]
    for split in ("train", "val"):
        for key in ("brier_score", "baseline_brier", "baseline_log_loss", "brier_skill_pct"):
            assert after_test["by_split"][split][key] == before["by_split"][split][key]
    assert after_test["baseline_policy"] == before["baseline_policy"]

    # Añadir fechas futuras extra tampoco cambia la referencia de fechas pasadas.
    with_future = copy.deepcopy(data)
    for entry in with_future.values():
        entry["game_dates"].extend(["2026-11-13", "2026-11-14"])
        entry["minutes_logs"].extend([10.0, 10.0])
        for market in ("player_points", "player_rebounds", "player_assists", "player_threes", "player_pra"):
            entry["game_logs"][market].extend([99.0, 99.0])
        entry["volume_logs"]["fg3a"].extend([1.0, 1.0])
    after_future = backtest.run_walk_forward_backtest(with_future)
    for date in unaffected_dates:
        assert after_future["by_date"][date] == before["by_date"][date]
        assert after_future["cohort_by_date"][date] == before["cohort_by_date"][date]


# ---------------------------------------------------------------------------
# 3. Migración idempotente en DB nueva y copia temporal del backup
# ---------------------------------------------------------------------------
def test_migration_idempotent_new_db_and_historical_backup_copy(tmp_path):
    new_path = tmp_path / "new.sqlite"
    Database(str(new_path))
    first = _schema_snapshot(new_path)
    Database(str(new_path))
    second = _schema_snapshot(new_path)
    assert first == second
    tables, columns, triggers, _ = first
    assert {"prediction_lineage", "result_evidence", "prediction_observation_results"} <= set(tables)
    assert "experiment_id" in columns["predictions"]
    assert "experiment_id" in columns["prediction_observations"]
    for name in (
        "prediction_lineage_no_update", "prediction_lineage_no_delete",
        "result_evidence_no_update", "result_evidence_no_delete",
        "prediction_observation_results_no_update", "prediction_observation_results_no_delete",
    ):
        assert name in triggers
    conn = sqlite3.connect(str(new_path))
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    if not REAL_BACKUP.exists():
        pytest.skip("copia local privada del baseline no incluida en el repositorio")
    assert REAL_BACKUP.exists()
    original_hash = _sha256(REAL_BACKUP)
    original_mode = stat.S_IMODE(REAL_BACKUP.stat().st_mode)
    copy_path = tmp_path / "historical-copy.sqlite"
    shutil.copy2(REAL_BACKUP, copy_path)
    os.chmod(copy_path, 0o600)
    conn = sqlite3.connect(str(copy_path))
    try:
        before_snapshots = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    Database(str(copy_path))
    migrated_first = _schema_snapshot(copy_path)
    Database(str(copy_path))
    migrated_second = _schema_snapshot(copy_path)
    assert migrated_first == migrated_second
    assert {"prediction_lineage", "result_evidence", "prediction_observation_results"} <= set(migrated_first[0])
    assert "experiment_id" in migrated_first[1]["predictions"]
    assert "experiment_id" in migrated_first[1]["prediction_observations"]
    conn = sqlite3.connect(str(copy_path))
    try:
        after_snapshots = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
        assert after_snapshots == before_snapshots
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()
    assert _sha256(REAL_BACKUP) == original_hash
    assert stat.S_IMODE(REAL_BACKUP.stat().st_mode) == original_mode


# ---------------------------------------------------------------------------
# 4. R8: acuerdo independiente, desacuerdo, proveedor ausente, corrección
# ---------------------------------------------------------------------------
def test_r8_requires_agreement_and_keeps_append_only_evidence(tmp_path):
    db = Database(str(tmp_path / "r8-agree.sqlite"))
    start = NOW - timedelta(hours=3)
    match_key = "BOS_vs_LAL_2026-12-01"
    nba = _game(match_key, source="NBA", start_time=start, player_points=25)
    espn = _game(match_key, source="ESPN", start_time=start, player_points=25)
    assert compare_final_evidence(nba, espn)["agree"] is True
    assert not db.observe_result(match_key, nba, NOW)
    conn = db._connect()
    try:
        pending = dict(conn.execute(
            "SELECT * FROM result_games WHERE match_key=?", (match_key,)
        ).fetchone())
        assert pending["state"] == "pending" and pending["confirmed"] == 0
        assert "ESPN" in pending["reason"]
        assert "NBA" in pending["reason"]
    finally:
        conn.close()
    # El tiempo transcurrido por sí solo nunca confirma.
    assert not db.observe_result(match_key, nba, NOW + timedelta(hours=2))
    assert db.observe_result(match_key, espn, NOW + timedelta(hours=2, seconds=1))
    official = db.official_game(match_key)
    assert official is not None and official["source"] == "NBA"
    assert official["home_score"] == 110 and official["away_score"] == 100
    conn = db._connect()
    try:
        row = dict(conn.execute(
            "SELECT * FROM result_games WHERE match_key=?", (match_key,)
        ).fetchone())
        assert row["confirmed"] == 1 and row["state"] == "confirmed"
        assert "NBA" in row["sources_json"] and "ESPN" in row["sources_json"]
        evidence = _row_dicts(
            conn,
            "SELECT source, game_id, captured_at, observed_at, payload_sha256, payload_json, identity_json "
            "FROM result_evidence WHERE match_key=? ORDER BY id",
            (match_key,),
        )
        assert {e["source"] for e in evidence} == {"NBA", "ESPN"}
        assert len(evidence) == 3  # 2 NBA + 1 ESPN, historial conservado
        for item in evidence:
            assert item["game_id"] and item["captured_at"] and item["observed_at"]
            assert item["payload_sha256"] == hashlib.sha256(item["payload_json"].encode()).hexdigest()
            assert json.loads(item["identity_json"])["match_key"] == match_key
    finally:
        conn.close()
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("UPDATE result_evidence SET source='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("DELETE FROM result_evidence")


def test_r8_disagreement_and_missing_provider_stay_unconfirmed(tmp_path):
    db = Database(str(tmp_path / "r8-disagree.sqlite"))
    start = NOW - timedelta(hours=3)
    match_key = "BOS_vs_LAL_2026-12-02"
    nba = _game(match_key, source="NBA", start_time=start, home_score=110, player_points=25)
    espn = _game(match_key, source="ESPN", start_time=start, home_score=111, player_points=25)
    assert compare_final_evidence(nba, espn)["agree"] is False
    assert not db.observe_result(match_key, nba, NOW)
    assert not db.observe_result(match_key, espn, NOW + timedelta(seconds=1))
    conn = db._connect()
    try:
        row = dict(conn.execute(
            "SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key,)
        ).fetchone())
        assert row["state"] == "review" and row["confirmed"] == 0
        assert "no coincide" in row["reason"] and "scores" in row["reason"] or "home_score" in row["reason"]
    finally:
        conn.close()
    assert db.official_game(match_key) is None

    # Proveedor ausente: ESPN solo queda pendiente con motivo explícito.
    match_key2 = "BOS_vs_LAL_2026-12-03"
    espn_only = _game(match_key2, source="ESPN", start_time=start, player_points=25)
    assert not db.observe_result(match_key2, espn_only, NOW)
    conn = db._connect()
    try:
        row = dict(conn.execute(
            "SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key2,)
        ).fetchone())
        assert row["state"] == "pending" and row["confirmed"] == 0
        assert "NBA" in row["reason"]
    finally:
        conn.close()


def test_r8_corrected_score_before_confirm_and_contradiction_after_confirm(tmp_path):
    db = Database(str(tmp_path / "r8-correct.sqlite"))
    start = NOW - timedelta(hours=3)
    match_key = "BOS_vs_LAL_2026-12-04"
    old_nba = _game(match_key, source="NBA", start_time=start, home_score=110)
    corrected_nba = _game(match_key, source="NBA", start_time=start, home_score=112)
    corrected_espn = _game(match_key, source="ESPN", start_time=start, home_score=112)
    assert not db.observe_result(match_key, old_nba, NOW)
    assert not db.observe_result(match_key, corrected_nba, NOW + timedelta(minutes=1))
    # Ahora ambas fuentes vigentes coinciden en el marcador corregido.
    assert db.observe_result(match_key, corrected_espn, NOW + timedelta(minutes=2))
    official = db.official_game(match_key)
    assert official is not None and official["home_score"] == 112
    conn = db._connect()
    try:
        before = dict(conn.execute(
            "SELECT payload_json, digest, confirmed_at FROM result_games WHERE match_key=?",
            (match_key,),
        ).fetchone())
    finally:
        conn.close()
    # Corrección posterior a la confirmación: revisión sin sobrescribir el
    # payload/digest confirmado ni reabrir el historial.
    revised = _game(match_key, source="ESPN", start_time=start, home_score=114)
    assert not db.observe_result(match_key, revised, NOW + timedelta(hours=1))
    conn = db._connect()
    try:
        after = dict(conn.execute(
            "SELECT state, confirmed, payload_json, digest, reason FROM result_games WHERE match_key=?",
            (match_key,),
        ).fetchone())
        assert after["state"] == "review" and after["confirmed"] == 0
        assert after["payload_json"] == before["payload_json"]
        assert after["digest"] == before["digest"]
        assert "contradice" in after["reason"]
        rows = conn.execute(
            "SELECT COUNT(*) FROM result_evidence WHERE match_key=?", (match_key,)
        ).fetchone()[0]
        assert rows == 4
    finally:
        conn.close()
    assert db.official_game(match_key) is None


def test_r8_rejects_ambiguous_or_invalid_identity_without_confirming(tmp_path):
    db = Database(str(tmp_path / "r8-invalid.sqlite"))
    start = NOW - timedelta(hours=3)
    match_key = "BOS_vs_LAL_2026-12-05"
    base = _game(match_key, source="NBA", start_time=start)
    invalid_variants = [
        {**base, "game_id": ""},
        {**base, "home": base["away"]},
        {**base, "home_score": base["away_score"]},
        {**base, "match_key": "BOS_vs_LAL_2026-12-06"},
        {**base, "source": "OTHER"},
        {**base, "players": {}},
        {**base, "start_time": (NOW + timedelta(hours=1)).isoformat()},
    ]
    for bad in invalid_variants:
        with pytest.raises(ValueError):
            db.observe_result(match_key, bad, NOW)
    conn = db._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM result_games").fetchone()[0] == 0
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Linaje completo, inmutable, reconstruible y protegido de poda
# ---------------------------------------------------------------------------
def test_perform_refresh_records_complete_immutable_lineage_and_report(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus

    database = Database(str(tmp_path / "refresh-lineage.sqlite"))
    database.start_trial_once(datetime.now(timezone.utc) - timedelta(seconds=1))
    monkeypatch.setattr(server, "db", database)
    for kind, data in (
        ("player_stats", {"test player": {"game_logs": {"player_points": [20, 21, 22, 23, 24, 25]}}}),
        ("team_metrics", {"BOS": {"pace": 100.0}, "LAL": {"pace": 101.0}}),
        ("player_std", {"test player": {"std": 5.0}}),
    ):
        database.save_snapshot(kind, data)
    raw = {
        "events": {"M": {"start_time": "2099-01-10T23:00:00Z", "provider": "original"}},
        "props": [], "markets": [], "book_counts": {}, "errors": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {})
    def reconcile(data, official):
        data["reconciled"] = True
        return data
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", reconcile)
    pick = _pick("BOS_vs_LAL_2099-01-10", start=datetime.now(timezone.utc) + timedelta(hours=3))
    monkeypatch.setattr(
        server, "run_full_analysis",
        lambda **kwargs: {
            "summary": {"version": config.VERSION},
            "tier_a": [pick], "tier_b": [], "tier_c": [],
            "parlays": [], "candidate_audit": [],
        },
    )
    result = server.perform_refresh(False)
    assert result["ok"] is True

    conn = database._connect()
    try:
        prediction = dict(conn.execute(
            "SELECT * FROM predictions WHERE id=?", (pick["prediction_id"],)
        ).fetchone())
        lineage = _row_dicts(
            conn,
            "SELECT * FROM prediction_lineage WHERE prediction_id=? ORDER BY role",
            (pick["prediction_id"],),
        )
        assert prediction["experiment_id"]
        roles = {row["role"] for row in lineage}
        assert {
            "colombia_raw_provider", "colombia_market_input", "player_stats",
            "team_metrics", "player_std", "injuries", "b2b", "analysis_context",
        } <= roles
        issued = datetime.fromisoformat(prediction["issued_at"])
        for row in lineage:
            assert row["provider"] and row["transformation"]
            assert datetime.fromisoformat(row["captured_at"]) <= issued
            assert row["model_fingerprint"] == prediction["model_fingerprint"]
            snapshot = conn.execute(
                "SELECT kind, created_at, payload_json FROM snapshots WHERE id=?",
                (row["snapshot_id"],),
            ).fetchone()
            assert snapshot is not None
            assert row["snapshot_kind"] == snapshot["kind"]
            assert row["payload_sha256"] == hashlib.sha256(str(snapshot["payload_json"]).encode()).hexdigest()
        raw_ref = next(row for row in lineage if row["role"] == "colombia_raw_provider")
        raw_snapshot = conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (raw_ref["snapshot_id"],)
        ).fetchone()
        assert json.loads(raw_snapshot["payload_json"]) == raw
        input_ref = next(row for row in lineage if row["role"] == "colombia_market_input")
        input_snapshot = conn.execute(
            "SELECT payload_json FROM snapshots WHERE id=?", (input_ref["snapshot_id"],)
        ).fetchone()
        assert json.loads(input_snapshot["payload_json"])["reconciled"] is True
    finally:
        conn.close()

    # Inmutabilidad de las referencias de linaje.
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("UPDATE prediction_lineage SET provider='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("DELETE FROM prediction_lineage")

    report = build_prospective_readiness_report(
        database.db_path, now=datetime.now(timezone.utc) + timedelta(hours=1),
        bootstrap_samples=50,
    )
    assert report["lineage_audit"]["reconstructibility_counts"]["complete_verifiable"] == 1
    assert report["lineage_audit"]["by_prediction"][0]["label"] == "Linaje completo verificable"
    before_hashes = {
        row["snapshot_id"]: row["payload_sha256"]
        for row in database.list_prediction_lineage(pick["prediction_id"])
    }
    # Datos añadidos después de issued_at no cambian la reconstrucción pasada.
    database.save_snapshot("player_stats", {"test player": {"game_logs": {"player_points": [99]}}})
    after_hashes = {
        row["snapshot_id"]: row["payload_sha256"]
        for row in database.list_prediction_lineage(pick["prediction_id"])
    }
    assert after_hashes == before_hashes
    conn = database._connect()
    try:
        for snapshot_id, expected in before_hashes.items():
            row = conn.execute(
                "SELECT payload_json FROM snapshots WHERE id=?", (snapshot_id,)
            ).fetchone()
            assert hashlib.sha256(str(row["payload_json"]).encode()).hexdigest() == expected
    finally:
        conn.close()

    # Los snapshots referenciados por linaje son inmutables: ni siquiera se
    # pueden reapuntar para simular antigüedad con fines de poda.
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=200)).isoformat()
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute(
                "UPDATE snapshots SET created_at=? WHERE id=?",
                (old_stamp, next(iter(before_hashes))),
            )
    # La poda por retención nunca elimina snapshots referenciados por linaje.
    # Se fuerza retención cero y se crea un snapshot antiguo no referenciado
    # para comprobar que la poda efectivamente corre y solo elimina ese.
    monkeypatch.setattr(config, "SNAPSHOT_RETENTION_DAYS", 0)
    with database._transaction() as conn:
        cur = conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
            (old_stamp, "misc", json.dumps({"prune_me": True})),
        )
        disposable_id = int(cur.lastrowid)
    database.save_snapshot("picks", {"trigger_prune": True})
    conn = database._connect()
    try:
        remaining = {
            int(row["id"]) for row in conn.execute("SELECT id FROM snapshots").fetchall()
        }
        assert set(before_hashes) <= remaining
        assert disposable_id not in remaining
    finally:
        conn.close()


def test_lineage_audit_distinguishes_partial_and_insufficient():
    base_row = {
        "id": "p1", "snapshot_present": True, "snapshot_after_issue": False,
        "model_fingerprint": "f" * 64, "line": 20.5,
        "payload": {"line": 20.5, "model_probability": 0.65, "model_fingerprint": "f" * 64},
        "issued_dt": NOW, "match_key": "AAA_vs_BBB_2026-12-01",
        "start_dt": NOW + timedelta(hours=2), "result": "WON",
        "r8": {"confirmed": True},
    }
    partial = _lineage_audit([base_row])
    assert partial["reconstructibility_counts"]["partial"] == 1
    assert partial["by_prediction"][0]["label"] == "Linaje parcial"
    no_evidence = _lineage_audit([{**base_row, "id": "p2", "snapshot_present": False}])
    assert no_evidence["reconstructibility_counts"]["insufficient_evidence"] == 1
    assert no_evidence["by_prediction"][0]["label"] == "Sin evidencia suficiente para reconstrucción"


# ---------------------------------------------------------------------------
# 6. Observaciones rechazadas: resultados R8, sin duplicar eventos, métricas
# ---------------------------------------------------------------------------
def test_observation_results_append_only_without_promoting_or_duplicating(tmp_path):
    db = Database(str(tmp_path / "obs-results.sqlite"))
    trial = db.start_trial_once(NOW)
    exp_id = trial["experiment_id"]
    issued = NOW + timedelta(hours=1)
    match_key = "BOS_vs_LAL_2026-12-01"
    _insert_observation(db, "obs-win-1", issued=issued, match_key=match_key,
                        line=20.5, calibrated=0.7, reason="edge_within_noise",
                        experiment_id=exp_id)
    # Mismo evento (misma clave estable): no debe duplicar resultado.
    _insert_observation(db, "obs-win-2", issued=issued + timedelta(seconds=1),
                        match_key=match_key, line=20.5, calibrated=0.7,
                        reason="edge_within_noise", experiment_id=exp_id)
    _insert_observation(db, "obs-loss", issued=issued, match_key=match_key,
                        line=30.5, calibrated=0.3, reason="needs_review",
                        experiment_id=exp_id)
    before_obs = _row_dicts(db._connect(), "SELECT * FROM prediction_observations ORDER BY id")
    # Resultado confirmado por dos fuentes independientes.
    start = NOW + timedelta(hours=2)
    nba = _game(match_key, source="NBA", start_time=start, player_points=25)
    espn = _game(match_key, source="ESPN", start_time=start, player_points=25)
    observed_at = NOW + timedelta(hours=5)
    assert not db.observe_result(match_key, nba, observed_at)
    assert db.observe_result(match_key, espn, observed_at + timedelta(seconds=1))
    counts = db.apply_official_result(match_key)
    assert counts["observations"] == 2  # dos eventos únicos; el duplicado no se duplica
    conn = db._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 0
        rows = _row_dicts(
            conn,
            "SELECT * FROM prediction_observation_results ORDER BY observation_id",
        )
        assert len(rows) == 2
        assert {row["result"] for row in rows} == {"WON", "LOST"}
        by_reason = {row["reject_reason"] for row in rows}
        assert by_reason == {"edge_within_noise", "needs_review"}
        for row in rows:
            assert row["r8_confirmed"] == 1
            assert row["source"] == "NBA"
            assert row["issued_at"] and row["model_fingerprint"]
            assert row["raw_probability"] is not None and row["calibrated_probability"] is not None
            assert row["evidence_digest"]
        assert _row_dicts(conn, "SELECT * FROM prediction_observations ORDER BY id") == before_obs
    finally:
        conn.close()
    # Idempotente y append-only.
    assert db.apply_official_result(match_key)["observations"] == 0
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("UPDATE prediction_observation_results SET result='LOST'")
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("DELETE FROM prediction_observation_results")

    # Auditoría diagnóstica: ahora existe cobertura de rechazados, sin convertirlos en picks.
    audit = db.get_calibration_audit()
    assert audit["segments"]["accepted"]["n"] == 0
    assert audit["segments"]["rejected"]["n_resolved"] == 1
    assert audit["segments"]["observational"]["n_resolved"] == 1
    report = build_prospective_readiness_report(
        db.db_path, now=NOW + timedelta(hours=6), bootstrap_samples=50
    )
    diagnostics = report["funnel_diagnostics"]
    assert diagnostics["segments"]["accepted"]["n_confirmed_outcomes"] == 0
    assert diagnostics["segments"]["rejected"]["n_confirmed_outcomes"] == 1
    assert diagnostics["segments"]["observational"]["n_confirmed_outcomes"] == 1
    assert diagnostics["segments"]["rejected"]["metrics"] is None  # muestra insuficiente
    assert report["funnel"]["observation_result_coverage"]["coverage_pct"] == 100.0


def test_observation_diagnostics_zero_coverage_no_fabricated_calibration(tmp_path):
    db_path = tmp_path / "obs-zero.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    _insert_observation(db, "obs-pending", issued=NOW + timedelta(hours=1),
                        match_key="BOS_vs_LAL_2026-12-01", reason="edge_within_noise",
                        experiment_id=trial["experiment_id"])
    report = build_prospective_readiness_report(
        db_path, now=NOW + timedelta(hours=6), bootstrap_samples=50
    )
    diag = report["funnel_diagnostics"]
    assert diag["segments"]["accepted"]["coverage_pct"] == 0.0
    assert diag["segments"]["rejected"]["n_confirmed_outcomes"] == 0
    assert diag["segments"]["rejected"]["sample_status"] == "no_results"
    assert diag["segments"]["rejected"]["metrics"] is None
    assert diag["selection_bias"]["quantifiable"] is False
    assert report["funnel"]["observation_result_coverage"]["coverage_pct"] == 0.0
    assert report["comparison"]["sensitivity"]["rejected_picks"]["computed"] is False
    assert "no_calibration" in report["funnel"]["note"] or "not quantifiable" in report["funnel"]["note"]


def test_funnel_diagnostics_computes_segment_metrics_only_when_sufficient():
    rows = []
    obs = []
    dates = [f"2026-12-{day:02d}" for day in range(1, 15)]
    for i in range(250):
        match_key = f"AAA_vs_BBB_{dates[i % 14]}"
        issued = datetime(2026, 11, 30, tzinfo=timezone.utc) + timedelta(minutes=i)
        start = issued + timedelta(hours=2)
        y_result = "WON" if i % 2 == 0 else "LOST"
        rows.append({
            "id": f"a-{i}", "outcome_key": f"ao-{i}", "match_key": match_key,
            "issued_at": issued.isoformat(), "issued_dt": issued,
            "start_time": start.isoformat(), "start_dt": start,
            "result": y_result, "r8": {"confirmed": True},
            "p_model": 0.7 if i % 2 == 0 else 0.3,
        })
        for classification, reason in (("rejected", "edge_within_noise"),
                                       ("observational", "needs_review")):
            obs.append({
                "id": f"{classification}-{i}", "event_key": f"{classification}-event-{i}",
                "match_key": match_key, "issued_at": issued.isoformat(),
                "issued_dt": issued, "start_time": start.isoformat(), "start_dt": start,
                "classification": classification, "reject_reason": reason,
                "result": y_result, "r8": {"confirmed": True},
                "calibrated_probability": 0.7 if i % 2 == 0 else 0.3,
            })
    diag = _funnel_diagnostics(
        rows, obs, n_bins=10, min_results=250, min_days=14,
        bootstrap_samples=50, seed=430,
    )
    for name in ("accepted", "rejected", "observational"):
        seg = diag["segments"][name]
        assert seg["n_confirmed_outcomes"] == 250
        assert seg["n_match_days"] == 14
        assert seg["sample_status"] == "sufficient"
        assert seg["metrics"] is not None
        assert seg["metrics"]["brier_score"] == pytest.approx(0.09)
        assert seg["metrics"]["log_loss"] > 0
        assert seg["metrics"]["ece"] is not None
    assert diag["segments"]["accepted"]["metrics"]["brier_ci95_cluster_match_key"] is not None
    assert diag["selection_bias"]["quantifiable"] is True


# ---------------------------------------------------------------------------
# 7. Informe con experimento abierto/cerrado, resultado tardío y datos futuros
# ---------------------------------------------------------------------------
def test_report_open_closed_late_result_and_future_data(tmp_path):
    db_path = tmp_path / "report-open-closed.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    exp_id = trial["experiment_id"]
    ends = datetime.fromisoformat(trial["ends_at"])
    issued = NOW + timedelta(hours=1)
    start = NOW + timedelta(hours=2)
    match_key = "AAA_vs_BBB_2026-12-01"
    _insert_prediction_sql(
        db, "inside-pending", issued=issued, start=start, match_key=match_key,
        experiment_id=exp_id,
    )
    open_report = build_prospective_readiness_report(
        db_path, now=NOW + timedelta(hours=3), bootstrap_samples=50
    )
    assert open_report["experiment"]["state"] == "open"
    assert open_report["window_counts"]["inside_window"] == 1
    assert open_report["population"]["pending"] == 1
    assert open_report["population"]["resolved"] == 0

    db.close_experiment(exp_id, "fin", now=ends)
    # Resultado añadido después del cierre con settled_at posterior a closed_at.
    late_settled = ends + timedelta(hours=2)
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO prediction_results
               (prediction_id, actual_value, result, settled_at, source)
               VALUES (?,?,?,?,?)""",
            ("inside-pending", 25, "WON", late_settled.isoformat(), "NBA"),
        )
        payload = _result_game(match_key, "NBA")
        raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
        conn.execute(
            """INSERT OR REPLACE INTO result_games
               (match_key, payload_json, digest, first_seen, checked_at, confirmed, state, reason)
               VALUES (?,?,?,?,?,?,?,?)""",
            (match_key, raw, hashlib.sha256(raw.encode()).hexdigest(),
             NOW.isoformat(), NOW.isoformat(), 1, "confirmed", "test"),
        )
    closed_one = build_prospective_readiness_report(
        db_path, now=ends + timedelta(days=1), bootstrap_samples=50
    )
    assert closed_one["experiment"]["state"] == "closed"
    assert closed_one["window_counts"]["inside_window"] == 1
    assert closed_one["population"]["resolved"] == 1
    assert closed_one["r8_audit"]["confirmed_results_won_lost"] == 1
    # Añadir una predicción/resultado futuro no altera la población cerrada.
    future_issued = ends + timedelta(days=1)
    _insert_prediction_sql(
        db, "future", issued=future_issued, start=future_issued + timedelta(hours=1),
        match_key="AAA_vs_BBB_2026-12-20", experiment_id=None,
        result="WON", settled_at=future_issued + timedelta(hours=3), actual=25,
    )
    closed_two = build_prospective_readiness_report(
        db_path, now=ends + timedelta(days=2), bootstrap_samples=50
    )
    assert closed_two["window_counts"]["inside_window"] == 1
    assert closed_two["window_counts"]["excluded_after_window"] == 1
    assert closed_two["population"]["predictions"] == 1
    assert closed_two["population"]["resolved"] == 1
    assert closed_two["population"]["confirmed_results"] == 1
    assert closed_two["comparison"]["paired_n"] == closed_one["comparison"]["paired_n"] == 0
    assert closed_two["lineage_audit"]["reconstructibility_counts"] == closed_one["lineage_audit"]["reconstructibility_counts"]
