"""Fase 1 (P0): cierre formal del experimento y validacion temporal."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

import config
from models.trial_policy import apply_trial_policy
from models.validation import evaluate_predictions
from storage.db import Database
from utils.model_identity import model_fingerprint

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def _insert_prediction(db, ident, issued, start, actual, *, match_key_suffix,
                       experiment_id="auto"):
    match_key = f"BOS_vs_LAL_{match_key_suffix}"
    if experiment_id == "auto":
        conn = db._connect()
        try:
            trial = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
        finally:
            conn.close()
        experiment_id = None
        if trial and trial["experiment_id"]:
            started = datetime.fromisoformat(trial["started_at"])
            ends = datetime.fromisoformat(trial["ends_at"])
            closed = datetime.fromisoformat(trial["closed_at"]) if trial["closed_at"] else None
            if (
                (trial["status"] or "open") == "open"
                and started <= issued <= ends
                and (closed is None or issued <= closed)
            ):
                experiment_id = trial["experiment_id"]
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, experiment_id)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                ident, issued.isoformat(), start.isoformat(), config.VERSION,
                model_fingerprint(), f"outcome-{ident}", match_key, "test player",
                "player_points", "over", 20.5, "BetPlay", 1.9, 0.65, 0.52, 0.0,
                1, json.dumps({"market_style": "two_way"}), experiment_id,
            ),
        )
        conn.execute(
            """INSERT INTO prediction_results
               (prediction_id, actual_value, result, settled_at, source)
               VALUES (?, ?, ?, ?, 'NBA')""",
            (ident, actual, "WON" if actual > 20.5 else "LOST", start.isoformat()),
        )


def test_schema_migration_from_legacy_trial_preserves_row_without_inventing_identity(tmp_path):
    import pytest as _pytest

    db_path = tmp_path / "legacy.sqlite"
    started = NOW.isoformat()
    ends = (NOW + timedelta(days=14)).isoformat()
    conn = sqlite3.connect(str(db_path))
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

    db = Database(str(db_path))
    status = db.trial_status(NOW)
    assert status["started_at"] == started
    assert status["ends_at"] == ends
    assert status["fingerprint"] == "legacy-fingerprint"
    assert status["policy"] == "legacy-policy"
    assert status["status"] == "open"
    assert status["closed_at"] is None
    assert status["identity_status"] == "legacy_unidentified"
    assert status["legacy_unidentified"] is True
    assert status["experiment_id"] is None
    assert status["data_snapshot_id"] is None
    assert status["state"] == "blocked"

    # La fila legacy nunca recibe experiment_id/seed ficticios ni se reabre.
    with _pytest.raises(ValueError, match="Trial legacy sin identidad suficiente"):
        db.start_trial_once(NOW + timedelta(days=3))
    conn = sqlite3.connect(str(db_path))
    try:
        row = conn.execute(
            "SELECT experiment_id, data_snapshot_id, status, closed_at FROM trial_run WHERE id=1"
        ).fetchone()
        assert row[0] is None and row[1] is None and row[2] == "open" and row[3] is None
        assert conn.execute(
            "SELECT COUNT(*) FROM snapshots WHERE kind IN ('experiment_seed','preflight_report')"
        ).fetchone()[0] == 0
    finally:
        conn.close()

    # Cierre legacy explícito y auditable: conserva valores originales y crea archivo inmutable.
    closed_at = NOW + timedelta(hours=2)
    closed = db.close_legacy_trial("trial legacy sin identidad suficiente", now=closed_at)
    assert closed["state"] == "closed" and closed["closed"] is True
    assert closed["legacy_closed"] is True and closed["legacy_unidentified"] is True
    assert closed["experiment_id"] is None and closed["data_snapshot_id"] is None
    assert closed["closed_at"] == closed_at.isoformat()
    assert closed["close_reason"] == "trial legacy sin identidad suficiente"
    assert closed["closed_at"] != started and closed["ends_at"] == ends
    archive = closed["legacy_archive"]
    assert archive["snapshot_kind"] == "legacy_trial_archive"
    assert archive["snapshot_present"] is True
    assert archive["original_row"]["fingerprint"] == "legacy-fingerprint"
    assert archive["original_row"]["policy"] == "legacy-policy"
    assert archive["original_row"]["experiment_id"] is None
    assert archive["original_row"]["data_snapshot_id"] is None
    assert archive["provenance"]["legacy_predictions_attributed_to_new_experiment"] == 0

    # Idempotente: no pisa motivo/fecha originales ni crea nuevos snapshots.
    again = db.close_legacy_trial("otro motivo", now=closed_at + timedelta(hours=1))
    assert again["closed_at"] == closed_at.isoformat()
    assert again["close_reason"] == "trial legacy sin identidad suficiente"
    conn = sqlite3.connect(str(db_path))
    try:
        snapshots = conn.execute(
            "SELECT id, kind FROM snapshots WHERE kind='legacy_trial_archive'"
        ).fetchall()
        assert len(snapshots) == 1
        archive_row = conn.execute(
            "SELECT original_row_json, original_row_sha256, close_reason FROM legacy_trial_archive"
        ).fetchone()
        assert archive_row[0] and archive_row[1] and archive_row[2] == "trial legacy sin identidad suficiente"
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    finally:
        conn.close()

    # Un trial legacy cerrado no se reabre mediante start_trial_once ni close_experiment.
    with _pytest.raises(ValueError, match="Trial legacy sin identidad suficiente"):
        db.start_trial_once(NOW + timedelta(days=4))
    with _pytest.raises(ValueError, match="Experimento inexistente"):
        db.close_experiment("legacy-fingerprint", "no es un experiment id")
    # El archivo legacy y su snapshot son inmutables.
    conn = sqlite3.connect(str(db_path))
    try:
        with _pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE legacy_trial_archive SET close_reason='tampered'")
        with _pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM legacy_trial_archive")
        with _pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE snapshots SET payload_json='{}' WHERE kind='legacy_trial_archive'"
            )
        with _pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM snapshots WHERE kind='legacy_trial_archive'")
        conn.rollback()
    finally:
        conn.close()


def test_start_trial_creates_seed_snapshot_and_restart_does_not_extend(tmp_path):
    db = Database(str(tmp_path / "trial.sqlite"))
    first = db.start_trial_once(NOW)
    assert first["status"] == "open"
    assert first["closed_at"] is None and first["closed"] is False
    assert first["experiment_id"]
    assert first["data_snapshot_id"] is not None
    assert first["prediction_count"] == 0
    conn = sqlite3.connect(db.db_path)
    try:
        snap = conn.execute(
            "SELECT kind, payload_json FROM snapshots WHERE id=?",
            (first["data_snapshot_id"],),
        ).fetchone()
    finally:
        conn.close()
    assert snap is not None and snap[0] == "experiment_seed"
    assert json.loads(snap[1])["model_fingerprint"] == first["model_fingerprint"]

    restarted = Database(db.db_path).start_trial_once(NOW + timedelta(days=4))
    assert restarted["started_at"] == first["started_at"]
    assert restarted["ends_at"] == first["ends_at"]
    assert restarted["experiment_id"] == first["experiment_id"]
    assert restarted["data_snapshot_id"] == first["data_snapshot_id"]
    assert restarted["status"] == "open"

    conn = sqlite3.connect(db.db_path)
    try:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(trial_run)")}
        indexes = {row[1] for row in conn.execute("PRAGMA index_list(trial_run)")}
    finally:
        conn.close()
    assert {"experiment_id", "status", "closed_at", "prediction_count",
            "data_snapshot_id", "model_fingerprint", "fingerprint"} <= columns
    assert {"idx_trial_experiment", "idx_trial_status"} <= indexes


def test_close_experiment_is_idempotent_and_restart_cannot_reopen(tmp_path):
    db = Database(str(tmp_path / "trial.sqlite"))
    first = db.start_trial_once(NOW)
    experiment_id = first["experiment_id"]
    closed_at = NOW + timedelta(days=15)
    closed = db.close_experiment(experiment_id, "ventana de 14 dias completada", now=closed_at)
    assert closed["status"] == "closed" and closed["closed"] is True
    assert closed["closed_at"] == closed_at.isoformat()
    assert closed["close_reason"] == "ventana de 14 dias completada"

    # Idempotente: no mueve closed_at ni pisa el motivo original.
    again = db.close_experiment(experiment_id, "otro motivo", now=closed_at + timedelta(hours=2))
    assert again["status"] == "closed"
    assert again["closed_at"] == closed_at.isoformat()
    assert again["close_reason"] == "ventana de 14 dias completada"

    # Reiniciar/reabrir no extiende ends_at ni reabre el experimento.
    restarted = Database(db.db_path).start_trial_once(NOW + timedelta(days=20))
    assert restarted["status"] == "closed"
    assert restarted["closed_at"] == closed_at.isoformat()
    assert restarted["ends_at"] == first["ends_at"]
    assert restarted["experiment_id"] == experiment_id

    with pytest.raises(ValueError):
        db.close_experiment("experimento-inexistente", "manual")


def test_prediction_issued_after_ends_at_never_alters_metrics(tmp_path):
    db = Database(str(tmp_path / "trial.sqlite"))
    trial = db.start_trial_once(NOW)
    ends = datetime.fromisoformat(trial["ends_at"])

    issued_valid = NOW + timedelta(hours=1)
    start_valid = NOW + timedelta(hours=2)
    _insert_prediction(db, "valid-1", issued_valid, start_valid, 25, match_key_suffix="2026-12-01")
    before = db.get_prediction_validation()
    assert before["n"] == 1
    assert before["brier_model"] == pytest.approx((0.65 - 1.0) ** 2)
    assert before["excluded"] == 0

    issued_late = ends + timedelta(hours=1)
    start_late = ends + timedelta(hours=2)
    _insert_prediction(db, "late-1", issued_late, start_late, 19, match_key_suffix="2026-12-16")
    after = db.get_prediction_validation()
    assert after["n"] == before["n"] == 1
    assert after["brier_model"] == pytest.approx(before["brier_model"])
    assert after["log_loss_model"] == pytest.approx(before["log_loss_model"])
    assert after["issued_unique"] == 1
    assert after["matured"] == 1
    assert after["excluded"] == 1

    # La misma regla se aplica de forma explicita al evaluar con contexto.
    rows = [
        dict(outcome_key="a", match_key="BOS_vs_LAL_2026-12-01",
             issued_at=issued_valid.isoformat(), start_time=start_valid.isoformat(),
             p_model=0.65, p_market=0.52, odds=1.9, result="WON"),
        dict(outcome_key="b", match_key="BOS_vs_LAL_2026-12-16",
             issued_at=issued_late.isoformat(), start_time=start_late.isoformat(),
             p_model=0.65, p_market=0.52, odds=1.9, result="LOST"),
    ]
    experiment = {"status": "open", "started_at": trial["started_at"], "ends_at": trial["ends_at"]}
    filtered = evaluate_predictions(rows, now=datetime(2026, 12, 20, tzinfo=timezone.utc),
                                    experiment=experiment)
    assert filtered["n"] == 1 and filtered["excluded"] == 1
    # Cambio de semántica Fase 7: cerrar impide nuevas emisiones, pero una
    # predicción emitida válidamente dentro de la ventana y resuelta después
    # del cierre sigue siendo evaluable; solo se excluye la predicción tardía.
    closed_exp = {**experiment, "status": "closed"}
    evaluated_closed = evaluate_predictions(rows, now=datetime(2026, 12, 20, tzinfo=timezone.utc),
                                            experiment=closed_exp)
    assert evaluated_closed["n"] == 1
    assert evaluated_closed["brier_model"] == pytest.approx((0.65 - 1.0) ** 2)
    assert evaluated_closed["excluded"] == 1
    assert evaluated_closed["experiment_status"] == "closed"


def test_fingerprint_change_pauses_money_without_closing_trial(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "trial.sqlite"))
    trial = db.start_trial_once(NOW)
    monkeypatch.setattr(config, "K_EDGE", config.K_EDGE + 1)
    status = db.trial_status(NOW + timedelta(hours=1))
    assert status["state"] == "changed"
    assert status["compatible"] is False
    assert status["status"] == "open"
    assert status["closed_at"] is None
    assert status["closed"] is False

    pick = dict(match_key="BOS_vs_LAL_2026-12-02", bettable=True,
                market_style="two_way", payout={"stake_cop": 500})
    analysis = dict(tier_a=[pick], tier_b=[], tier_c=[])
    apply_trial_policy(analysis, status)
    assert pick["bettable"] is False
    assert pick["signal_status"] == "PAPER_SIGNAL"
    assert pick["payout"]["stake_cop"] == 0

    restarted = db.start_trial_once(NOW + timedelta(days=2))
    assert restarted["status"] == "open"
    assert restarted["closed_at"] is None
    assert restarted["ends_at"] == trial["ends_at"]


def test_prediction_count_only_counts_open_window_predictions(tmp_path, monkeypatch):
    import storage.predictions as predictions_module

    db = Database(str(tmp_path / "trial.sqlite"))
    trial = db.start_trial_once(NOW)
    ends = datetime.fromisoformat(trial["ends_at"])

    def analysis_for(start_time):
        pick = dict(
            kind="prop", player="Test Player", match_key="BOS_vs_LAL_2026-12-10",
            market_code="player_points", side="over", line=20.5, bookmaker="BetPlay",
            odds=1.9, start_time=start_time.isoformat(), model_probability=0.65,
            market_probability=0.52, push_probability=0.0, est_prob_pct=65,
            market_prob_pct=52, needs_review=False, market_style="two_way",
        )
        return dict(tier_a=[pick], tier_b=[], tier_c=[])

    # Prediccion dentro de la ventana (issued_at = NOW), start futuro.
    class AtStart(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz else NOW.replace(tzinfo=None)

    monkeypatch.setattr(predictions_module, "datetime", AtStart)
    db.record_predictions(analysis_for(ends - timedelta(hours=1)))
    assert db.trial_status(NOW)["prediction_count"] == 1

    # Cerrar sella el conteo dentro de la ventana (nunca cuenta la post-fin).
    experiment_id = trial["experiment_id"]

    # Prediccion emitida despues de ends_at: se registra pero no cuenta.
    class AfterEnd(datetime):
        @classmethod
        def now(cls, tz=None):
            late = ends + timedelta(hours=1)
            return late if tz else late.replace(tzinfo=None)

    monkeypatch.setattr(predictions_module, "datetime", AfterEnd)
    db.record_predictions(analysis_for(ends + timedelta(hours=2)))
    conn = db._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0] == 2
    finally:
        conn.close()
    assert db.trial_status(NOW)["prediction_count"] == 1
    metrics = db.get_prediction_validation()
    assert metrics["n"] == 0
    assert metrics["excluded"] == 1
    closed = db.close_experiment(experiment_id, "fin de ventana", now=ends)
    assert closed["status"] == "closed"
    assert closed["prediction_count"] == 1
