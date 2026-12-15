"""Tests de regresion y rigor estadistico v4.0.0 (Minutes x Rate, DARKO EWMA, Bayes, Backtest, Alpha Units)."""

import numpy as np
import pytest
from fastapi.testclient import TestClient

import config
import api.server as server
from models import backtest, distributions, hybrid_engine, quant_v4
from storage.db import Database


def test_v400_ewma_weights_recent_games_higher():
    old_low_new_high = [10.0] * 10 + [25.0] * 5
    mean_fast, ne_fast = quant_v4.ewma_weighted_mean(old_low_new_high, half_life=5.0)
    mean_slow, ne_slow = quant_v4.ewma_weighted_mean(old_low_new_high, half_life=25.0)
    assert mean_fast > mean_slow > float(np.mean(old_low_new_high))
    assert ne_slow > ne_fast > 3.0


def test_v400_beta_binomial_threes_regresses_hot_shooting_streak():
    """Un jugador 12/18 en triples (67%) en muestra corta no debe proyectar 67% sino ~40% regresionado."""
    res_hot = distributions.beta_binomial_threes_over_under(
        expected_3pa=6.0, made_3p=12.0, att_3p=18.0, line=2.5
    )
    assert res_hot["family"] == "beta_binomial_3pt"
    # Prior 36/100 + 12/18 = 48/118 = 40.68% (lejos del 66.7% bruto)
    assert 39.0 <= res_hot["shrunk_3p_pct"] <= 42.0
    assert res_hot["p_over"] < 0.58
    assert res_hot["p_over"] + res_hot["p_under"] == pytest.approx(1.0)


def test_v400_gamma_poisson_bayesian_predictive_stable_on_small_n():
    r = distributions.gamma_poisson_over_under(6.0, 6.2, 5.5, n_obs=8)
    assert r["family"] == "gamma_poisson"
    assert 0.03 <= r["p_over"] <= 0.97
    assert r["p_over"] + r["p_under"] == pytest.approx(1.0)


def test_v400_minutes_x_rate_and_tracking_opportunity_signals():
    pstat = {
        "gp": 20, "min_season": 30.0,
        "season": {"player_assists": 6.0, "player_rebounds": 7.0, "player_threes": 2.4},
        "game_logs": {
            "player_assists": [5, 6, 7, 6, 8, 7, 9, 8, 8, 9],
            "player_rebounds": [6, 7, 8, 7, 6, 8, 9, 8, 7, 8],
            "player_threes": [2, 3, 2, 4, 3, 2, 3, 4, 2, 3],
        },
        "minutes_logs": [26, 28, 28, 30, 32, 34, 35, 36, 36, 36],
        "volume_logs": {"fg3a": [5, 6, 6, 7, 7, 8, 8, 9, 8, 9]},
        "shooting": {"fg3a_total": 140.0, "fg3m_total": 52.0, "fg3a_per_min": 0.22},
        "tracking": {"potential_ast": 15.0, "reb_chances": 14.0, "reb_chance_pct": 0.60},
    }
    dec_ast = quant_v4.project_minutes_and_rate(pstat, "player_assists", 6.5)
    assert dec_ast["method"] == "minutes_x_rate"
    assert dec_ast["expected_minutes"] > 31.5
    assert dec_ast["opportunity_signal"]["type"] == "potential_assists"

    dec_3pt = quant_v4.project_minutes_and_rate(pstat, "player_threes", 2.8)
    assert dec_3pt["method"] == "minutes_x_3pa_beta"
    assert dec_3pt["dist_extra"]["expected_3pa"] > 6.5
    assert dec_3pt["opportunity_signal"]["type"] == "3PA_beta_binomial"


def test_v400_opponent_stat_profile_adjusts_by_specific_stat():
    f_high_3s, lbl = quant_v4.compute_opponent_stat_factor(
        "player_threes", {"opp_fg3m": 15.8, "opp_fg3a": 42.0}
    )
    f_low_3s, _ = quant_v4.compute_opponent_stat_factor(
        "player_threes", {"opp_fg3m": 10.5, "opp_fg3a": 30.0}
    )
    assert f_high_3s > 1.03 and f_low_3s < 0.97
    assert "3PA" in lbl


def test_v400_alpha_score_and_units_are_bankroll_independent():
    """El Tier, Alpha Score y las Unidades (u) deben ser identicos con 30k o 30M COP."""
    stats = {
        "star wing": {
            "player": "Star Wing", "canonical_player": "Star Wing", "team": "LAL", "position": "SF",
            "gp": 22, "gp_l10": 10, "gp_l5": 5, "min_season": 34.0, "min_l10": 34.0, "min_l5": 35.0,
            "season": {"player_points": 26.0}, "l10": {"player_points": 27.0}, "l5": {"player_points": 28.0},
            "game_logs": {"player_points": [24, 25, 26, 27, 28, 25, 26, 27, 28, 29, 25, 26, 27, 28, 29]},
            "minutes_logs": [34.0] * 15,
            "game_dates": [f"2026-11-{d:02d}" for d in range(15, 30)],
        }
    }
    props = [{
        "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "LAL @ BOS",
        "home_abbr": "BOS", "away_abbr": "LAL", "bookmaker": "BetPlay",
        "player": "Star Wing", "market": "player_points", "line": 22.5,
        "over_odds": 1.80, "under_odds": 2.00, "is_live": False,
        "start_time": "2099-01-01T01:00:00+00:00",
    }]
    p_small = hybrid_engine.evaluate_player_props(
        props, stats, {"BOS": {"pace": 101.0, "def_rtg": 115.0, "opp_pts": 118.0}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 30_000,
    )
    p_large = hybrid_engine.evaluate_player_props(
        props, stats, {"BOS": {"pace": 101.0, "def_rtg": 115.0, "opp_pts": 118.0}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 30_000_000,
    )
    assert p_small and p_large
    assert p_small[0]["tier"] == p_large[0]["tier"] == "A"
    assert p_small[0]["alpha_score"] == p_large[0]["alpha_score"]
    assert p_small[0]["units"] == p_large[0]["units"]
    assert p_small[0]["units"] > 0.0


def test_v400_walk_forward_backtest_and_endpoint(tmp_path, monkeypatch):
    rng = np.random.default_rng(7)
    pstats = {}
    for i in range(6):
        pts = np.maximum(4, rng.normal(20 + i, 4.5, size=18)).round().tolist()
        rebs = np.maximum(1, rng.poisson(6 + i % 3, size=18)).tolist()
        asts = np.maximum(0, rng.poisson(5, size=18)).tolist()
        threes = np.maximum(0, rng.poisson(2.2, size=18)).tolist()
        pra = [p + r + a for p, r, a in zip(pts, rebs, asts)]
        pstats[f"player {i}"] = {
            "player": f"Player {i}", "min_season": 32.0, "gp": 18,
            "season": {"player_points": float(np.mean(pts)), "player_rebounds": float(np.mean(rebs)),
                       "player_assists": float(np.mean(asts)), "player_threes": float(np.mean(threes)),
                       "player_pra": float(np.mean(pra))},
            "game_logs": {"player_points": pts, "player_rebounds": rebs, "player_assists": asts,
                          "player_threes": threes, "player_pra": pra},
            "minutes_logs": [32.0] * 18,
            "volume_logs": {"fg3a": [6.0] * 18},
        }
    res = backtest.run_walk_forward_backtest(pstats)
    assert res["n_predictions"] > 100
    assert 0.0 < res["brier_score"] < 0.35
    assert 0.0 < res["log_loss"] < 1.2
    assert len(res["calibration_bins"]) == 5

    db = Database(str(tmp_path / "bt.sqlite"))
    db.save_snapshot("player_stats", pstats)
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "API_TOKEN", "bt-token")
    with TestClient(server.app, headers={"Host": "127.0.0.1"}) as c:
        assert c.get("/api/analytics/backtest").status_code == 401
        ok = c.get("/api/analytics/backtest", headers={"X-API-Token": "bt-token"})
        assert ok.status_code == 200
        assert ok.json()["n_predictions"] == res["n_predictions"]
