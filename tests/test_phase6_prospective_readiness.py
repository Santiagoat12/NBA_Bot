"""Fase 6: preparación prospectiva read-only y comparación emparejada M0/M1/M2."""
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import config
from storage.db import Database
from tools.prospective_report import (
    _paired_bootstrap,
    build_prospective_readiness_report,
    render_markdown,
)
from utils.model_identity import model_fingerprint

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
ROOT = Path(__file__).resolve().parents[1]
BASELINE_COPY = ROOT / "data" / "backups" / "baseline-20261216T005559Z.sqlite"


def _result_payload(match_key, source="NBA", final=True):
    return {"match_key": match_key, "final": final, "source": source, "game_id": "1"}


def _add_result_game(conn, match_key, *, source="NBA", final=True, confirmed=1,
                     state="confirmed", corrupt_digest=False):
    payload = _result_payload(match_key, source=source, final=final)
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False)
    digest = hashlib.sha256(raw.encode()).hexdigest()
    if corrupt_digest:
        digest = "0" * 64
    conn.execute(
        """INSERT OR REPLACE INTO result_games
           (match_key, payload_json, digest, first_seen, checked_at, confirmed, state, reason)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        (match_key, raw, digest, NOW.isoformat(), NOW.isoformat(), confirmed, state, "test"),
    )


def _insert_prediction(
    db,
    ident,
    *,
    issued,
    start,
    match_key,
    market="player_points",
    side="over",
    line=20.5,
    p_model=0.65,
    p_market=0.52,
    odds=1.9,
    result=None,
    actual_value=25,
    settled_at=None,
    result_source="NBA",
    confirmed_evidence=True,
    include_result_game=True,
    result_game_source="NBA",
    result_game_final=True,
    corrupt_digest=False,
    snapshot_id="auto",
    fingerprint="auto",
    payload=None,
    outcome_key=None,
    with_result_row=True,
    tier="A",
    experiment_id="auto",
):
    if snapshot_id == "auto" or experiment_id == "auto":
        conn = db._connect()
        try:
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if snapshot_id == "auto":
                snapshot_id = row["data_snapshot_id"] if row else None
            if experiment_id == "auto":
                experiment_id = None
                if row and row["experiment_id"]:
                    started = datetime.fromisoformat(row["started_at"])
                    ends = datetime.fromisoformat(row["ends_at"])
                    closed = datetime.fromisoformat(row["closed_at"]) if row["closed_at"] else None
                    if (
                        (row["status"] or "open") == "open"
                        and started <= issued <= ends
                        and (closed is None or issued <= closed)
                    ):
                        experiment_id = row["experiment_id"]
        finally:
            conn.close()
    if fingerprint == "auto":
        fingerprint = model_fingerprint()
    base_payload = {
        "market_style": "two_way",
        "devig_method": "power",
        "market_vig_pct": 4.5,
        "tier": tier,
        "line": line,
        "model_probability": p_model,
        "market_probability": p_market,
        "projection": 20.01,
        "std": 0.01,
    }
    base_payload.update(payload or {})
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO predictions
               (id, issued_at, start_time, model_version, model_fingerprint, outcome_key,
                match_key, player_key, market, side, line, bookmaker, odds, p_model,
                p_market, p_push, eligible, payload_json, data_snapshot_id, experiment_id)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                ident, issued.isoformat(), start.isoformat(), config.VERSION, fingerprint,
                outcome_key or f"outcome-{ident}", match_key, "test player", market, side,
                line, "BetPlay", odds, p_model, p_market, 0.0, 1,
                json.dumps(base_payload, sort_keys=True, ensure_ascii=False), snapshot_id,
                experiment_id,
            ),
        )
        if result and with_result_row:
            conn.execute(
                """INSERT INTO prediction_results
                   (prediction_id, actual_value, result, settled_at, source)
                   VALUES (?,?,?,?,?)""",
                (ident, actual_value, result, (settled_at or start + timedelta(hours=3)).isoformat(),
                 result_source),
            )
            if include_result_game:
                if confirmed_evidence:
                    _add_result_game(
                        conn, match_key, source=result_game_source, final=result_game_final,
                        corrupt_digest=corrupt_digest,
                    )
                else:
                    conn.execute(
                        """INSERT OR REPLACE INTO result_games
                           (match_key, checked_at, state, reason, confirmed)
                           VALUES (?,?,'pending','sin confirmar',0)""",
                        (match_key, NOW.isoformat()),
                    )


def _report(db_path, **kwargs):
    kwargs.setdefault("now", NOW + timedelta(days=3))
    kwargs.setdefault("bootstrap_samples", 50)
    return build_prospective_readiness_report(db_path, **kwargs)


def test_baseline_copy_report_is_read_only_and_evidence_insufficient():
    if not BASELINE_COPY.exists():
        pytest.skip("copia local privada del baseline no incluida en el repositorio")
    assert BASELINE_COPY.exists()
    before = hashlib.sha256(BASELINE_COPY.read_bytes()).hexdigest()
    report = build_prospective_readiness_report(
        BASELINE_COPY, now=datetime(2026, 12, 16, 1, 0, tzinfo=timezone.utc),
        bootstrap_samples=50,
    )
    after = hashlib.sha256(BASELINE_COPY.read_bytes()).hexdigest()
    assert before == after
    assert report["source"]["read_only"] is True
    assert "?mode=ro" in report["source"]["sqlite_uri"]
    assert report["verdict"] == "evidencia_insuficiente"
    assert report["experiment"]["state"] == "not_started"
    assert report["window_counts"]["predictions_in_database"] == 0
    assert report["window_counts"]["inside_window"] == 0
    assert report["population"]["confirmed_results"] == 0
    assert report["thresholds"]["all_met"] is False
    assert report["comparison"]["paired_n"] == 0
    assert report["comparison"]["metrics_paired"]["M2"]["brier_score"] is None
    assert "no_experiment_started" in report["blocking_conditions"]
    assert "missing_experiment_experiment_id" in report["blocking_conditions"]
    md = render_markdown(report)
    assert "evidencia_insuficiente" in md
    assert "M0/M1/M2 no pueden calcularse" in md


def test_window_exclusion_counts_and_closed_experiment_remains_evaluable(tmp_path):
    db_path = tmp_path / "window.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    ends = datetime.fromisoformat(trial["ends_at"])
    _insert_prediction(
        db, "before", issued=NOW - timedelta(hours=2), start=NOW + timedelta(hours=1),
        match_key="AAA_vs_BBB_2026-11-30", result="WON", settled_at=NOW + timedelta(hours=2),
    )
    _insert_prediction(
        db, "inside", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-01", result="WON", settled_at=NOW + timedelta(hours=3),
    )
    _insert_prediction(
        db, "after", issued=ends + timedelta(hours=1), start=ends + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-16", result="LOST", settled_at=ends + timedelta(hours=3),
    )
    _insert_prediction(
        db, "other-fp", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-02", fingerprint="f" * 64, result="WON",
    )
    report = _report(db_path)
    assert report["experiment"]["state"] == "open"
    assert report["window_counts"]["inside_window"] == 1
    assert report["window_counts"]["excluded_before_window"] == 1
    assert report["window_counts"]["excluded_after_window"] == 1
    assert report["window_counts"]["excluded_fingerprint_mismatch"] == 1
    assert report["population"]["predictions"] == 1
    assert report["population"]["resolved"] == 1
    assert report["r8_audit"]["confirmed_results_won_lost"] == 1

    # Cerrar el experimento no borra ni excluye sus predicciones de la ventana.
    db.close_experiment(trial["experiment_id"], "fin de ventana", now=ends)
    closed = _report(db_path, now=ends + timedelta(days=1))
    assert closed["experiment"]["state"] == "closed"
    assert closed["window_counts"]["inside_window"] == 1
    assert closed["population"]["confirmed_results"] == 1
    assert closed["thresholds"]["results_met"] is False


def test_r8_confirmation_and_lineage_gaps_are_reported(tmp_path):
    db_path = tmp_path / "r8.sqlite"
    db = Database(str(db_path))
    db.start_trial_once(NOW)
    _insert_prediction(
        db, "good", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-01", result="WON", actual_value=25,
        settled_at=NOW + timedelta(hours=4),
    )
    _insert_prediction(
        db, "pending", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-02",
    )
    _insert_prediction(
        db, "unconfirmed", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-03", result="LOST", confirmed_evidence=False,
    )
    _insert_prediction(
        db, "bad-digest", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-04", result="WON", corrupt_digest=True,
    )
    _insert_prediction(
        db, "legacy-gaps", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-05", result="WON", snapshot_id=999999,
        line="bad", payload={"line": 99.0}, result_source="manual",
    )
    _insert_prediction(
        db, "gaps-in-window", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="bad-key", snapshot_id=999999, line="bad", payload={"line": 99.0},
    )
    _insert_prediction(
        db, "missing-fp", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-06", fingerprint="",
    )
    report = _report(db_path)
    pop = report["population"]
    assert pop["predictions"] == 6
    assert report["window_counts"]["excluded_missing_fingerprint"] == 1
    assert pop["resolved"] == 1
    assert pop["pending"] == 2
    assert pop["unconfirmed_result"] == 3  # unconfirmed + bad-digest + manual source
    assert report["r8_audit"]["confirmed_results_won_lost"] == 1
    violation_ids = {v["id"] for v in report["r8_audit"]["violations"]}
    assert {"unconfirmed", "bad-digest", "legacy-gaps"} <= violation_ids
    reasons = {
        v["id"]: set(v["reasons"]) for v in report["r8_audit"]["violations"]
    }
    assert "evidence_digest_mismatch" in reasons["bad-digest"]
    assert "result_source_missing_or_invalid" in reasons["legacy-gaps"]
    # No se infiere un resultado final por tiempo transcurrido.
    lineage = report["lineage_audit"]["missing_counts"]
    assert lineage["snapshot"] == 2
    assert lineage["fingerprint"] == 0  # el sin fingerprint queda excluido de ventana y contado aparte
    assert lineage["original_line"] == 2
    assert lineage["match_identity"] == 1
    assert lineage["confirmed_result"] == 5  # todos menos 'good'
    assert "prediction_results" in report["source"]["tables_present"]


def test_m0_m1_m2_paired_comparison_exclusions_and_metrics(tmp_path):
    db_path = tmp_path / "compare.sqlite"
    db = Database(str(db_path))
    trial = db.start_trial_once(NOW)
    # Dos resultados históricos confirmados antes de la emisión (side=over).
    hist_issued = NOW - timedelta(days=2)
    hist_start = NOW - timedelta(days=1)
    hist_settled = NOW - timedelta(hours=12)
    _insert_prediction(
        db, "hist-win", issued=hist_issued, start=hist_start,
        match_key="AAA_vs_BBB_2026-11-29", result="WON", actual_value=25,
        settled_at=hist_settled,
    )
    _insert_prediction(
        db, "hist-loss", issued=hist_issued, start=hist_start,
        match_key="AAA_vs_BBB_2026-11-30", result="LOST", actual_value=12,
        settled_at=hist_settled,
    )
    # c1/c2 forman la intersección emparejada; usan M1 = (1+1)/(2+2) = 0.5.
    _insert_prediction(
        db, "c1", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-01", result="WON", actual_value=25,
        settled_at=NOW + timedelta(hours=4), p_model=0.7, p_market=0.55, tier="A",
        payload={"p05": 10.0, "p95": 30.0, "projection": 20.01, "std": 0.01},
    )
    _insert_prediction(
        db, "c2", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-02", result="LOST", actual_value=18,
        settled_at=NOW + timedelta(hours=4), p_model=0.4, p_market=0.52,
        payload={"over_odds": 2.0, "under_odds": 2.0}, tier="A",
        # actual_value=18 inside approximation interval 20 +/- 1.645*0.01 => false,
        # so coverage is tested as approximation with actual 20? use 20.01 below.
    )
    # c3 one-sided: M0 no debe inventarse.
    _insert_prediction(
        db, "c3", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-03", result="WON", actual_value=25,
        settled_at=NOW + timedelta(hours=4), p_model=0.6, p_market=0.6,
        payload={"market_style": "one_sided", "devig_method": "unpaired_implied_anchor"},
    )
    # c4 under sin historial previo: M1 no debe inventarse.
    _insert_prediction(
        db, "c4", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        market="player_rebounds", side="under", line=8.5,
        match_key="AAA_vs_BBB_2026-12-04", result="WON", actual_value=5,
        settled_at=NOW + timedelta(hours=4), p_model=0.55, p_market=0.55,
    )
    # c5 sin evidencia de dos lados/vig: M0 excluido.
    _insert_prediction(
        db, "c5", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-05", result="WON", actual_value=25,
        settled_at=NOW + timedelta(hours=4), p_model=0.62, p_market=0.52,
        payload={"devig_method": None, "market_vig_pct": None},
    )
    # c6 resultado sin R8; c7 pendiente; c8 duplicado de outcome_key de c1.
    _insert_prediction(
        db, "c6", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-06", result="WON", confirmed_evidence=False,
    )
    _insert_prediction(
        db, "c7", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-07",
    )
    _insert_prediction(
        db, "c8-dup", issued=NOW + timedelta(hours=2), start=NOW + timedelta(hours=3),
        match_key="AAA_vs_BBB_2026-12-08", result="WON", outcome_key="outcome-c1",
    )
    report = _report(db_path, bootstrap_samples=80, seed=430)
    comp = report["comparison"]
    # 8 predicciones en ventana (incluida la historia queda fuera); 1 duplicado de outcome_key.
    assert report["window_counts"]["inside_window"] == 8
    assert comp["funnel_counts"]["in_window_predictions"] == 8
    assert comp["funnel_counts"]["duplicate_outcome_keys_excluded"] == 1
    assert comp["funnel_counts"]["exclusions"]["unconfirmed_result_r8"] == 1
    assert comp["funnel_counts"]["exclusions"]["pending_or_missing_result"] == 1
    assert comp["funnel_counts"]["base_outcome_eligible_r8"] == 5
    cov = comp["model_coverage"]
    assert cov["M0"]["base_eligible"] == 5 and cov["M0"]["available"] == 3
    assert cov["M0"]["exclusion_reasons"] == {
        "market_one_sided_no_fair_price": 1, "market_no_vig_evidence_missing": 1,
    }
    assert cov["M1"]["available"] == 4 and cov["M1"]["exclusion_reasons"] == {
        "no_prior_confirmed_history": 1,
    }
    assert cov["M2"]["available"] == 5
    # Observaciones: rellena dos rechazos para comprobar funnel.
    with db._transaction() as conn:
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability, calibrated_probability,
                reject_reason, data_snapshot_id, model_fingerprint, payload_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "obs-schedule", (NOW + timedelta(hours=1)).isoformat(),
                "AAA_vs_BBB_2026-12-09", "Obs A", "obs a", "player_points", "over",
                20.5, 20.5, 1.9, "BetPlay", "B", 0.55, 0.52, "schedule_conflict",
                trial["data_snapshot_id"], model_fingerprint(), "{}",
            ),
        )
        conn.execute(
            """INSERT INTO prediction_observations
               (id, issued_at, match_key, player, player_key, market, side, line,
                market_line, odds, bookmaker, tier, raw_probability, calibrated_probability,
                reject_reason, data_snapshot_id, model_fingerprint, payload_json)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                "obs-review", (NOW + timedelta(hours=1)).isoformat(),
                "AAA_vs_BBB_2026-12-10", "Obs B", "obs b", "player_points", "over",
                20.5, 20.5, 1.9, "BetPlay", "B", 0.55, 0.52, "needs_review",
                trial["data_snapshot_id"], model_fingerprint(), "{}",
            ),
        )
    report2 = _report(db_path, bootstrap_samples=80, seed=430)
    paired = report2["comparison"]
    assert paired["paired_n"] == 2
    assert paired["funnel_counts"]["base_outcome_eligible_r8"] == 5
    # M1 promedio histórico = 0.5; M0 c1=.55, c2=.5; M2=.7,.4.
    m0 = paired["metrics_paired"]["M0"]
    m1 = paired["metrics_paired"]["M1"]
    m2 = paired["metrics_paired"]["M2"]
    assert m0["n"] == m1["n"] == m2["n"] == 2
    assert m0["brier_score"] == pytest.approx(((0.55 - 1) ** 2 + (0.5 - 0) ** 2) / 2)
    assert m1["brier_score"] == pytest.approx(0.25)
    assert m2["brier_score"] == pytest.approx(((0.7 - 1) ** 2 + (0.4 - 0) ** 2) / 2)
    assert m2["brier_skill_vs_m0"] > 0 and m1["brier_skill_vs_m0"] < 0
    assert len(m0["calibration_bins"]) == 10
    diff_m2_m0 = paired["paired_loss_differences"]["M2_vs_M0"]
    assert diff_m2_m0["clusters"] == 2
    assert diff_m2_m0["cluster_unit"] == "cluster_match_key"
    assert diff_m2_m0["brier_difference"]["mean"] == pytest.approx(
        m2["brier_score"] - m0["brier_score"]
    )
    assert diff_m2_m0["brier_difference"]["ci95"] is not None
    # Determinismo del bootstrap con semilla fija.
    again = _report(db_path, bootstrap_samples=80, seed=430)
    assert again["comparison"]["paired_loss_differences"] == paired["paired_loss_differences"]
    # Cobertura de intervalos: c1 explícito cubierto; c2 aproximación no cubre 18.
    cov_int = paired["interval_coverage_m2"]
    assert cov_int["explicit"]["n"] == 1 and cov_int["explicit"]["covered"] == 1
    assert cov_int["approximation"]["n"] == 1 and cov_int["approximation"]["covered"] == 0
    assert paired["by_market"]["player_points"]["n_paired"] == 2
    assert paired["by_market"]["player_points"]["sufficient"] is False
    assert paired["by_market"]["player_rebounds"]["n_paired"] == 0
    assert paired["sensitivity"]["paired_vs_m2_available"]["m2_available_n"] == 5
    # Funnel con rechazos/observacionales.
    funnel = report2["funnel"]
    assert funnel["observed_opportunities"]["rejected_or_observational_observations"] == 2
    assert funnel["by_category"] == {"model_review": 1, "schedule_conflict": 1}
    assert funnel["by_reason"][0]["reason"] == "needs_review" or any(
        r["reason"] == "schedule_conflict" for r in funnel["by_reason"]
    )
    assert report2["r7_quality_summary"]["available"] is True
    assert report2["r7_quality_summary"]["overall_status"] in {"ok", "degraded", "missing", "error", "stale", "conflict"}


def test_comparison_is_honest_when_m0_and_m1_cannot_be_computed(tmp_path):
    db_path = tmp_path / "unavailable.sqlite"
    db = Database(str(db_path))
    db.start_trial_once(NOW)
    _insert_prediction(
        db, "only", issued=NOW + timedelta(hours=1), start=NOW + timedelta(hours=2),
        match_key="AAA_vs_BBB_2026-12-01", result="WON",
        payload={"market_style": "one_sided", "devig_method": "unpaired_implied_anchor"},
    )
    report = _report(db_path, bootstrap_samples=50)
    comp = report["comparison"]
    assert comp["funnel_counts"]["base_outcome_eligible_r8"] == 1
    assert comp["paired_n"] == 0
    assert comp["model_coverage"]["M0"]["available"] == 0
    assert comp["model_coverage"]["M1"]["available"] == 0
    assert comp["model_coverage"]["M0"]["exclusion_reasons"] == {"market_one_sided_no_fair_price": 1}
    assert comp["model_coverage"]["M1"]["exclusion_reasons"] == {"no_prior_confirmed_history": 1}
    for model in ("M0", "M1", "M2"):
        assert comp["metrics_paired"][model]["brier_score"] is None
        assert comp["metrics_paired"][model]["n"] == 0
    assert comp["paired_loss_differences"]["M2_vs_M0"]["brier_difference"]["ci95"] is None
    assert "no_paired_m0_m1_m2_observations" in report["blocking_conditions"]
    assert report["verdict"] == "evidencia_insuficiente"


def test_paired_bootstrap_clusters_by_match_and_handles_insufficient_sample():
    rows = [
        {"m2": 0.7, "m0": 0.5, "cluster_match_key": "A_vs_B_2026-12-01"},
        {"m2": 0.4, "m0": 0.6, "cluster_match_key": "A_vs_B_2026-12-01"},
        {"m2": 0.8, "m0": 0.5, "cluster_match_key": "C_vs_D_2026-12-02"},
    ]
    ys = [1.0, 0.0, 1.0]
    res = _paired_bootstrap(
        rows, "m2", "m0", ys, cluster_unit="cluster_match_key",
        n_samples=200, seed=7,
    )
    assert res["n"] == 3 and res["clusters"] == 2
    assert res["brier_difference"]["ci95"] is not None
    res2 = _paired_bootstrap(
        rows, "m2", "m0", ys, cluster_unit="cluster_match_key",
        n_samples=200, seed=7,
    )
    assert res == res2
    same_cluster = [dict(r, cluster_match_key="A_vs_B_2026-12-01") for r in rows[:2]]
    res_one_cluster = _paired_bootstrap(
        same_cluster, "m2", "m0", ys[:2], cluster_unit="cluster_match_key",
        n_samples=200, seed=7,
    )
    assert res_one_cluster["clusters"] == 1
    assert res_one_cluster["brier_difference"]["ci95"] is None
    assert res_one_cluster["brier_difference"]["insufficient_reason"] == "fewer_than_2_clusters"
    empty = _paired_bootstrap([], "m2", "m0", [], cluster_unit="cluster_match_key",
                              n_samples=200, seed=7)
    assert empty["brier_difference"]["insufficient_reason"] == "no_paired_observations"


def test_r7_availability_absent_is_unknown_not_healthy_in_report(tmp_path):
    db_path = tmp_path / "r7.sqlite"
    db = Database(str(db_path))
    db.start_trial_once(NOW)
    # Snapshot colombia_raw vacío: disponibilidad y lesiones no consultadas.
    db.save_snapshot("colombia_raw", {"events": {}, "props": [], "markets": [], "book_counts": {}, "errors": {}})
    report = _report(db_path)
    quality = report["r7_quality_summary"]
    assert quality["available"] is True
    assert "availability" in quality["sources"]
    availability = quality["sources"]["availability"]
    assert availability["availability_status"] != "available"
    assert availability["r7_missing_is_never_healthy"] is True
    assert availability["missing_means_healthy"] is False
    assert quality["r7_availability_unknown_never_healthy"] is True


def test_prospective_readiness_endpoint_is_protected_read_only_and_returns_report(tmp_path, monkeypatch):
    from api import server

    db_path = tmp_path / "api-readiness.sqlite"
    test_db = Database(str(db_path))
    test_db.start_trial_once(datetime.now(timezone.utc) - timedelta(hours=1))
    monkeypatch.setattr(server, "db", test_db)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    before = hashlib.sha256(db_path.read_bytes()).hexdigest()
    with TestClient(server.app, headers={"Host": "localhost"}) as client:
        assert client.get("/api/analytics/prospective-readiness").status_code == 401
        response = client.get(
            "/api/analytics/prospective-readiness",
            headers={"Host": "localhost", "X-API-Token": "test-token"},
        )
        assert response.status_code == 200
        body = response.json()
        assert body["source"]["read_only"] is True
        assert body["experiment"]["state"] == "open"
        assert body["verdict"] == "evidencia_insuficiente"
    after = hashlib.sha256(db_path.read_bytes()).hexdigest()
    assert before == after
