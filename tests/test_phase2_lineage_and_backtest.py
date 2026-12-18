"""Fase 2/3: backtest point-in-time, rebaseline explicito y linaje durable."""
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

import config
from models import backtest
from storage.db import Database
from tools.freeze_baseline import freeze_baseline
from utils.model_identity import model_fingerprint

ROOT = Path(__file__).resolve().parents[1]
REAL_BACKUP = ROOT / "data" / "backups" / "baseline-20261216T005559Z.sqlite"


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _entry(name, base, dates, *, minutes=None, fg3a=None):
    n = len(dates)
    points = [float(base + (i % 5)) for i in range(n)]
    rebounds = [float(5 + (i % 3)) for i in range(n)]
    assists = [float(3 + (i % 2)) for i in range(n)]
    threes = [float(1 + (i % 3)) for i in range(n)]
    pra = [p + r + a for p, r, a in zip(points, rebounds, assists)]
    return {
        "player": name,
        "min_season": 32.0,
        "gp": n,
        "season": {
            "player_points": sum(points) / n,
            "player_rebounds": sum(rebounds) / n,
            "player_assists": sum(assists) / n,
            "player_threes": sum(threes) / n,
            "player_pra": sum(pra) / n,
        },
        "game_logs": {
            "player_points": points,
            "player_rebounds": rebounds,
            "player_assists": assists,
            "player_threes": threes,
            "player_pra": pra,
        },
        "minutes_logs": list(minutes or [32.0 + (i % 4) for i in range(n)]),
        "volume_logs": {"fg3a": list(fg3a or [5.0 + (i % 3) for i in range(n)])},
        "game_dates": list(dates),
    }


def _dataset():
    dates = [f"2026-11-{day:02d}" for day in range(1, 13)]
    return dates, {
        "alpha": _entry("Alpha", 20, dates),
        "beta": _entry("Beta", 14, dates),
    }


def test_backtest_point_in_time_cohort_is_future_invariant():
    dates, data = _dataset()
    before = backtest.run_walk_forward_backtest(data)

    mutated = copy.deepcopy(data)
    for key in ("alpha", "beta"):
        entry = mutated[key]
        for idx in range(8, len(dates)):
            entry["game_logs"]["player_points"][idx] = 90.0
            entry["game_logs"]["player_pra"][idx] = 150.0
            entry["minutes_logs"][idx] = 8.0
        # Filas futuras adicionales no deben alterar la cohorte ni las
        # predicciones de fechas pasadas.
        entry["game_dates"].extend(["2026-11-13", "2026-11-14"])
        entry["minutes_logs"].extend([10.0, 10.0])
        entry["volume_logs"]["fg3a"].extend([1.0, 1.0])
        for market in ("player_points", "player_rebounds", "player_assists", "player_threes", "player_pra"):
            entry["game_logs"][market].extend([99.0, 99.0])
    after = backtest.run_walk_forward_backtest(mutated)

    for date in dates[6:8]:
        assert after["by_date"][date] == before["by_date"][date]
        assert after["cohort_by_date"][date] == before["cohort_by_date"][date]

    # Cohorte identica al recortar todas las filas futuras.
    past_only = {
        key: {
            **entry,
            "game_dates": entry["game_dates"][:8],
            "minutes_logs": entry["minutes_logs"][:8],
            "volume_logs": {"fg3a": entry["volume_logs"]["fg3a"][:8]},
            "game_logs": {
                market: values[:8] for market, values in entry["game_logs"].items()
            },
        }
        for key, entry in data.items()
    }
    truncated = backtest.run_walk_forward_backtest(past_only)
    for date in dates[6:8]:
        assert truncated["by_date"][date] == before["by_date"][date]
        assert truncated["cohort_by_date"][date] == before["cohort_by_date"][date]


def test_backtest_rejects_unsorted_or_duplicate_game_dates():
    dates, data = _dataset()
    unsorted = copy.deepcopy(data)
    unsorted["alpha"]["game_dates"][3], unsorted["alpha"]["game_dates"][4] = (
        unsorted["alpha"]["game_dates"][4],
        unsorted["alpha"]["game_dates"][3],
    )
    with pytest.raises(ValueError, match="estrictamente"):
        backtest.run_walk_forward_backtest(unsorted)

    duplicate = copy.deepcopy(data)
    duplicate["beta"]["game_dates"][5] = duplicate["beta"]["game_dates"][4]
    with pytest.raises(ValueError, match="estrictamente"):
        backtest.run_walk_forward_backtest(duplicate)


def test_backtest_exposes_chronological_train_val_test_split():
    _, data = _dataset()
    result = backtest.run_walk_forward_backtest(data)
    split = result["date_split"]
    assert split["test_used_for_hyperparameter_selection"] is False
    assert set(result["by_split"]) == {"train", "val", "test"}
    parts = [split["train"], split["val"], split["test"]]
    assert all(part["n_dates"] > 0 and part["n_predictions"] > 0 for part in parts)
    assert sum(part["n_predictions"] for part in parts) == result["n_predictions"]
    assert parts[0]["end_date"] < parts[1]["start_date"]
    assert parts[1]["start_date"] <= parts[1]["end_date"] < parts[2]["start_date"]
    assert result["by_split"]["test"]["brier_score"] == split["test"]["brier_score"]


def test_real_backup_copy_migrates_additively_without_touching_original(tmp_path):
    if not REAL_BACKUP.exists():
        pytest.skip("copia local privada del baseline no incluida en el repositorio")
    assert REAL_BACKUP.exists(), "falta la copia read-only del baseline"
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
        old_trial_cols = {row[1] for row in conn.execute("PRAGMA table_info(trial_run)")}
        old_prediction_cols = {row[1] for row in conn.execute("PRAGMA table_info(predictions)")}
    finally:
        conn.close()
    assert before_snapshots and any(row[2] == "baseline_seed" for row in before_snapshots)
    assert "data_snapshot_id" not in old_trial_cols
    assert "data_snapshot_id" not in old_prediction_cols

    db = Database(str(copy_path))

    conn = sqlite3.connect(str(copy_path))
    try:
        after_snapshots = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
        assert after_snapshots == before_snapshots
        assert conn.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0] == len(before_snapshots)
        trial_cols = {row[1] for row in conn.execute("PRAGMA table_info(trial_run)")}
        assert {
            "model_fingerprint", "experiment_id", "status", "closed_at", "close_reason",
            "prediction_count", "data_snapshot_id",
        } <= trial_cols
        prediction_cols = {row[1] for row in conn.execute("PRAGMA table_info(predictions)")}
        assert "data_snapshot_id" in prediction_cols
        tables = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
        }
        assert {"prediction_observations", "colombia_raw"} <= tables
        triggers = {
            row[0]
            for row in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'").fetchall()
        }
        assert {
            "predictions_no_update", "predictions_no_delete",
            "prediction_observations_no_update", "prediction_observations_no_delete",
            "colombia_raw_no_update", "colombia_raw_no_delete",
        } <= triggers
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # Escribir en la copia no toca el backup original ni su permiso read-only.
    new_snapshot_id = db.save_snapshot("picks", {"after_migration": True})
    assert new_snapshot_id > 0
    assert db.get_latest_snapshot("picks")["data"] == {"after_migration": True}
    assert _sha256(REAL_BACKUP) == original_hash
    assert stat.S_IMODE(REAL_BACKUP.stat().st_mode) == original_mode
    assert _sha256(copy_path) != original_hash


def test_rebaseline_requires_reason_closed_experiment_and_previous_fingerprint(tmp_path):
    db_path = tmp_path / "rebaseline.sqlite"
    db = Database(str(db_path))
    backups = tmp_path / "backups"
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    baseline = freeze_baseline(
        db_path=db_path, backup_dir=backups, label="baseline", now=now, fingerprint="a" * 64
    )
    original_manifests = {path.name for path in backups.glob("*.json")}
    with pytest.raises(ValueError, match="reason"):
        freeze_baseline(
            db_path=db_path, backup_dir=backups, now=now, fingerprint="b" * 64,
            rebaseline=True, reason="",
        )

    trial = db.start_trial_once(now)
    with pytest.raises(ValueError, match="abierto"):
        freeze_baseline(
            db_path=db_path, backup_dir=backups, now=now + timedelta(hours=1),
            fingerprint="b" * 64, rebaseline=True, reason="nuevo baseline",
        )
    assert {path.name for path in backups.glob("*.json")} == original_manifests

    db.close_experiment(trial["experiment_id"], "cierre requerido para rebaseline", now=now + timedelta(days=1))
    manifest = freeze_baseline(
        db_path=db_path, backup_dir=backups, now=now + timedelta(days=2),
        fingerprint="b" * 64, rebaseline=True, reason="nuevo baseline",
    )
    assert manifest["rebaseline"] is True
    assert manifest["reason"] == "nuevo baseline"
    assert manifest["previous_fingerprint"] == "a" * 64
    assert manifest["model_fingerprint"] == "b" * 64
    assert manifest["snapshot_kind"] == "rebaseline_seed"
    assert manifest["data_snapshot_id"] != baseline["data_snapshot_id"]
    assert manifest["backup_path"] != baseline["backup_path"]
    assert manifest["manifest_path"] != baseline["manifest_path"]
    assert Path(manifest["backup_path"]).exists()
    assert stat.S_IMODE(Path(manifest["backup_path"]).stat().st_mode) & stat.S_IWUSR == 0
    assert stat.S_IMODE(Path(manifest["manifest_path"]).stat().st_mode) & stat.S_IWUSR == 0
    written = json.loads(Path(manifest["manifest_path"]).read_text(encoding="utf-8"))
    assert written["previous_fingerprint"] == "a" * 64
    assert written["reason"] == "nuevo baseline"

    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?",
            (manifest["data_snapshot_id"],),
        ).fetchone()
        copied = sqlite3.connect(manifest["backup_path"])
        try:
            copied_row = copied.execute(
                "SELECT kind, payload_json FROM snapshots WHERE id=?",
                (manifest["data_snapshot_id"],),
            ).fetchone()
        finally:
            copied.close()
    finally:
        conn.close()
    assert row is not None and row[0] == "rebaseline_seed"
    assert copied_row is not None and copied_row[0] == "rebaseline_seed"
    payload = json.loads(row[1])
    assert payload["previous_fingerprint"] == "a" * 64
    assert payload["reason"] == "nuevo baseline"
    assert payload["model_fingerprint"] == "b" * 64


def _future_pick(match_key, player="Test Player", **changes):
    start = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    pick = dict(
        kind="prop", player=player, match_key=match_key, market_code="player_points",
        side="over", line=20.5, bookmaker="BetPlay", odds=1.9, start_time=start,
        model_probability=0.65, market_probability=0.52, push_probability=0.0,
        est_prob_pct=65, market_prob_pct=52, stats_prob_pct=60,
        needs_review=False, market_style="two_way", bettable=True, signal_status="BETTABLE",
    )
    pick.update(changes)
    return pick


def test_record_predictions_lineage_and_observations_are_append_only(tmp_path):
    db = Database(str(tmp_path / "lineage.sqlite"))
    snapshot_id = db.save_snapshot("colombia_raw", {"events": {}, "props": []})
    fingerprint = "f" * 64
    accepted = _future_pick("BOS_vs_LAL_2099-01-01")
    observational = _future_pick(
        "BOS_vs_LAL_2099-01-02", player="Review Guy", needs_review=True,
        bettable=False, signal_status="REVIEW_BLOCKED",
    )
    rejected = {
        "match_key": "BOS_vs_LAL_2099-01-03", "player": "Rejected Guy",
        "market": "player_rebounds", "side": "under", "line": 8.5, "odds": 2.05,
        "bookmaker": "Rushbet", "raw_probability": 0.41, "prob_pct": 38.0,
        "calibrated_probability": 0.38, "reason": "edge_within_noise",
    }
    analysis = {
        "summary": {"model_fingerprint": fingerprint},
        "tier_a": [accepted], "tier_b": [observational], "tier_c": [],
        "candidate_audit": [
            rejected,
            {"match_key": "BOS_vs_LAL_2099-01-04", "player": "Qualified", "market": "player_points",
             "side": "over", "line": 20.5, "reason": "qualified", "prob_pct": 61.0},
        ],
    }
    db.record_predictions(
        analysis, data_snapshot_id=snapshot_id, model_fingerprint=fingerprint
    )

    conn = db._connect()
    try:
        prediction = conn.execute(
            "SELECT data_snapshot_id, model_fingerprint FROM predictions WHERE id=?",
            (accepted["prediction_id"],),
        ).fetchone()
        assert prediction["data_snapshot_id"] == snapshot_id
        assert prediction["model_fingerprint"] == fingerprint
        assert conn.execute(
            """SELECT COUNT(*) FROM predictions p
               LEFT JOIN snapshots s ON s.id = p.data_snapshot_id
               WHERE s.id IS NULL"""
        ).fetchone()[0] == 0
        assert conn.execute(
            """SELECT COUNT(*) FROM prediction_observations o
               LEFT JOIN snapshots s ON s.id = o.data_snapshot_id
               WHERE s.id IS NULL"""
        ).fetchone()[0] == 0
        rejected_row = conn.execute(
            """SELECT * FROM prediction_observations
               WHERE player='Rejected Guy'"""
        ).fetchone()
        assert rejected_row is not None
        assert rejected_row["reject_reason"] == "edge_within_noise"
        assert rejected_row["raw_probability"] == pytest.approx(0.41)
        assert rejected_row["calibrated_probability"] == pytest.approx(0.38)
        assert rejected_row["line"] == 8.5 and rejected_row["market_line"] == 8.5
        assert rejected_row["data_snapshot_id"] == snapshot_id
        assert rejected_row["model_fingerprint"] == fingerprint
        review_row = conn.execute(
            "SELECT reject_reason, raw_probability, calibrated_probability FROM prediction_observations WHERE player='Review Guy'"
        ).fetchone()
        assert review_row is not None
        assert review_row["reject_reason"] == "needs_review"
        assert review_row["raw_probability"] == pytest.approx(0.60)
        assert review_row["calibrated_probability"] == pytest.approx(0.65)
        assert conn.execute(
            "SELECT COUNT(*) FROM prediction_observations WHERE player='Qualified'"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    listed = db.get_prediction_observations()
    assert len(listed) == 2
    assert all("payload" in item for item in listed)
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("UPDATE prediction_observations SET reject_reason='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("DELETE FROM prediction_observations")

    # Sin snapshot explicito, la prediccion resuelve a un snapshot existente
    # (semilla del trial o snapshot de linaje creado por la propia llamada).
    fresh = Database(str(tmp_path / "fresh.sqlite"))
    fresh_pick = _future_pick("BOS_vs_LAL_2099-01-05")
    fresh.record_predictions({"tier_a": [fresh_pick], "tier_b": [], "tier_c": []})
    conn = fresh._connect()
    try:
        row = conn.execute(
            """SELECT p.data_snapshot_id, s.id FROM predictions p
               JOIN snapshots s ON s.id = p.data_snapshot_id
               WHERE p.id=?""",
            (fresh_pick["prediction_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert row is not None and row["data_snapshot_id"] == row["id"]


def test_snapshot_retention_temporal_and_protects_referenced(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "SNAPSHOT_RETENTION_DAYS", 30)
    db = Database(str(tmp_path / "retention.sqlite"))
    recent_ids = [db.save_snapshot("player_stats", {"i": i}) for i in range(35)]
    old_stamp = (datetime.now(timezone.utc) - timedelta(days=90)).isoformat()

    def save_old(kind, payload):
        snapshot_id = db.save_snapshot(kind, payload)
        with db._transaction() as conn:
            conn.execute("UPDATE snapshots SET created_at=? WHERE id=?", (old_stamp, snapshot_id))
        return snapshot_id

    prediction_snapshot = save_old("colombia_raw", {"source": "prediction"})
    accepted = _future_pick("BOS_vs_LAL_2099-02-01")
    db.record_predictions(
        {"tier_a": [accepted], "tier_b": [], "tier_c": []},
        data_snapshot_id=prediction_snapshot,
        model_fingerprint="fp-retention",
    )

    observation_snapshot = save_old("colombia_raw", {"source": "observation"})
    db.record_predictions(
        {"tier_a": [], "tier_b": [], "tier_c": [], "candidate_audit": [{
            "match_key": "BOS_vs_LAL_2099-02-02", "player": "Observed", "market": "player_points",
            "side": "over", "line": 20.5, "prob_pct": 40.0, "reason": "below_threshold",
        }]},
        data_snapshot_id=observation_snapshot,
        model_fingerprint="fp-retention",
    )

    trial = db.start_trial_once()
    trial_snapshot = save_old("odds_api_account", {"source": "trial-reference"})
    with db._transaction() as conn:
        conn.execute("UPDATE trial_run SET data_snapshot_id=? WHERE id=1", (trial_snapshot,))

    immutable_snapshot = save_old("baseline_seed", {"model_fingerprint": "fp-old"})
    unreferenced_snapshot = save_old("picks", {"unreferenced": True})

    # Un nuevo guardado dispara la poda por ventana temporal.
    trigger_snapshot = db.save_snapshot("picks", {"trigger": True})

    conn = db._connect()
    try:
        remaining = {
            int(row["id"])
            for row in conn.execute("SELECT id FROM snapshots").fetchall()
        }
        assert unreferenced_snapshot not in remaining
        assert prediction_snapshot in remaining
        assert observation_snapshot in remaining
        assert trial_snapshot in remaining
        assert immutable_snapshot in remaining
        assert trigger_snapshot in remaining
        assert set(recent_ids) <= remaining
        # La retencion es por ventana temporal, no un tope fijo de 30 por kind.
        recent_count = conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind='player_stats'"
        ).fetchone()[0]
        assert recent_count == 35
    finally:
        conn.close()
    assert trial["experiment_id"]


def _setup_server_refresh(tmp_path, monkeypatch, *, fail_reconcile=False):
    from api import server
    from collectors import schedule_consensus

    database = Database(str(tmp_path / "refresh-lineage.sqlite"))
    monkeypatch.setattr(server, "db", database)
    for kind, data in (
        ("player_stats", {"a": {"game_logs": {"player_points": [1, 2, 3, 4, 5]}}}),
        ("team_metrics", {"PHI": {}}),
        ("player_std", {"a": {}}),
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
        data["events"]["M"]["external_context"] = {"source": "NBA"}
        data["events"]["M"]["start_time"] = "2099-01-11T00:00:00Z"
        data["mutated_by_reconciliation"] = True
        if fail_reconcile:
            raise RuntimeError("reconciliacion fallo")
        return data

    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", reconcile)
    pick = _future_pick("M")
    monkeypatch.setattr(
        server, "run_full_analysis",
        lambda **kwargs: {
            "summary": {"version": config.VERSION},
            "tier_a": [pick], "tier_b": [], "tier_c": [],
            "parlays": [], "candidate_audit": [],
        },
    )
    return server, database, raw, pick


def test_colombia_raw_is_preserved_before_reconciliation(tmp_path, monkeypatch):
    server, database, raw, pick = _setup_server_refresh(tmp_path, monkeypatch)
    result = server.perform_refresh(False)
    assert result["ok"] is True

    saved_raw = database.get_latest_colombia_raw()
    assert saved_raw is not None
    assert saved_raw["data"] == raw
    assert "external_context" not in saved_raw["data"]["events"]["M"]
    assert saved_raw["data"]["events"]["M"]["start_time"] == "2099-01-10T23:00:00Z"
    conn = database._connect()
    try:
        rows = conn.execute(
            "SELECT id, payload_json FROM snapshots WHERE kind='colombia_raw' ORDER BY id"
        ).fetchall()
        assert len(rows) >= 2
        first_payload = json.loads(rows[0]["payload_json"])
        assert first_payload == raw
        latest_payload = json.loads(rows[-1]["payload_json"])
        assert latest_payload["mutated_by_reconciliation"] is True
        raw_snapshot_id = int(rows[0]["id"])
        prediction = conn.execute(
            "SELECT data_snapshot_id FROM predictions WHERE id=?",
            (pick["prediction_id"],),
        ).fetchone()
        assert prediction is not None
        assert prediction["data_snapshot_id"] == raw_snapshot_id
    finally:
        conn.close()

    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("UPDATE colombia_raw SET source='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("DELETE FROM colombia_raw")


def test_colombia_raw_survives_reconciliation_failure(tmp_path, monkeypatch):
    server, database, raw, _ = _setup_server_refresh(
        tmp_path, monkeypatch, fail_reconcile=True
    )
    result = server.perform_refresh(False)
    assert result["ok"] is False
    assert "reconciliacion fallo" in result["error"]

    saved_raw = database.get_latest_colombia_raw()
    assert saved_raw is not None and saved_raw["data"] == raw
    conn = database._connect()
    try:
        row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='colombia_raw' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        assert row is not None
        assert json.loads(row["payload_json"]) == raw
    finally:
        conn.close()
