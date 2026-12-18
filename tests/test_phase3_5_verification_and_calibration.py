"""Fase 3.5: verificacion rigurosa de puntos de control y auditoria estadistica."""
import copy
import hashlib
import json
import math
import os
import shutil
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from models import backtest, calibration_audit, model_lab
from models.trial_policy import apply_trial_policy
from storage.db import Database
from tools.freeze_baseline import main as freeze_baseline_main
from utils.model_identity import model_fingerprint

ROOT = Path(__file__).resolve().parents[1]
REAL_BACKUP = ROOT / "data" / "backups" / "baseline-20261216T005559Z.sqlite"
NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def _entry(name, base, dates, *, minutes=None):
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
        "volume_logs": {"fg3a": [5.0 + (i % 3) for i in range(n)]},
        "game_dates": list(dates),
    }


def _dataset():
    dates = [f"2026-11-{day:02d}" for day in range(1, 13)]
    return dates, {
        "alpha": _entry("Alpha", 20, dates),
        "beta": _entry("Beta", 14, dates),
    }


# ---------------------------------------------------------------------------
# Punto 1: split test intacto
# ---------------------------------------------------------------------------
def test_holdout_guard_rejects_optimizing_on_test():
    for module in (backtest, model_lab):
        assert module.require_selection_split("train") == "train"
        assert module.require_selection_split("val") == "val"
        with pytest.raises(ValueError, match="holdout"):
            module.require_selection_split("test")

    training_metrics = {
        "current": {"log_loss": 0.70},
        "poisson": {"log_loss": 0.68},
        "negative_binomial": {"log_loss": 0.69},
        "normal": {"log_loss": 0.71},
        "empirical": {"log_loss": 0.72},
    }
    assert model_lab.select_ensemble_weights(training_metrics, selection_split="train")["current"] == pytest.approx(0.6)
    with pytest.raises(ValueError, match="holdout"):
        model_lab.select_ensemble_weights(training_metrics, selection_split="test")


def test_backtest_declares_test_as_unused_holdout():
    _, data = _dataset()
    result = backtest.run_walk_forward_backtest(data)
    split = result["date_split"]
    assert split["test_used_for_hyperparameter_selection"] is False
    assert split["holdout_split"] == "test"
    assert split["selection_splits"] == ["train", "val"]
    assert "test" not in split["selection_splits"]


def test_model_lab_proposed_weights_do_not_read_test_block():
    dates = [f"2026-11-{day:02d}" for day in range(1, 21)]
    values = [20.0 + (i % 5) for i in range(20)]
    entry = {
        "player": "Alpha",
        "game_dates": dates,
        "minutes_logs": [30.0 + (i % 4) for i in range(20)],
        "game_logs": {"player_points": values},
        "volume_logs": {"fg3a": [5.0] * 20},
    }
    original = model_lab.train_registry({"alpha": entry})
    assert original["test_used_for_hyperparameter_selection"] is False
    assert original["selection_splits"] == ["train", "val"]
    assert original["holdout_split"] == "test"
    market = original["markets"]["player_points"]
    assert market["selection_split"] == "train"
    assert market["evaluation_split"] == "test"
    assert market["proposed_weights"]["current"] == pytest.approx(0.6)
    assert market["selected_candidates"]

    mutated_entry = copy.deepcopy(entry)
    # Solo se muta el bloque posterior al corte (test). El train queda intacto.
    for idx in range(14, 20):
        mutated_entry["game_logs"]["player_points"][idx] = 80.0 if idx % 2 else 0.0
    mutated = model_lab.train_registry({"alpha": mutated_entry})
    mutated_market = mutated["markets"]["player_points"]
    assert mutated_market["train_through"] == market["train_through"]
    assert mutated_market["proposed_weights"] == market["proposed_weights"]
    assert mutated_market["training_metrics"] == market["training_metrics"]
    assert mutated_market["selected_candidates"] == market["selected_candidates"]
    # La mutacion si afecta la evaluacion holdout, pero no la seleccion de pesos.
    assert mutated_market["candidate_metrics"] != market["candidate_metrics"]


def test_backtest_mutating_test_block_changes_test_not_train_or_val_selection():
    _, data = _dataset()
    before = backtest.run_walk_forward_backtest(copy.deepcopy(data))
    mutated = copy.deepcopy(data)
    for entry in mutated.values():
        for idx in range(10, 12):
            entry["game_logs"]["player_points"][idx] = 90.0 if idx % 2 else 0.0
            entry["game_logs"]["player_pra"][idx] = 150.0 if idx % 2 else 0.0
    after = backtest.run_walk_forward_backtest(mutated)
    assert before["by_split"]["train"] == after["by_split"]["train"]
    assert before["by_split"]["val"] == after["by_split"]["val"]
    assert before["by_split"]["test"] != after["by_split"]["test"]


# ---------------------------------------------------------------------------
# Punto 2: exclusion estricta de fecha t
# ---------------------------------------------------------------------------
def test_backtest_same_day_minutes_do_not_change_same_day_eligibility():
    dates = [f"2026-11-{day:02d}" for day in range(1, 11)]
    data = {
        "alpha": _entry("Alpha", 20, dates, minutes=[20.0] * len(dates)),
        "beta": _entry("Beta", 14, dates, minutes=[30.0] * len(dates)),
    }
    kwargs = dict(markets=("player_points",), min_history=6, max_players=1)
    before = backtest.run_walk_forward_backtest(copy.deepcopy(data), **kwargs)
    target_date = dates[6]  # fila t=6
    assert before["cohort_by_date"][target_date] == ["beta"]

    # Si la elegibilidad usara <= t, los 1000 minutos del propio dia t
    # convertiran a Alpha en el jugador con mayor promedio acumulado.
    mutated = copy.deepcopy(data)
    mutated["alpha"]["minutes_logs"][6] = 1000.0
    after = backtest.run_walk_forward_backtest(mutated, **kwargs)
    assert after["cohort_by_date"][target_date] == before["cohort_by_date"][target_date] == ["beta"]
    assert after["by_date"][target_date] == before["by_date"][target_date]
    assert backtest._strict_history([10, 11, 12, 13], 2) == [10, 11]


def test_backtest_same_day_threes_volume_does_not_change_same_day_metrics():
    dates = [f"2026-11-{day:02d}" for day in range(1, 11)]
    data = {"alpha": _entry("Alpha", 20, dates)}
    kwargs = dict(markets=("player_threes",), min_history=6, max_players=1)
    before = backtest.run_walk_forward_backtest(copy.deepcopy(data), **kwargs)
    target_date = dates[6]
    mutated = copy.deepcopy(data)
    mutated["alpha"]["volume_logs"]["fg3a"][6] = 999.0
    after = backtest.run_walk_forward_backtest(mutated, **kwargs)
    assert after["cohort_by_date"][target_date] == before["cohort_by_date"][target_date]
    assert after["by_date"][target_date] == before["by_date"][target_date]


def test_backtest_rejects_unsorted_and_duplicate_game_dates():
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


# ---------------------------------------------------------------------------
# Punto 3: migraciones idempotentes
# ---------------------------------------------------------------------------
def _schema_fingerprint(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        tables = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        columns = {
            table: [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            for table in tables
        }
        indexes = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        triggers = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger'"
            ).fetchall()
        )
        schema_sql = sorted(
            tuple(row)
            for row in conn.execute(
                """SELECT type, name, tbl_name, sql FROM sqlite_master
                   WHERE name NOT LIKE 'sqlite_%' AND sql IS NOT NULL"""
            ).fetchall()
        )
        foreign_keys = {
            table: [tuple(row) for row in conn.execute(f"PRAGMA foreign_key_list({table})").fetchall()]
            for table in tables
        }
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        bankroll_rows = conn.execute("SELECT COUNT(*) FROM bankroll_state").fetchone()[0]
        bankroll_state = conn.execute("SELECT * FROM bankroll_state ORDER BY id").fetchall()
        trial_run = conn.execute("SELECT * FROM trial_run ORDER BY id").fetchall()
        trial_history = conn.execute("SELECT * FROM trial_history ORDER BY id").fetchall()
        snapshots = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
    finally:
        conn.close()
    return {
        "tables": tables,
        "columns": columns,
        "indexes": indexes,
        "triggers": triggers,
        "schema_sql": schema_sql,
        "foreign_keys": foreign_keys,
        "integrity": integrity,
        "bankroll_rows": bankroll_rows,
        "bankroll_state": bankroll_state,
        "trial_run": trial_run,
        "trial_history": trial_history,
        "snapshots": snapshots,
    }


def _all_table_rows(db_path):
    conn = sqlite3.connect(str(db_path))
    try:
        tables = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        return {
            table: conn.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall()
            for table in tables
        }
    finally:
        conn.close()


def _projected_rows(db_path, original_schema):
    conn = sqlite3.connect(str(db_path))
    try:
        out = {}
        for table, cols in original_schema.items():
            col_sql = ", ".join(cols)
            out[table] = conn.execute(
                f"SELECT {col_sql} FROM {table} ORDER BY rowid"
            ).fetchall()
        return out
    finally:
        conn.close()


def test_schema_initialization_is_idempotent_on_new_db(tmp_path):
    db_path = tmp_path / "fresh-idempotent.sqlite"
    db = Database(str(db_path))
    db.save_snapshot("picks", {"keep": True})
    trial = db.start_trial_once(NOW)
    db.close_experiment(trial["experiment_id"], "cierre para historial", now=NOW + timedelta(hours=1))
    schema_before = _schema_fingerprint(db_path)
    rows_before = _all_table_rows(db_path)
    assert schema_before["integrity"] == "ok" and schema_before["bankroll_rows"] == 1
    assert "trial_history" in schema_before["tables"]

    Database(str(db_path))  # segunda inicializacion consecutiva

    schema_after = _schema_fingerprint(db_path)
    rows_after = _all_table_rows(db_path)
    assert schema_after == schema_before
    assert rows_after == rows_before
    assert schema_after["integrity"] == "ok" and schema_after["bankroll_rows"] == 1
    assert schema_after["trial_run"] == schema_before["trial_run"]
    assert schema_after["trial_history"] == schema_before["trial_history"] == []
    assert schema_after["bankroll_state"] == schema_before["bankroll_state"]
    assert schema_after["snapshots"] == schema_before["snapshots"]
    assert trial["experiment_id"]


def test_schema_initialization_is_idempotent_on_baseline_copy(tmp_path):
    if not REAL_BACKUP.exists():
        pytest.skip("copia local privada del baseline no incluida en el repositorio")
    assert REAL_BACKUP.exists()
    original_hash = _sha256(REAL_BACKUP)
    original_mode = os.stat(REAL_BACKUP).st_mode
    original_projection = {}
    conn = sqlite3.connect(f"file:{REAL_BACKUP.as_posix()}?mode=ro", uri=True)
    try:
        original_tables = sorted(
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        )
        original_schema = {
            table: [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
            for table in original_tables
        }
        original_snapshots = conn.execute(
            "SELECT id, created_at, kind, payload_json FROM snapshots ORDER BY id"
        ).fetchall()
        for table, cols in original_schema.items():
            col_sql = ", ".join(cols)
            original_projection[table] = conn.execute(
                f"SELECT {col_sql} FROM {table} ORDER BY rowid"
            ).fetchall()
    finally:
        conn.close()
    copy_path = tmp_path / "baseline-copy.sqlite"
    shutil.copy2(REAL_BACKUP, copy_path)
    os.chmod(copy_path, 0o600)

    Database(str(copy_path))  # primera inicializacion / migracion aditiva
    schema_first = _schema_fingerprint(copy_path)
    rows_first = _all_table_rows(copy_path)
    # Las tablas/columnas/filas historicas originales se conservan intactas.
    assert _projected_rows(copy_path, original_schema) == original_projection
    assert schema_first["snapshots"] == original_snapshots
    assert {
        "tables", "columns", "indexes", "triggers", "schema_sql",
        "foreign_keys", "bankroll_state", "trial_run", "trial_history",
        "snapshots",
    } <= set(schema_first)

    Database(str(copy_path))  # segunda inicializacion consecutiva

    schema_second = _schema_fingerprint(copy_path)
    rows_second = _all_table_rows(copy_path)
    assert schema_second == schema_first
    assert rows_second == rows_first
    assert schema_second["integrity"] == "ok" and schema_second["bankroll_rows"] == 1
    assert schema_second["snapshots"] == original_snapshots
    assert _projected_rows(copy_path, original_schema) == original_projection
    assert _sha256(REAL_BACKUP) == original_hash
    assert os.stat(REAL_BACKUP).st_mode == original_mode


# ---------------------------------------------------------------------------
# Punto 4: colombia_raw ante fallo parcial
# ---------------------------------------------------------------------------
def test_colombia_raw_is_committed_before_partial_refresh_exception(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus

    database = Database(str(tmp_path / "refresh-partial.sqlite"))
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

    observed = {}

    def fail_mid_refresh(data, official):
        # Simula una transformacion destructiva antes de fallar.
        data["events"]["M"]["start_time"] = "MUTATED_BY_RECONCILE"
        data["mutated_by_reconciliation"] = True
        # Una conexion independiente debe ver el commit ya realizado.
        conn = sqlite3.connect(str(database.db_path))
        conn.row_factory = sqlite3.Row
        try:
            row = conn.execute(
                """SELECT id, captured_at, source, payload_sha256, payload_json
                   FROM colombia_raw ORDER BY id DESC LIMIT 1"""
            ).fetchone()
            observed["row"] = dict(row) if row else None
            observed["payload"] = json.loads(row["payload_json"]) if row else None
            observed["snapshot_count"] = conn.execute(
                "SELECT COUNT(*) FROM snapshots WHERE kind='colombia_raw'"
            ).fetchone()[0]
            observed["count"] = conn.execute("SELECT COUNT(*) FROM colombia_raw").fetchone()[0]
        finally:
            conn.close()
        raise RuntimeError("fallo a mitad de refresh")

    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", fail_mid_refresh)
    result = server.perform_refresh(False)
    assert result["ok"] is False
    assert "fallo a mitad de refresh" in result["error"]
    assert observed["count"] == 1 and observed["payload"] == raw
    assert observed["snapshot_count"] >= 1
    assert observed["row"]["captured_at"]
    assert observed["row"]["source"] == "fetch_all_colombia"
    expected_sha = hashlib.sha256(
        json.dumps(raw, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    assert observed["row"]["payload_sha256"] == expected_sha

    saved_raw = database.get_latest_colombia_raw()
    assert saved_raw is not None and saved_raw["data"] == raw
    assert "MUTATED_BY_RECONCILE" not in json.dumps(saved_raw["data"])
    conn = database._connect()
    try:
        snapshot_row = conn.execute(
            """SELECT payload_json, created_at FROM snapshots
               WHERE kind='colombia_raw' ORDER BY id ASC LIMIT 1"""
        ).fetchone()
    finally:
        conn.close()
    assert snapshot_row is not None and json.loads(snapshot_row["payload_json"]) == raw
    assert snapshot_row["created_at"]

    # Triggers append-only: UPDATE y DELETE sobre colombia_raw fallan.
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("UPDATE colombia_raw SET source='tampered'")
    with pytest.raises(sqlite3.IntegrityError):
        with database._transaction() as conn:
            conn.execute("DELETE FROM colombia_raw")


# ---------------------------------------------------------------------------
# Punto 5: warning de pytest documentado
# ---------------------------------------------------------------------------
def test_testing_documents_starlette_warning_origin():
    text = (ROOT / "README.md").read_text(encoding="utf-8")
    assert "StarletteDeprecationWarning" in text
    assert "starlette/testclient.py" in text
    assert "fastapi/testclient.py" in text
    assert "httpx2" in text


# ---------------------------------------------------------------------------
# Punto 6: recuperacion tras rebaseline
# ---------------------------------------------------------------------------
def test_full_lifecycle_rebaseline_resets_experiment_and_reenables_recommendations(
    tmp_path, monkeypatch, capsys
):
    db_path = tmp_path / "lifecycle.sqlite"
    db = Database(str(db_path))
    original_fp = model_fingerprint()
    first = db.start_trial_once(NOW)
    old_experiment = first["experiment_id"]
    assert first["state"] == "open" and first["compatible"] is True

    pick_active = dict(
        match_key="BOS_vs_LAL_2026-12-02", bettable=True, market_style="two_way",
        signal_status="BETTABLE", payout={"stake_cop": 500},
    )
    apply_trial_policy({"tier_a": [pick_active], "tier_b": [], "tier_c": []}, first)
    assert pick_active["bettable"] is True and pick_active["payout"]["stake_cop"] == 500

    # Cambio de fingerprint: pausa recomendaciones sin cerrar el experimento.
    monkeypatch.setattr(config, "K_EDGE", config.K_EDGE + 1)
    assert model_fingerprint() != original_fp
    changed = db.trial_status(NOW + timedelta(hours=1))
    assert changed["state"] == "changed"
    assert changed["compatible"] is False
    assert changed["status"] == "open" and changed["closed"] is False
    pick_changed = dict(pick_active)
    pick_changed["payout"] = {"stake_cop": 500}
    apply_trial_policy({"tier_a": [pick_changed], "tier_b": [], "tier_c": []}, changed)
    assert pick_changed["bettable"] is False
    assert pick_changed["signal_status"] == "PAPER_SIGNAL"
    assert pick_changed["payout"]["stake_cop"] == 0

    # Cierre formal: sin rebaseline, reiniciar no reabre.
    closed = db.close_experiment(
        old_experiment, "cambio de modelo; cierre previo a rebaseline",
        now=NOW + timedelta(hours=2),
    )
    assert closed["status"] == "closed" and closed["closed"] is True
    still_closed = db.start_trial_once(NOW + timedelta(hours=3))
    assert still_closed["experiment_id"] == old_experiment
    assert still_closed["status"] == "closed"

    # Rebaseline por CLI (tools/freeze_baseline.py --rebaseline).
    backups = tmp_path / "backups"
    rc = freeze_baseline_main(
        [
            "--db", str(db_path),
            "--backup-dir", str(backups),
            "--rebaseline",
            "--reason", "nuevo baseline por cambio de fingerprint",
        ]
    )
    assert rc == 0
    manifest = json.loads(capsys.readouterr().out)
    assert manifest["rebaseline"] is True
    assert manifest["previous_fingerprint"] == original_fp
    assert manifest["model_fingerprint"] == model_fingerprint()
    assert manifest["snapshot_kind"] == "rebaseline_seed"
    assert Path(manifest["backup_path"]).exists()
    assert Path(manifest["manifest_path"]).exists()
    assert manifest["reason"] == "nuevo baseline por cambio de fingerprint"
    rebaseline_snapshot_id = manifest["data_snapshot_id"]

    # Nuevo trial: ventana nueva, fingerprint actual y recomendaciones activas.
    new_now = NOW + timedelta(days=2)
    second = db.start_trial_once(new_now)
    assert second["status"] == "open" and second["state"] == "open"
    assert second["compatible"] is True
    assert second["experiment_id"] != old_experiment
    assert second["fingerprint"] == model_fingerprint() != original_fp
    assert second["closed_at"] is None and second["prediction_count"] == 0
    assert second["started_at"] == new_now.isoformat()
    assert second["ends_at"] == (new_now + timedelta(days=config.TRIAL_DAYS)).isoformat()

    pick_recovered = dict(
        match_key="BOS_vs_LAL_2026-12-03", bettable=True, market_style="two_way",
        signal_status="BETTABLE", payout={"stake_cop": 500},
    )
    apply_trial_policy(
        {"tier_a": [pick_recovered], "tier_b": [], "tier_c": []}, second
    )
    assert pick_recovered["bettable"] is True
    assert pick_recovered["signal_status"] == "BETTABLE"
    assert pick_recovered["payout"]["stake_cop"] == 500

    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        history = [dict(row) for row in conn.execute("SELECT * FROM trial_history ORDER BY id")]
        seed_rows = [
            dict(row)
            for row in conn.execute(
                """SELECT id, kind, payload_json FROM snapshots
                   WHERE kind IN ('experiment_seed','rebaseline_seed') ORDER BY id"""
            ).fetchall()
        ]
    finally:
        conn.close()
    assert len(history) == 1
    assert history[0]["experiment_id"] == old_experiment
    assert history[0]["status"] == "closed"
    assert history[0]["rebaseline_snapshot_id"] == rebaseline_snapshot_id
    kinds = [row["kind"] for row in seed_rows]
    assert kinds == ["experiment_seed", "rebaseline_seed", "experiment_seed"]
    rebaseline_payload = json.loads(seed_rows[1]["payload_json"])
    assert rebaseline_payload["previous_fingerprint"] == original_fp
    assert rebaseline_payload["model_fingerprint"] == model_fingerprint()
    assert rebaseline_payload["reason"] == "nuevo baseline por cambio de fingerprint"

    # Los snapshots semilla quedan ordenados y protegidos contra UPDATE/DELETE.
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute(
                "DELETE FROM snapshots WHERE id=?", (rebaseline_snapshot_id,)
            )
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute(
                "UPDATE snapshots SET payload_json='{}' WHERE id=?",
                (rebaseline_snapshot_id,),
            )


def test_rebaseline_is_blocked_while_experiment_is_open(tmp_path, capsys):
    db_path = tmp_path / "open-rebaseline.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    backups = tmp_path / "backups-open"
    rc = freeze_baseline_main(
        [
            "--db", str(db_path),
            "--backup-dir", str(backups),
            "--rebaseline",
            "--reason", "no debe permitirse con trial abierto",
        ]
    )
    assert rc == 2
    assert "abierto" in capsys.readouterr().err
    assert not backups.exists()
    assert db.trial_status(NOW + timedelta(hours=1))["status"] == "open"
    assert db.trial_status(NOW + timedelta(hours=1))["experiment_id"] == trial["experiment_id"]


# ---------------------------------------------------------------------------
# Bloque de calibracion estadistica
# ---------------------------------------------------------------------------
def test_calibration_audit_metrics_intervals_and_rejections():
    rows = []
    specs = [
        ("p1", "WON", 0.7, 20.0),
        ("p2", "LOST", 0.7, 25.0),
        ("p3", "LOST", 0.3, 18.0),
        ("p4", "WON", 0.3, 10.0),
    ]
    for ident, result, p_model, actual in specs:
        rows.append(
            {
                "id": ident,
                "outcome_key": f"outcome-{ident}",
                "match_key": "BOS_vs_LAL_2026-11-01",
                "issued_at": "2026-11-01T10:00:00+00:00",
                "start_time": "2026-11-01T23:00:00+00:00",
                "p_model": p_model,
                "p_market": 0.55,
                "odds": 1.9,
                "result": result,
                "actual_value": actual,
                "payload_json": json.dumps({"projection": 20.0, "std": 2.0}),
            }
        )
    observations = [
        {"reject_reason": "edge_within_noise"},
        {"reject_reason": "edge_within_noise"},
        {"reject_reason": "needs_review"},
        {"reject_reason": "below_threshold"},
    ]
    report = calibration_audit.compute_calibration_audit(rows, observations, now=NOW)
    assert report["n_resolved"] == 4
    assert report["brier_score"] == pytest.approx(0.29)
    assert report["brier_model"] == pytest.approx(0.29)
    expected_ll = -(2 * math.log(0.7) + 2 * math.log(0.3)) / 4
    assert report["log_loss"] == pytest.approx(expected_ll)
    # bin 0.3: pred .3 vs observed .5; bin 0.7: pred .7 vs observed .5.
    assert report["ece"] == pytest.approx(0.2)
    bins = {row["bin"]: row for row in report["calibration_bins"]}
    assert bins["0.3-0.4"]["n"] == 2 and bins["0.3-0.4"]["gap"] == pytest.approx(0.2)
    assert bins["0.7-0.8"]["n"] == 2 and bins["0.7-0.8"]["gap"] == pytest.approx(0.2)

    coverage = report["interval_coverage_p05_p95"]
    assert coverage["n"] == 4 and coverage["covered"] == 2
    assert coverage["coverage"] == pytest.approx(0.5)
    assert coverage["coverage_pct"] == pytest.approx(50.0)
    assert coverage["methods"] == {"projection_pm_1p645_std": 4}

    rejections = report["rejections"]
    assert rejections["observations_total"] == 4
    assert rejections["rejection_rate_pct"] == pytest.approx(50.0)
    assert rejections["by_reason"]["edge_within_noise"]["count"] == 2
    assert rejections["by_reason"]["edge_within_noise"]["rate_pct"] == pytest.approx(50.0)
    assert rejections["by_reason"]["needs_review"]["count"] == 1
    assert rejections["top_reason"] == "edge_within_noise"


def test_calibration_audit_segments_pending_and_explicit_intervals():
    base = {
        "match_key": "BOS_vs_LAL_2026-11-01",
        "issued_at": "2026-11-01T10:00:00+00:00",
        "start_time": "2026-11-01T23:00:00+00:00",
        "p_market": 0.55,
        "odds": 1.9,
    }
    rows = [
        {
            **base, "id": "p1", "outcome_key": "o1", "p_model": 0.8,
            "result": "WON", "actual_value": 22.0,
            "payload_json": json.dumps({"p05": 15.0, "p95": 25.0}),
        },
        {
            **base, "id": "p2", "outcome_key": "o2", "p_model": 0.2,
            "result": "LOST", "actual_value": 30.0,
            "payload_json": json.dumps({"p05": 15.0, "p95": 25.0}),
        },
        {
            **base, "id": "p3", "outcome_key": "o3", "p_model": 0.6,
            "payload_json": json.dumps({"projection": 20.0, "std": 2.0}),
        },
        {
            **base, "id": "p4", "outcome_key": "o4", "p_model": 0.6,
            "result": "VOID", "actual_value": 20.0,
            "payload_json": json.dumps({"projection": 20.0, "std": 2.0}),
        },
    ]
    observations = [
        {
            "reject_reason": "edge_within_noise", "result": "WON", "p_model": 0.4,
            "actual_value": 10.0,
            "payload_json": json.dumps({"p05": 5.0, "p95": 15.0}),
        },
        {"reject_reason": "below_threshold"},
        {"reject_reason": "needs_review"},
        {"reject_reason": "observational"},
    ]
    report = calibration_audit.compute_calibration_audit(rows, observations, now=NOW)
    segments = report["segments"]
    assert set(segments) == {"accepted", "rejected", "observational", "resolved", "pending"}
    assert segments["accepted"]["n"] == 4
    assert segments["accepted"]["n_resolved"] == 2
    assert segments["accepted"]["n_pending"] == 1
    assert segments["accepted"]["n_void_or_excluded"] == 1
    assert segments["resolved"]["n"] == 2
    assert segments["pending"]["n"] == 1
    assert segments["pending"]["brier_score"] is None
    assert segments["rejected"]["n"] == 2
    assert segments["rejected"]["n_resolved"] == 1
    assert segments["rejected"]["brier_score"] == pytest.approx((0.4 - 1.0) ** 2)
    assert segments["rejected"]["by_reason"]["edge_within_noise"]["count"] == 1
    assert segments["observational"]["n"] == 2
    assert segments["observational"]["n_resolved"] == 0
    assert segments["observational"]["by_reason"]["needs_review"]["count"] == 1
    assert segments["observational"]["by_reason"]["observational"]["count"] == 1
    assert report["counts"]["unresolved"] == 1
    assert report["counts"]["void_or_excluded"] == 1

    coverage = report["interval_coverage_p05_p95"]
    assert coverage["n"] == 2 and coverage["covered"] == 1
    assert coverage["methods"] == {"explicit_p05_p95": 2}
    rejected_coverage = segments["rejected"]["interval_coverage_p05_p95"]
    assert rejected_coverage["n"] == 1 and rejected_coverage["covered"] == 1
    assert rejected_coverage["methods"] == {"explicit_p05_p95": 1}


def test_calibration_audit_reads_db_tables(tmp_path):
    db = Database(str(tmp_path / "calibration.sqlite"))
    snapshot_id = db.save_snapshot("colombia_raw", {"events": {}})
    with db._transaction() as conn:
        for idx, (result, p_model, actual) in enumerate(
            [("WON", 0.7, 21.0), ("LOST", 0.7, 30.0)], start=1
        ):
            payload = {
                "market_style": "two_way",
                "model_probability": p_model,
                "projection": 20.0,
                "std": 2.0,
            }
            conn.execute(
                """INSERT INTO predictions
                   (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                    match_key, player_key, market, side, line, bookmaker, odds, p_model,
                    p_market, p_push, eligible, payload_json, data_snapshot_id)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"p{idx}", "2026-11-01T10:00:00+00:00",
                    "2026-11-01T23:00:00+00:00", config.VERSION, "fp-test",
                    f"outcome-{idx}", "BOS_vs_LAL_2026-11-01", f"player{idx}",
                    "player_points", "over", 20.5, "BetPlay", 1.9, p_model, 0.55,
                    0.0, 1, json.dumps(payload), snapshot_id,
                ),
            )
            conn.execute(
                """INSERT INTO prediction_results
                   (prediction_id, actual_value, result, settled_at, source)
                   VALUES (?, ?, ?, ?, 'NBA')""",
                (f"p{idx}", actual, result, "2026-11-02T00:00:00+00:00"),
            )
        for idx, reason in enumerate(
            ["edge_within_noise", "needs_review", "below_threshold"], start=1
        ):
            conn.execute(
                """INSERT INTO prediction_observations
                   (id, issued_at, match_key, player, player_key, market, side, line,
                    market_line, odds, bookmaker, tier, raw_probability, calibrated_probability,
                    reject_reason, data_snapshot_id, model_fingerprint, payload_json)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    f"o{idx}", "2026-11-01T10:00:00+00:00", "BOS_vs_LAL_2026-11-01",
                    f"Obs {idx}", f"obs {idx}", "player_points", "over", 20.5, 20.5,
                    1.9, "BetPlay", "B", 0.6, 0.58, reason, snapshot_id, "fp-test",
                    json.dumps({"reason": reason}),
                ),
            )
    report = db.get_calibration_audit(now=NOW)
    assert report["n_resolved"] == 2
    assert report["brier_score"] == pytest.approx(0.29)
    expected_ll = -(math.log(0.7) + math.log(0.3)) / 2
    assert report["log_loss"] == pytest.approx(expected_ll)
    assert report["interval_coverage_p05_p95"]["n"] == 2
    assert report["interval_coverage_p05_p95"]["covered"] == 1
    assert report["rejections"]["by_reason"]["edge_within_noise"]["count"] == 1
    assert report["rejections"]["observations_total"] == 3


# ---------------------------------------------------------------------------
# Bloque de calidad de datos por fuente
# ---------------------------------------------------------------------------
def test_data_quality_report_healthy_sources(tmp_path):
    db = Database(str(tmp_path / "quality-ok.sqlite"))
    now = datetime.now(timezone.utc)
    match_key = "BOS_vs_LAL_2026-12-15"
    events = {
        match_key: {
            "home_abbr": "BOS",
            "away_abbr": "LAL",
            "start_time": (now + timedelta(hours=3)).isoformat(),
            "schedule_conflict": False,
            "schedule_verification": {
                "status": "confirmed",
                "difference_minutes": 2.0,
                "tolerance_minutes": 20.0,
                "provider_start_time": (now + timedelta(hours=3)).isoformat(),
                "nba_start_time": (now + timedelta(hours=3, minutes=2)).isoformat(),
            },
        }
    }
    colombia_payload = {
        "events": events,
        "props": [{"match_key": match_key}],
        "markets": [{"match_key": match_key}],
        "book_counts": {"BetPlay": 10, "Rushbet": 8},
        "errors": {},
    }
    db.save_colombia_raw(colombia_payload, captured_at=now.isoformat())
    db.save_snapshot("colombia_raw", colombia_payload)
    db.save_snapshot(
        "injuries",
        {
            "by_player": {
                "a": {"player": "A", "status": "OUT", "updated_at": now.isoformat()},
            },
            "by_team": {
                "BOS": [{"player": "A", "status": "OUT", "updated_at": now.isoformat()}],
            },
            "fetched_at": now.isoformat(),
            "official_report_at": now.isoformat(),
            "by_event": {
                match_key: {
                    "teams": {"BOS": "submitted", "LAL": "submitted"},
                    "by_team": {},
                }
            },
        },
    )
    report = db.get_data_quality_report(now=now)
    assert report["ok"] is True and report["overall_status"] == "ok"
    assert report["badges"] == [] and report["diagnostics"] == []
    for source in ("colombia_raw", "injuries", "availability", "schedule", "snapshots"):
        assert report["sources"][source]["status"] == "ok"
        assert report["sources"][source]["missing_rate"] == 0.0
        assert report["sources"][source]["error_rate"] == 0.0
        assert report["sources"][source]["observed_at"]
    colombia = report["sources"]["colombia_raw"]
    assert colombia["payload_empty"] is False
    assert colombia["payload_complete"] is True
    assert colombia["raw_payload_integrity_ok"] is True
    assert colombia["details"]["duplicate_events"] == 0
    availability = report["sources"]["availability"]
    assert availability["r7_missing_is_never_healthy"] is True
    assert availability["missing_means_healthy"] is False
    assert availability["details"]["submitted_cells"] == 2
    assert availability["not_submitted_rate"] == 0.0
    assert report["sources"]["injuries"]["r7_missing_is_never_healthy"] is True
    schedule = report["sources"]["schedule"]
    assert schedule["details"]["confirmed"] == 1
    assert schedule["details"]["conflicts"] == 0
    assert schedule["details"]["providers_selected"]
    assert schedule["details"]["selection_reasons"]["within_tolerance_use_nba_time"] == 1
    snapshots = report["sources"]["snapshots"]
    assert snapshots["delete_guard_present"] is True
    assert snapshots["update_guard_present"] is True
    assert snapshots["snapshot_count"] == 2


def test_data_quality_flags_injuries_and_availability_errors_under_r7():
    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=10)).isoformat()
    events = {"M": {"home_abbr": "BOS", "away_abbr": "LAL"}}
    failed = {
        "created_at": old,
        "data": {
            "by_player": {},
            "by_team": {},
            "fetched_at": old,
            "availability_error": "Reporte oficial NBA no disponible",
        },
    }
    availability = calibration_audit.assess_availability_quality(
        failed, events=events, now=now
    )
    assert availability["status"] == "error"
    assert availability["error_rate"] == 1.0
    assert availability["missing_rate"] == 1.0
    assert availability["r7_missing_is_never_healthy"] is True
    assert "availability_error" in {badge["code"] for badge in availability["badges"]}

    injuries = calibration_audit.assess_injuries_quality(failed, now=now)
    assert injuries["status"] == "stale"
    assert injuries["fresh"] is False
    assert injuries["r7_missing_is_never_healthy"] is True
    assert "injuries_stale" in {badge["code"] for badge in injuries["badges"]}

    incomplete = {
        "created_at": now.isoformat(),
        "data": {
            "fetched_at": now.isoformat(),
            "by_player": {"a": {"player": "A", "status": "", "updated_at": None}},
            "by_team": {},
        },
    }
    incomplete_report = calibration_audit.assess_injuries_quality(incomplete, now=now)
    assert incomplete_report["status"] == "degraded"
    assert incomplete_report["missing_rate"] == 1.0
    assert incomplete_report["details"]["incomplete_records"] == 1

    error_snapshot = {
        "created_at": now.isoformat(),
        "data": {"error": "ESPN down"},
    }
    error_report = calibration_audit.assess_injuries_quality(error_snapshot, now=now)
    assert error_report["status"] == "error"
    assert error_report["error_rate"] == 1.0
    assert error_report["missing_rate"] == 1.0

    partial = {
        "created_at": now.isoformat(),
        "data": {
            "official_report_at": now.isoformat(),
            "fetched_at": now.isoformat(),
            "by_event": {
                "M": {"teams": {"BOS": "submitted", "LAL": "not_submitted"}},
            },
        },
    }
    partial_report = calibration_audit.assess_availability_quality(
        partial, events=events, now=now
    )
    assert partial_report["status"] == "degraded"
    assert partial_report["missing_rate"] == 0.5
    assert partial_report["details"]["not_submitted_cells"] == 1
    assert partial_report["r7_missing_is_never_healthy"] is True
    assert "availability_incomplete" in {badge["code"] for badge in partial_report["badges"]}


def test_data_quality_flags_schedule_conflict():
    now = datetime.now(timezone.utc)
    snapshot = {
        "created_at": now.isoformat(),
        "data": {
            "events": {
                "M1": {
                    "start_time": "2026-12-15T23:00:00+00:00",
                    "schedule_conflict": True,
                    "schedule_verification": {
                        "status": "conflict",
                        "difference_minutes": 45.0,
                        "tolerance_minutes": 20.0,
                        "provider_start_time": "2026-12-15T23:00:00+00:00",
                        "nba_start_time": "2026-12-15T23:45:00+00:00",
                    },
                }
            }
        },
    }
    report = calibration_audit.assess_schedule_quality(snapshot, now=now)
    assert report["status"] == "conflict"
    assert report["details"]["conflicts"] == 1
    assert report["details"]["discrepancy_rate"] == pytest.approx(1.0)
    assert report["details"]["max_difference_minutes"] == pytest.approx(45.0)
    assert report["details"]["tolerance_minutes"] == pytest.approx(20.0)
    assert report["details"]["discrepancies"][0]["match_key"] == "M1"
    assert "schedule_conflict" in {badge["code"] for badge in report["badges"]}


def _assert_badge_schema(badges):
    required = {"source", "code", "level", "message", "observed_at", "details"}
    for badge in badges:
        assert required <= set(badge), badge
        assert badge["level"] in calibration_audit.BADGE_LEVELS
        assert isinstance(badge["source"], str) and badge["source"]
        assert isinstance(badge["code"], str) and badge["code"]
        assert isinstance(badge["message"], str) and badge["message"]
        assert isinstance(badge["details"], dict)
        datetime.fromisoformat(badge["observed_at"].replace("Z", "+00:00"))


def test_colombia_raw_quality_detects_empty_incomplete_duplicates_and_integrity():
    now = datetime.now(timezone.utc)
    missing = calibration_audit.assess_colombia_raw_quality(None, now=now)
    assert missing["status"] == "missing"
    assert "source_missing" in {b["code"] for b in missing["badges"]}
    assert missing["badges"][0]["level"] == "critical"

    empty = calibration_audit.assess_colombia_raw_quality(
        {"id": 1, "created_at": now.isoformat(), "data": {"events": {}, "props": [], "markets": [], "book_counts": {}, "errors": {}}},
        raw_record={"id": 1, "captured_at": now.isoformat(), "source": "fetch_all_colombia", "payload_sha256": "x", "payload_json": "{}"},
        now=now,
    )
    assert empty["status"] == "error"
    assert empty["payload_empty"] is True
    assert empty["missing_rate"] == 1.0
    assert "source_empty" in {b["code"] for b in empty["badges"]}

    bad = {
        "events": {
            "M1": {"home_abbr": "BOS", "away_abbr": "LAL", "start_time": None, "nba_game_id": "1"},
            "M2": {"home_abbr": "BOS", "away_abbr": "LAL", "start_time": now.isoformat(), "nba_game_id": "1"},
        },
        "book_counts": {"BetPlay": 2, "Stake": 0},
        "errors": {"Stake": "timeout"},
    }
    bad_report = calibration_audit.assess_colombia_raw_quality(
        {"id": 2, "created_at": now.isoformat(), "data": bad},
        raw_record={"id": 2, "captured_at": now.isoformat(), "source": "fetch_all_colombia", "payload_sha256": "bad", "payload_json": "{}"},
        now=now,
    )
    assert bad_report["status"] == "degraded"
    assert bad_report["payload_complete"] is False
    assert bad_report["duplicate_events"] == 1
    assert bad_report["error_rate"] == pytest.approx(0.5)
    assert bad_report["raw_payload_integrity_ok"] is False
    assert bad_report["details"]["missing_events"] == 1
    assert {"source_partial_error", "source_incomplete", "source_duplicate_events", "raw_payload_integrity_error"} <= {
        b["code"] for b in bad_report["badges"]
    }

    old = (now - timedelta(hours=2)).isoformat()
    stale = calibration_audit.assess_colombia_raw_quality(
        {"id": 3, "created_at": old, "data": {**bad, "props": [], "markets": [], "errors": {}}},
        raw_record={"id": 3, "captured_at": old, "source": "fetch_all_colombia", "payload_sha256": "bad", "payload_json": "{}"},
        now=now,
    )
    assert stale["fresh"] is False and stale["status"] == "stale"
    assert "source_stale" in {b["code"] for b in stale["badges"]}


def test_schedule_quality_detects_missing_time_duplicates_provider_errors_and_reasons():
    now = datetime.now(timezone.utc)
    duplicate_time = (now + timedelta(hours=2)).isoformat()
    snapshot = {
        "id": 4,
        "created_at": now.isoformat(),
        "data": {
            "events": {
                "E1": {
                    "schedule_verification": {"status": "unconfirmed", "error": "timeout"},
                },
                "E2": {
                    "start_time": duplicate_time,
                    "home_abbr": "BOS", "away_abbr": "LAL",
                    "schedule_verification": {
                        "status": "stale", "difference_minutes": 5.0,
                        "tolerance_minutes": 20.0,
                        "provider_start_time": duplicate_time,
                        "nba_start_time": duplicate_time,
                    },
                },
                "E3": {
                    "start_time": duplicate_time,
                    "home_abbr": "BOS", "away_abbr": "LAL",
                    "schedule_verification": {
                        "status": "confirmed", "difference_minutes": 0.0,
                        "tolerance_minutes": 20.0,
                    },
                },
            },
            "schedule_errors": ["provider scoreboard failed"],
        },
    }
    report = calibration_audit.assess_schedule_quality(snapshot, now=now)
    assert report["status"] == "stale"
    assert report["events_without_time"] == 1
    assert report["duplicate_events"] == 1
    assert report["details"]["errors"] == 2
    assert report["details"]["discrepancies"][0]["provider_selected"] == "provider_event"
    assert report["details"]["discrepancies"][0]["selection_reason"] == "unconfirmed_preserve_provider_time"
    reasons = report["details"]["selection_reasons"]
    assert "stale_cache_preserve_provider_time" in reasons
    assert "unconfirmed_preserve_provider_time" in reasons
    codes = {b["code"] for b in report["badges"]}
    assert {"schedule_stale", "schedule_unconfirmed", "schedule_events_without_time", "schedule_duplicate_events", "schedule_provider_error"} <= codes


def _future_pick(match_key, **changes):
    start = (datetime.now(timezone.utc) + timedelta(hours=3)).isoformat()
    pick = dict(
        kind="prop", player="Test Player", match_key=match_key, market_code="player_points",
        side="over", line=20.5, bookmaker="BetPlay", odds=1.9, start_time=start,
        model_probability=0.65, market_probability=0.52, push_probability=0.0,
        est_prob_pct=65, market_prob_pct=52, stats_prob_pct=60,
        needs_review=False, market_style="two_way", bettable=True, signal_status="BETTABLE",
    )
    pick.update(changes)
    return pick


def test_snapshots_quality_detects_missing_refs_and_protects_seed_and_referenced(tmp_path):
    db = Database(str(tmp_path / "snapshot-quality.sqlite"))
    now = datetime.now(timezone.utc)
    db.start_trial_once(now)
    baseline_id = db.save_snapshot("baseline_seed", {"kind": "baseline_seed"})
    rebaseline_id = db.save_snapshot("rebaseline_seed", {"kind": "rebaseline_seed"})
    referenced_id = db.save_snapshot("colombia_raw", {"events": {}})
    db.record_predictions(
        {"tier_a": [_future_pick("BOS_vs_LAL_2099-01-01")], "tier_b": [], "tier_c": []},
        data_snapshot_id=referenced_id, model_fingerprint="fp-test",
    )
    unreferenced_id = db.save_snapshot("picks", {"unused": True})
    old_stamp = (now - timedelta(days=90)).isoformat()
    with db._transaction() as conn:
        conn.execute("UPDATE snapshots SET created_at=? WHERE id=?", (old_stamp, referenced_id))
        conn.execute("UPDATE snapshots SET created_at=? WHERE id=?", (old_stamp, unreferenced_id))

    # Triggers impiden borrar snapshots semilla o referenciados y actualizar semillas.
    for protected_id in (baseline_id, rebaseline_id, referenced_id):
        with pytest.raises(sqlite3.IntegrityError):
            with db._transaction() as conn:
                conn.execute("DELETE FROM snapshots WHERE id=?", (protected_id,))
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("UPDATE snapshots SET payload_json='{}' WHERE id=?", (baseline_id,))

    report = calibration_audit.assess_snapshots_quality(db, now=now)
    # La predicción diagnóstica creada por record_predictions sin los 8 roles de
    # prediction_lineage es ahora un fallo real (Fase 15); el aviso de snapshots
    # antiguos sin protección sigue presente como warning.
    assert report["status"] == "error"
    assert "diagnostic_lineage_incomplete" in {b["code"] for b in report["badges"]}
    assert report["delete_guard_present"] is True and report["update_guard_present"] is True
    assert report["protected_seed_count"] >= 3
    assert report["protected_referenced_count"] >= 1
    assert referenced_id in report["details"]["old_protected_ids"]
    assert unreferenced_id in report["details"]["old_unprotected_ids"]
    assert not report["details"]["protected_in_prune_plan"]
    codes = {b["code"]: b for b in report["badges"]}
    assert "snapshots_too_old" in codes and codes["snapshots_too_old"]["level"] == "warning"
    assert "snapshots_protected_retained" in codes and codes["snapshots_protected_retained"]["level"] == "info"

    with db._transaction() as conn:
        db._prune_snapshots(conn, now)
    conn = db._connect()
    try:
        remaining = {int(row["id"]) for row in conn.execute("SELECT id FROM snapshots")}
    finally:
        conn.close()
    assert unreferenced_id not in remaining
    assert {baseline_id, rebaseline_id, referenced_id} <= remaining

    # Predicciones/historico sin snapshot y referencias rotas se diagnostican.
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, data_snapshot_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "no-snap", "2026-11-01T10:00:00+00:00", "2026-11-01T23:00:00+00:00",
                config.VERSION, "fp", "none-1", "BOS_vs_LAL_2026-11-01", "p",
                "player_points", "over", 20.5, "BetPlay", 1.9, 0.6, 0.5, 0.0, 1,
                json.dumps({"market_style": "two_way"}), None,
            ),
        )
        conn.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, data_snapshot_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                "broken-snap", "2026-11-01T10:00:00+00:00", "2026-11-01T23:00:00+00:00",
                config.VERSION, "fp", "none-2", "BOS_vs_LAL_2026-11-01", "p2",
                "player_points", "over", 20.5, "BetPlay", 1.9, 0.6, 0.5, 0.0, 1,
                json.dumps({"market_style": "two_way"}), 999999,
            ),
        )
        conn.execute("UPDATE trial_run SET data_snapshot_id=NULL WHERE id=1")
    broken_report = calibration_audit.assess_snapshots_quality(db, now=now)
    assert broken_report["status"] == "error"
    broken_codes = {b["code"] for b in broken_report["badges"]}
    assert {"predictions_without_snapshot", "snapshots_broken_reference", "experiments_without_snapshot"} <= broken_codes
    assert broken_report["predictions_without_snapshot"] == 1
    assert broken_report["experiments_without_snapshot"] == 1
    assert broken_report["details"]["broken_references"]


def test_freshness_diagnostics_stale_for_every_source(tmp_path):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(hours=12)).isoformat()
    future = (now + timedelta(hours=2)).isoformat()
    colombia_stale = calibration_audit.assess_colombia_raw_quality(
        {"id": 1, "created_at": old, "data": {
            "events": {"M": {"start_time": future, "home_abbr": "BOS", "away_abbr": "LAL"}},
            "props": [], "markets": [], "book_counts": {"BetPlay": 1}, "errors": {},
        }},
        raw_record={"id": 1, "captured_at": old, "source": "x", "payload_sha256": "bad", "payload_json": "{}"},
        now=now,
    )
    assert colombia_stale["fresh"] is False and colombia_stale["status"] == "stale"
    injuries_stale = calibration_audit.assess_injuries_quality(
        {"id": 2, "created_at": old, "data": {"fetched_at": old, "by_player": {}, "by_team": {}}},
        now=now,
    )
    assert injuries_stale["fresh"] is False and injuries_stale["status"] == "stale"
    availability_stale = calibration_audit.assess_availability_quality(
        {"id": 2, "created_at": old, "data": {
            "official_report_at": old,
            "by_event": {"M": {"teams": {"BOS": "submitted", "LAL": "submitted"}}},
        }},
        events={"M": {"home_abbr": "BOS", "away_abbr": "LAL"}},
        now=now,
    )
    assert availability_stale["fresh"] is False and availability_stale["status"] == "stale"
    schedule_stale = calibration_audit.assess_schedule_quality(
        {"id": 1, "created_at": old, "data": {"events": {
            "M": {"start_time": future, "schedule_verification": {"status": "confirmed", "difference_minutes": 0.0}}
        }}},
        now=now,
    )
    assert schedule_stale["fresh"] is False and schedule_stale["status"] == "stale"

    db = Database(str(tmp_path / "snapshots-stale.sqlite"))
    snapshot_id = db.save_snapshot("picks", {"x": 1})
    very_old = (now - timedelta(days=90)).isoformat()
    with db._transaction() as conn:
        conn.execute("UPDATE snapshots SET created_at=? WHERE id=?", (very_old, snapshot_id))
    snapshots_stale = calibration_audit.assess_snapshots_quality(db, now=now)
    assert snapshots_stale["fresh"] is False and snapshots_stale["status"] == "stale"
    for report in (colombia_stale, injuries_stale, availability_stale, schedule_stale, snapshots_stale):
        _assert_badge_schema(report["badges"])


def test_badge_schema_and_all_levels_across_sources(tmp_path):
    now = datetime.now(timezone.utc)
    old = (now - timedelta(days=90)).isoformat()
    future = (now + timedelta(hours=2)).isoformat()
    badges = []

    missing = calibration_audit.assess_colombia_raw_quality(None, now=now)
    badges.extend(missing["badges"])
    assert any(b["level"] == "critical" for b in missing["badges"])

    broad_error = calibration_audit.assess_availability_quality(
        {"created_at": now.isoformat(), "data": {"availability_error": "down"}},
        events={"M": {"home_abbr": "BOS", "away_abbr": "LAL"}}, now=now,
    )
    badges.extend(broad_error["badges"])
    assert any(b["level"] == "error" for b in broad_error["badges"])

    stale = calibration_audit.assess_injuries_quality(
        {"created_at": old, "data": {"fetched_at": old, "by_player": {}, "by_team": {}}}, now=now,
    )
    badges.extend(stale["badges"])
    assert any(b["level"] == "warning" for b in stale["badges"])

    db = Database(str(tmp_path / "badges-all.sqlite"))
    ref_id = db.save_snapshot("colombia_raw", {"events": {}})
    db.record_predictions(
        {"tier_a": [_future_pick("BOS_vs_LAL_2099-01-01")], "tier_b": [], "tier_c": []},
        data_snapshot_id=ref_id, model_fingerprint="fp",
    )
    with db._transaction() as conn:
        conn.execute("UPDATE snapshots SET created_at=? WHERE id=?", (old, ref_id))
    snapshots = calibration_audit.assess_snapshots_quality(db, now=now)
    badges.extend(snapshots["badges"])
    assert any(b["level"] == "info" for b in snapshots["badges"])

    conflict = calibration_audit.assess_schedule_quality(
        {"created_at": now.isoformat(), "data": {"events": {
            "M": {"start_time": future, "schedule_conflict": True,
                  "schedule_verification": {
                      "status": "conflict", "difference_minutes": 40.0,
                      "tolerance_minutes": 20.0,
                  }},
        }}},
        now=now,
    )
    badges.extend(conflict["badges"])
    _assert_badge_schema(badges)
    assert {"info", "warning", "error", "critical"} <= {b["level"] for b in badges}

    report = db.get_data_quality_report(now=now)
    _assert_badge_schema(report["badges"])
    assert report["badges"] == report["diagnostics"]


def test_calibration_and_data_quality_endpoints(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient
    from api import server

    db = Database(str(tmp_path / "diagnostics-api.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    with TestClient(
        server.app,
        headers={"X-API-Token": "test-token", "Host": "127.0.0.1"},
    ) as client:
        calibration = client.get("/api/analytics/calibration-audit")
        quality = client.get("/api/analytics/data-quality")
        diagnostics = client.get("/api/analytics/diagnostics")
    assert calibration.status_code == 200
    assert calibration.json()["n_resolved"] == 0
    assert quality.status_code == 200
    assert "sources" in quality.json()
    assert diagnostics.status_code == 200
    assert {"calibration", "data_quality"} <= set(diagnostics.json())
