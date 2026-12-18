"""Fase 0: metricas doradas sobre datasets sinteticos fijos.

Cualquier cambio que altere estos numeros debe ser intencional y auditado.
Valores capturados el 2026-12-15 con el baseline congelado
(model_fingerprint=36b4b8f41d04d07d622cbc5155af6eef9cee8c96036b702c3c3ab24c7ffae8b6).

Actualizacion Fase 7 (correccion P0 de referencia temporal del backtest):
la referencia climatologica paso de `mean(ys_arr)` de toda la muestra
(incluidos val/test) a una climatologia expansiva point-in-time que solo usa
fechas estrictamente anteriores (0.5 en la primera fecha). El modelo y sus
predicciones no cambiaron: brier_score=0.2441 y log_loss=0.6821 siguen
identicos. Solo cambio la referencia, por lo que brier_skill_pct aumento de
forma aritmetica; esto NO es una mejora predictiva.

Valores anteriores -> nuevos:
- baseline_brier:      0.2497 -> 0.2739
- baseline_log_loss:   0.6926 -> 0.7421
- brier_skill_pct:     2.23   -> 10.85
"""
from datetime import datetime, timezone

import pytest

from models import backtest
from models.validation import evaluate_predictions

PLAYER_A = {
    "player": "Alpha Wing",
    "min_season": 34.0,
    "gp": 12,
    "season": {
        "player_points": 24.0,
        "player_rebounds": 6.0,
        "player_assists": 5.0,
        "player_threes": 2.5,
        "player_pra": 35.0,
    },
    "game_logs": {
        "player_points": [22, 25, 19, 28, 24, 30, 21, 26, 23, 27, 20, 29],
        "player_rebounds": [5, 7, 6, 8, 4, 9, 6, 5, 7, 8, 5, 6],
        "player_assists": [4, 6, 5, 7, 3, 8, 5, 4, 6, 7, 5, 6],
        "player_threes": [2, 3, 1, 4, 2, 3, 2, 3, 1, 4, 2, 3],
        "player_pra": [31, 38, 30, 43, 31, 47, 32, 35, 36, 42, 30, 41],
    },
    "minutes_logs": [34, 36, 33, 37, 34, 38, 32, 35, 34, 37, 33, 36],
    "volume_logs": {"fg3a": [5, 7, 4, 8, 5, 7, 5, 6, 4, 8, 5, 7]},
}
PLAYER_B = {
    "player": "Beta Big",
    "min_season": 30.0,
    "gp": 12,
    "season": {
        "player_points": 16.0,
        "player_rebounds": 10.0,
        "player_assists": 3.0,
        "player_threes": 1.0,
        "player_pra": 29.0,
    },
    "game_logs": {
        "player_points": [14, 18, 12, 20, 16, 15, 19, 13, 17, 16, 21, 15],
        "player_rebounds": [9, 11, 8, 12, 10, 13, 9, 11, 10, 12, 8, 10],
        "player_assists": [2, 4, 3, 3, 2, 4, 3, 2, 3, 4, 2, 3],
        "player_threes": [1, 2, 0, 2, 1, 1, 2, 1, 0, 2, 1, 1],
        "player_pra": [25, 33, 23, 35, 28, 32, 31, 26, 30, 32, 31, 28],
    },
    "minutes_logs": [30, 32, 28, 33, 30, 31, 34, 29, 32, 31, 35, 30],
    "volume_logs": {"fg3a": [2, 4, 1, 4, 2, 2, 3, 2, 1, 4, 2, 2]},
}


def _golden_rows():
    base = [
        ("WON", 0.62, 0.54, 1.90),
        ("LOST", 0.58, 0.52, 1.85),
        ("WON", 0.71, 0.60, 1.75),
        ("WON", 0.55, 0.50, 2.00),
        ("LOST", 0.66, 0.57, 1.80),
        ("WON", 0.59, 0.51, 1.95),
        ("LOST", 0.63, 0.56, 1.88),
        ("WON", 0.68, 0.58, 1.78),
    ]
    rows = []
    for day in range(1, 5):
        outcomes = base[day - 1:] + base[:day - 1]
        if day % 2 == 0:
            outcomes = [(("LOST" if r == "WON" else "WON"), pm, pk, odds) for r, pm, pk, odds in outcomes]
        for j, (result, pm, pk, odds) in enumerate(outcomes):
            i = (day - 1) * len(base) + j
            rows.append(dict(
                id=f"golden-{i:02d}",
                outcome_key=f"golden-outcome-{i}",
                match_key=f"AAA_vs_BBB_2026-11-{day + 10:02d}",
                issued_at=f"2026-11-{day + 9:02d}T12:00:00+00:00",
                start_time=f"2026-11-{day + 10:02d}T23:00:00+00:00",
                p_model=pm,
                p_market=pk,
                odds=odds,
                result=result,
            ))
    return rows


def test_golden_walk_forward_backtest_metrics():
    res = backtest.run_walk_forward_backtest({"alpha wing": PLAYER_A, "beta big": PLAYER_B})
    assert res["n_predictions"] == 60
    assert res["players_evaluated"] == 2
    assert res["brier_score"] == 0.2441
    assert res["baseline_brier"] == 0.2739
    assert res["brier_skill_pct"] == 10.85
    assert res["log_loss"] == 0.6821
    assert res["baseline_log_loss"] == 0.7421
    assert res["baseline_policy"]["name"] == "expanding_point_in_time_climatology"
    assert res["baseline_policy"]["uses_only_strictly_prior_dates"] is True
    assert res["baseline_policy"]["test_used_for_reference_or_selection"] is False
    expected_markets = {
        "player_assists": (12, 0.2146, 0.6208, 0.73, 45.2, 50.0),
        "player_points": (12, 0.2556, 0.7044, 2.8, 48.3, 50.0),
        "player_pra": (12, 0.2483, 0.6897, 3.01, 49.7, 66.7),
        "player_rebounds": (12, 0.2475, 0.6883, 1.11, 46.1, 33.3),
        "player_threes": (12, 0.2547, 0.7071, 0.7, 33.3, 41.7),
    }
    assert set(res["by_market"]) == set(expected_markets)
    for market, (n, brier, log_loss, mae, pred_pct, hit_pct) in expected_markets.items():
        row = res["by_market"][market]
        assert (row["n"], row["brier"], row["log_loss"], row["mae"],
                row["pred_mean_pct"], row["actual_hit_pct"]) == (n, brier, log_loss, mae, pred_pct, hit_pct)
    bins = [(b["bin"], b["n"], b["pred_pct"], b["actual_pct"], b["gap_pp"]) for b in res["calibration_bins"]]
    assert bins == [
        ("0–30%", 6, 26.8, 33.3, 6.5),
        ("30–45%", 18, 40.9, 55.6, 14.7),
        ("45–55%", 32, 48.5, 43.8, -4.8),
        ("55–70%", 4, 55.6, 75.0, 19.4),
        ("70–100%", 0, 0.0, 0.0, 0.0),
    ]


def test_golden_prospective_validation_metrics():
    res = evaluate_predictions(_golden_rows(), now=datetime(2026, 12, 1, tzinfo=timezone.utc))
    assert res["n"] == 32
    assert res["issued_unique"] == 32
    assert res["matured"] == 32
    assert res["resolved"] == 32
    assert res["match_days"] == 4
    assert res["coverage_pct"] == pytest.approx(100.0)
    assert res["brier_model"] == pytest.approx(0.26880000000000004, abs=1e-12)
    assert res["brier_market"] == pytest.approx(0.253375, abs=1e-12)
    assert res["log_loss_model"] == pytest.approx(0.7330935872445883, abs=1e-12)
    assert res["log_loss_market"] == pytest.approx(0.6999894692642614, abs=1e-12)
    assert res["ece_model"] == pytest.approx(0.12749999999999995, abs=1e-12)
    assert res["ece_market"] == pytest.approx(0.04749999999999999, abs=1e-12)
    assert res["brier_gain_ci95"] == pytest.approx([-0.040425000000000016, 0.009575000000000002], abs=1e-12)
    assert res["flat_unit_roi_pct"] == pytest.approx(-6.812499999999999, abs=1e-12)
    assert res["passed"] is False
    assert res["voids"] == 0 and res["excluded"] == 0
