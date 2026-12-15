"""Tests de calibracion, headshots, splits Casa/Visita/H2H y desacoplamiento de bankroll v4.1.0."""

from pathlib import Path
import numpy as np
import pytest

import config
from models import backtest, distributions, hybrid_engine, quant_v4, trends


def test_v410_combined_stabilized_hybrid_and_legacy_contract():
    # Contrato historico sin extra sigue siendo "empirical"
    legacy = distributions.over_under_probability("player_pra", 30.0, 8.0, 29.5, samples=[20, 25, 30, 35, 40])
    assert legacy["family"] == "empirical"

    # Con stabilize_combined=True (usado por motor v4.1 y backtest) devuelve empirical_hybrid mas estable
    hyb = distributions.over_under_probability(
        "player_pra", 30.0, 8.0, 29.5, samples=[20, 25, 30, 35, 40], extra={"stabilize_combined": True}
    )
    assert hyb["family"] == "empirical_hybrid"
    assert hyb["p_over"] + hyb["p_under"] == pytest.approx(1.0)


def test_v410_assists_potential_ast_shrinkage_toward_057():
    pstat = {
        "gp": 20, "min_season": 32.0,
        "season": {"player_assists": 7.5},
        "game_logs": {"player_assists": [6, 7, 8, 7, 9, 8, 7, 8, 7, 8]},
        "minutes_logs": [32.0] * 10,
        "tracking": {"potential_ast": 12.0},  # tasa real 7.5/12 = 62.5% -> shrink hacia 57% = ~60%
    }
    dec = quant_v4.project_minutes_and_rate(pstat, "player_assists", 7.5)
    sig = dec["opportunity_signal"]
    assert sig["type"] == "potential_assists"
    assert 58.0 <= sig["conv_pct"] <= 62.0
    assert dec["dist_extra"]["stabilize_combined"] is True


def test_v410_threshold_under_selection_no_plus_and_no_bankroll_warning_spam():
    """Un Under sobre linea 20+ (line=19.5) muestra 'Menos de 19.5' (no 'Menos de 20+') y sin aviso de <500 COP."""
    stats = {
        "terrence shannon jr": {
            "player": "Terrence Shannon Jr.", "canonical_player": "Terrence Shannon Jr.",
            "player_id": 1630545, "team": "MIN", "position": "SG",
            "gp": 20, "gp_l10": 10, "gp_l5": 5, "min_season": 25.0, "min_l10": 25.0, "min_l5": 25.0,
            "season": {"player_pr": 15.0}, "l10": {"player_pr": 15.0}, "l5": {"player_pr": 15.0},
            "game_logs": {"player_pr": [13, 15, 14, 16, 15, 14, 17, 15, 13, 16, 15, 14, 16, 15, 14]},
            "minutes_logs": [25.0] * 15,
            "game_dates": [f"2026-11-{d:02d}" for d in range(15, 30)],
            "splits": {"home": {"gp": 10, "min": 25.0, "player_pr": 15.8}, "away": {"gp": 10, "min": 25.0, "player_pr": 14.2}},
            "vs_team": {"LAC": {"gp": 2, "min": 24.5, "player_pr": 13.5}},
            "volume_logs": {"fga": [10.0] * 15, "fg3a": [4.0] * 15, "fta": [2.0] * 15},
        }
    }
    props = [{
        "match_key": "LAC_vs_MIN_2026-12-02", "match_name": "MIN @ LAC",
        "home_abbr": "LAC", "away_abbr": "MIN", "bookmaker": "BetPlay",
        "player": "Terrence Shannon Jr.", "market": "player_pr",
        "line": 19.5, "line_label": "20+", "over_odds": 1.95, "under_odds": 1.90,
        "is_live": False, "start_time": "2099-01-01T03:30:00+00:00",
    }]
    picks = hybrid_engine.evaluate_player_props(
        props, stats, {"LAC": {"pace": 99.5, "def_rtg": 113.5}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 30_000,
    )
    assert picks
    p = picks[0]
    assert "Menos de 19.5" in p["selection"]
    assert "Menos de 20+" not in p["selection"]
    assert not any("mín $500" in w for w in p["warnings"])
    assert p["context_splits"]["h2h_opp"] == "LAC"
    assert p["context_splits"]["h2h_avg"] == 13.5
    assert p["context_splits"]["away_avg"] == 14.2


def test_v410_insights_carry_player_id_and_splits():
    stats = {
        "scottie barnes": {
            "player": "Scottie Barnes", "player_id": 1630567, "team": "TOR", "position": "PF", "gp": 15,
            "season": {"player_pra": 39.0},
            "game_logs": {"player_pra": [40, 38, 41, 37, 39, 42, 35, 40, 39, 41, 38, 40, 37, 42, 39]},
            "splits": {"home": {"gp": 7, "player_pra": 40.5}, "away": {"gp": 8, "player_pra": 38.2}},
            "vs_team": {"SAS": {"gp": 1, "player_pra": 41.0}},
        }
    }
    props = [{
        "match_key": "SAS_vs_TOR_2026-12-02", "match_name": "TOR @ SAS",
        "home_abbr": "SAS", "away_abbr": "TOR", "bookmaker": "BetPlay",
        "player": "Scottie Barnes", "market": "player_pra", "line": 36.5,
        "over_odds": 1.83, "under_odds": 1.95, "is_live": False,
    }]
    ins = trends.build_prop_insights(props, stats, min_games=5, min_hit_rate_pct=60.0)
    assert len(ins) == 1
    assert ins[0]["player_id"] == 1630567
    assert ins[0]["h2h_avg"] == 41.0
    assert ins[0]["away_avg"] == 38.2


def test_v410_ui_has_headshots_and_bankroll_simulator():
    html = (Path(__file__).resolve().parents[1] / "api" / "static" / "index.html").read_text(encoding="utf-8")
    assert "cdn.nba.com/headshots/nba/latest/260x190/" in html
    assert "sim-bankroll" in html
    assert "empirical_hybrid" in html
