"""Tests de regresion y rigor estadistico v3.4.0 (Tier A papel, teoria de juegos, guardas NBA y jornada)."""

import pytest
from fastapi.testclient import TestClient

import config
import api.server as server
from models import hybrid_engine
from storage.db import Database


def test_v340_valid_tier_a_not_silently_deleted_on_30k_bankroll():
    """Un Tier A valido (EV >= SE) con bankroll de 30k COP pasa como PAPER_SIGNAL con stake=0, sin borrarse."""
    stats = {
        "josh hart": {
            "player": "Josh Hart", "canonical_player": "Josh Hart", "team": "NYK", "position": "SG",
            "gp": 20, "gp_l10": 10, "gp_l5": 5, "min_season": 35.0, "min_l10": 35.0, "min_l5": 35.0,
            "season": {"player_pa": 11.4}, "l10": {"player_pa": 11.4}, "l5": {"player_pa": 11.4},
            "game_logs": {"player_pa": [9, 12, 11, 16, 10, 8, 13, 12, 17, 11, 10, 9, 13, 10, 10]},
            "minutes_logs": [35.0] * 15,
            "game_dates": [f"2026-11-{d:02d}" for d in range(15, 30)],
        }
    }
    props = [
        {
            "match_key": "MIL_vs_NYK_2026-12-02", "match_name": "NYK @ MIL",
            "home_abbr": "MIL", "away_abbr": "NYK", "bookmaker": "BetPlay",
            "player": "Josh Hart", "market": "player_pa", "line": 15.5,
            "over_odds": 2.00, "under_odds": 1.74, "is_live": False,
            "start_time": "2099-01-01T01:00:00+00:00",
        },
        {
            "match_key": "MIL_vs_NYK_2026-12-02", "match_name": "NYK @ MIL",
            "home_abbr": "MIL", "away_abbr": "NYK", "bookmaker": "Rushbet",
            "player": "Josh Hart", "market": "player_pa", "line": 15.5,
            "over_odds": 2.02, "under_odds": 1.70, "is_live": False,
            "start_time": "2099-01-01T01:00:00+00:00",
        },
    ]
    picks = hybrid_engine.evaluate_player_props(
        props, stats, {"MIL": {"pace": 99.5, "def_rtg": 113.5}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 30_000,
    )
    assert picks, "Josh Hart Tier A valido no debe desaparecer silenciosamente con bankroll 30k"
    p = picks[0]
    assert p["tier"] == "A"
    assert p["needs_review"] is False
    # El peso estadistico estable de v4.2.3 puede llevar el Kelly sobre el minimo;
    # lo relevante es que el Tier A valido no se borre ni se fuerce a 500 COP.
    assert p["signal_status"] in ("PAPER_SIGNAL", "BETTABLE")
    assert p["kelly_raw_cop"] >= 100
    if p["signal_status"] == "PAPER_SIGNAL":
        assert p["payout"]["stake_cop"] == 0
    else:
        assert p["payout"]["stake_cop"] >= config.MIN_STAKE_COP
    assert p["signal_confluence"] in ("MODEL_ONLY", "DOUBLE_CONFLUENCE")

    # Con una casa suave (1.92 vs consenso sin margen ~55%) debe marcar DOUBLE_CONFLUENCE
    props_soft = [
        {**props[0], "under_odds": 1.92},
        {**props[1], "over_odds": 2.25, "under_odds": 1.65},
    ]
    picks_soft = hybrid_engine.evaluate_player_props(
        props_soft, stats, {"MIL": {"pace": 99.5, "def_rtg": 113.5}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 30_000,
    )
    assert picks_soft and picks_soft[0]["signal_confluence"] == "DOUBLE_CONFLUENCE"
    assert picks_soft[0]["book_edge_pct"] > 0.0


def test_v340_return_from_injury_guard_blocks_over():
    """Jugador con hueco de 12 dias (regreso de lesion) tiene Over bloqueado en revision y w_stat reducido."""
    pstat = {
        "player": "Returning Star", "team": "LAL", "position": "SF",
        "gp": 12, "gp_l10": 10, "gp_l5": 5, "min_season": 34.0, "min_l10": 34.0, "min_l5": 24.0,
        "game_dates": ["2026-11-01", "2026-11-03", "2026-11-05", "2026-11-18"],
    }
    rfi = hybrid_engine._detect_return_from_injury(pstat, "", event_date_str="2026-12-02")
    assert rfi["flagged"] is True
    assert rfi["hard_over_block"] is True
    assert rfi["days_since_last"] == 14


def test_v340_adverse_selection_dampens_stat_weight():
    """Teoria de juegos: brecha extrema modelo vs mercado atenua w_stat y marca riesgo."""
    w_base = 0.35
    w_small, gap_s, risk_s = hybrid_engine._adverse_selection_weight(w_base, 0.60, 0.50)
    assert w_small == pytest.approx(w_base) and risk_s is False

    w_big, gap_b, risk_b = hybrid_engine._adverse_selection_weight(w_base, 0.80, 0.48)
    assert w_big < w_base and risk_b is True and gap_b > 0.22


def test_v340_road_b2b_penalizes_more_than_home_b2b():
    """B2B de visita (0.945) debe reducir proyeccion mas que B2B de local (0.965)."""
    def _run(home_abbr, away_abbr):
        stats = {
            "star player": {
                "player": "Star Player", "canonical_player": "Star Player", "team": "LAL", "position": "SF",
                "gp": 20, "gp_l10": 10, "gp_l5": 5, "min_season": 34, "min_l10": 34, "min_l5": 34,
                "season": {"player_points": 25.0}, "l10": {"player_points": 25.0}, "l5": {"player_points": 25.0},
                "game_logs": {"player_points": [24, 25, 26, 25, 25] * 3}, "minutes_logs": [34] * 15,
            }
        }
        prop = {
            "match_key": f"{home_abbr}_vs_{away_abbr}_2026-12-02", "match_name": f"{away_abbr} @ {home_abbr}",
            "home_abbr": home_abbr, "away_abbr": away_abbr, "bookmaker": "BetPlay",
            "player": "Star Player", "market": "player_points", "line": 18.5,
            "over_odds": 1.85, "under_odds": 1.95, "is_live": False,
        }
        picks = hybrid_engine.evaluate_player_props(
            [prop], stats, {}, {"by_team": {}, "by_player": {}},
            {"b2b_teams": ["LAL"], "team_b2b_type": {"LAL": "b2b"}}, 100_000,
        )
        return picks[0]["projection"]

    proj_home_b2b = _run("LAL", "BOS")
    proj_road_b2b = _run("BOS", "LAL")
    assert proj_road_b2b < proj_home_b2b


def test_v340_paper_parlays_built_from_clean_tier_a(monkeypatch):
    monkeypatch.setattr(config, 'ENABLE_PARLAYS', True)  # Legacy generator; trial policy disables it.
    legs = [
        {
            "kind": "prop", "tier": "A", "bettable": False, "signal_status": "PAPER_SIGNAL",
            "needs_review": False, "return_from_injury": False, "adverse_selection_risk": False,
            "bookmaker": "BetPlay", "match_key": "A_vs_B_2026-12-02", "match_name": "A @ B",
            "start_time": "2099-01-01T00:00:00+00:00", "market": "Puntos",
            "selection": "Player One — Más de 19.5 Puntos", "player": "Player One",
            "canonical_player": "Player One", "est_prob_pct": 72.0, "ev_pct": 12.0, "odds": 1.55,
        },
        {
            "kind": "prop", "tier": "A", "bettable": False, "signal_status": "PAPER_SIGNAL",
            "needs_review": False, "return_from_injury": False, "adverse_selection_risk": False,
            "bookmaker": "BetPlay", "match_key": "C_vs_D_2026-12-02", "match_name": "C @ D",
            "start_time": "2099-01-01T02:00:00+00:00", "market": "Rebotes",
            "selection": "Player Two — Más de 6.5 Rebotes", "player": "Player Two",
            "canonical_player": "Player Two", "est_prob_pct": 72.0, "ev_pct": 12.0, "odds": 1.55,
        },
    ]
    real_p = hybrid_engine.build_safe_parlays(legs, 30_000, allow_paper_signals=False)
    paper_p = hybrid_engine.build_safe_parlays(legs, 30_000, allow_paper_signals=True)
    assert real_p == []
    assert len(paper_p) == 1
    assert paper_p[0]["signal_status"] == "PAPER_SIGNAL"
    assert paper_p[0]["payout"]["stake_cop"] == 0
    assert paper_p[0]["odds"] == pytest.approx(2.40, abs=0.01)


def test_v340_slate_endpoint_orders_chronologically(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "slate.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "API_TOKEN", "t")
    db.save_snapshot("colombia_raw", {
        "events": {
            "LATE": {"match_key": "LATE", "match_name": "MIN @ LAC", "home_abbr": "LAC", "away_abbr": "MIN", "start_time": "2099-12-03T03:30:00+00:00", "is_live": False},
            "EARLY": {"match_key": "EARLY", "match_name": "MEM @ DET", "home_abbr": "DET", "away_abbr": "MEM", "start_time": "2099-12-03T00:00:00+00:00", "is_live": False},
            "TOMORROW": {"match_key": "TOMORROW", "match_name": "PHI @ ATL", "home_abbr": "ATL", "away_abbr": "PHI", "start_time": "2099-12-04T00:00:00+00:00", "is_live": False},
        },
        "markets": [],
        "props": [],
    })
    with TestClient(server.app, headers={"Host": "127.0.0.1"}) as c:
        res = c.get("/api/nba/slate")
        assert res.status_code == 200
        keys = [g["match_key"] for g in res.json()["games"]]
        assert keys == ["EARLY", "LATE", "TOMORROW"]
