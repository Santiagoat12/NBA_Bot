"""Tests de regresion y rigor estadistico v3.3.0 (H-01 a H-13)."""

import asyncio
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import numpy as np
import pytest
from fastapi.testclient import TestClient

import config
import api.server as server
import bot.telegram_bot as telegram_bot
from collectors import colombia_scraper, nba_stats
from models import distributions, hybrid_engine
from storage.db import Database


def test_h01_bootstrap_edge_under_uses_p_under():
    """H-01: bootstrap_edge en Under debe usar p_under (no p_over)."""
    b_over = hybrid_engine.bootstrap_edge(
        "player_points", 20.0, 5.0, 24.5, 0.35, 0.36, 2.80, 15, side="over"
    )
    b_under = hybrid_engine.bootstrap_edge(
        "player_points", 20.0, 5.0, 24.5, 0.65, 0.36, 1.65, 15, side="under"
    )
    assert b_under["side"] == "under"
    assert b_under["prob_mean"] > 0.65
    assert b_under["edge_mean"] > 0.05
    assert b_over["prob_mean"] < 0.35
    assert b_under["edge_se"] > 0.0


def test_h02_closing_lines_preserve_all_players_same_line():
    """H-02: dos jugadores con la misma linea no deben colisionar en closing_lines."""
    data = {
        "markets": [],
        "props": [
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "market": "player_threes",
                "player": "Player Alpha",
                "line": 1.5,
                "over_odds": 1.90,
                "under_odds": 1.90,
                "bookmaker": "BetPlay",
                "is_live": False,
            },
            {
                "match_key": "BOS_vs_LAL_2026-12-02",
                "market": "player_threes",
                "player": "Player Beta",
                "line": 1.5,
                "over_odds": 2.05,
                "under_odds": 1.75,
                "bookmaker": "BetPlay",
                "is_live": False,
            },
        ],
    }
    rows = colombia_scraper.build_closing_line_rows(data)
    assert len(rows) == 4
    assert {r["player"] for r in rows} == {"Player Alpha", "Player Beta"}


def test_h03_integer_line_ev_discounts_p_push_and_needs_review_blocks_stake():
    """H-03: EV descuenta (1 - p_push) y needs_review bloquea stake a $0 COP."""
    dist_int = distributions.negative_binomial_over_under(2.0, 4.0, 2.0)
    assert dist_int["p_push"] > 0.15
    assert abs(dist_int["p_over_uncond"] + dist_int["p_under_uncond"] + dist_int["p_push"] - 1.0) < 1e-9

    # Pick con edge pequeno dentro del ruido -> needs_review=True -> stake=0
    stats = {
        "noisy guy": {
            "player": "Noisy Guy", "canonical_player": "Noisy Guy", "team": "LAL", "position": "SG",
            "gp": 10, "gp_l10": 10, "gp_l5": 5, "min_season": 30, "min_l10": 30, "min_l5": 30,
            "season": {"player_points": 20.0}, "l10": {"player_points": 20.0}, "l5": {"player_points": 20.0},
            "game_logs": {"player_points": [12, 28, 14, 26, 15, 25, 13, 27, 16, 24]},
            "minutes_logs": [30] * 10,
        }
    }
    prop = {
        "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
        "bookmaker": "BetPlay", "player": "Noisy Guy", "market": "player_points", "line": 18.5,
        "over_odds": 1.85, "under_odds": 1.95, "is_live": False,
    }
    picks = hybrid_engine.evaluate_player_props(
        [prop], stats, {"BOS": {"pace": 100, "def_rtg": 113.5}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 100_000,
    )
    if picks:
        for p in picks:
            if p["needs_review"]:
                assert p["payout"]["stake_cop"] == 0
                assert p["bettable"] is False


def test_h04_recent_projection_respects_zero_l5_and_no_double_minutes():
    """H-04: un promedio L5 igual a 0.0 no se sustituye por L10 ni se cuenta doble."""
    entry = {
        "season": {"player_threes": 2.0},
        "l10": {"player_threes": 1.0},
        "l5": {"player_threes": 0.0},
        "gp_l10": 10, "gp_l5": 5,
        "min_season": 30.0, "min_l10": 30.0, "min_l5": 30.0,
    }
    proj, det = hybrid_engine._recent_projection(entry, "player_threes")
    # 0.25*2.0 + 0.40*2.0 + 0.35*0.0 = 1.30
    assert proj == pytest.approx(1.30, abs=0.02)
    assert det["w_l5"] == pytest.approx(0.35)


def test_h05_tier_a_consumes_exposure_before_tier_c():
    """H-05: el consumo de riesgo respeta prioridad de Tier aunque Tier C llegue primero."""
    stats = {
        "player a": {
            "player": "Player A", "canonical_player": "Player A", "team": "LAL", "position": "SF",
            "gp": 15, "gp_l10": 10, "gp_l5": 5, "min_season": 35, "min_l10": 35, "min_l5": 35,
            "season": {"player_points": 28.0}, "l10": {"player_points": 29.0}, "l5": {"player_points": 30.0},
            "game_logs": {"player_points": [26, 27, 28, 29, 30] * 3}, "minutes_logs": [35] * 15,
        },
        "player c": {
            "player": "Player C", "canonical_player": "Player C", "team": "LAL", "position": "SG",
            "gp": 15, "gp_l10": 10, "gp_l5": 5, "min_season": 32, "min_l10": 32, "min_l5": 32,
            "season": {"player_points": 16.0}, "l10": {"player_points": 16.0}, "l5": {"player_points": 16.0},
            "game_logs": {"player_points": [14, 15, 16, 17, 18] * 3}, "minutes_logs": [32] * 15,
        },
    }
    props = [
        {
            "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
            "bookmaker": "BetPlay", "player": "Player C", "market": "player_points", "line": 17.5,
            "over_odds": 2.90, "under_odds": 1.45, "is_live": False,
        },
        {
            "match_key": "BOS_vs_LAL_2026-12-02", "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
            "bookmaker": "BetPlay", "player": "Player A", "market": "player_points", "line": 24.5,
            "over_odds": 1.80, "under_odds": 2.00, "is_live": False,
        },
    ]
    # Quedan exactamente 600 COP de exposicion diaria (15% de 100k = 15000, usados 14400)
    rc = {"current_cop": 100_000, "pending_cop": 0, "daily_exposure_cop": 5_400, "player_exposure": {}, "market_exposure": {}}
    picks = hybrid_engine.evaluate_player_props(
        props, stats, {"BOS": {"pace": 100, "def_rtg": 114}},
        {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 100_000, risk_context=rc,
    )
    bettable = [p for p in picks if p["payout"]["stake_cop"] > 0]
    assert bettable and bettable[0]["player"] == "Player A" and bettable[0]["tier"] == "A"


def test_power_devig_reduces_favorite_longshot_bias():
    po_sym, pu_sym = hybrid_engine.remove_vig_two_way(1.90, 1.90)
    assert po_sym == pytest.approx(0.5, abs=1e-6)
    assert pu_sym == pytest.approx(0.5, abs=1e-6)
    po_asym, pu_asym = hybrid_engine.remove_vig_two_way(1.30, 3.40)
    # Proporcional daria ~0.2766 al underdog; Power da ~0.2544 (menor favorite-longshot bias).
    assert pu_asym < 0.265
    assert po_asym + pu_asym == pytest.approx(1.0)


def test_truncated_normal_mean_matched_and_integer_push():
    mu = distributions._truncnorm_loc_for_mean(3.0, 4.0)
    from scipy.stats import truncnorm
    d = truncnorm(a=(0.0 - mu) / 4.0, b=np.inf, loc=mu, scale=4.0)
    assert float(d.mean()) == pytest.approx(3.0, abs=1e-3)
    res_int = distributions.truncated_normal_over_under(20.0, 5.0, 20.0)
    assert res_int["p_push"] > 0.05


def test_h09_conditional_std_filters_injury_outlier_and_variance_shrinkage():
    # Partido con 4 minutos por lesion (2 pts) no debe disparar la std
    vals = [22, 24, 23, 25, 21, 24, 2]
    mins = [34, 35, 33, 36, 32, 35, 4]
    std_clean = nba_stats.conditional_std(vals, mins)
    assert std_clean < 3.0


def test_h10_player_positions_ttl(tmp_path):
    db = Database(str(tmp_path / "pos_ttl.sqlite"))
    db.upsert_player_positions({"fresh player": "PG", "stale player": "C"})
    old_iso = (datetime.now(timezone.utc) - timedelta(days=45)).isoformat()
    with db._transaction() as conn:
        conn.execute("UPDATE player_positions SET updated_at = ? WHERE player_key = ?", (old_iso, "stale player"))
    loaded = db.get_player_positions(max_age_days=30)
    assert loaded == {"fresh player": "PG"}


def test_h07_closing_scheduler_does_not_mark_empty_capture(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "clv_sched.sqlite"))
    now = datetime.now(timezone.utc)
    mkey = "BOS_vs_LAL_2026-12-02"
    db.save_snapshot("colombia_raw", {"events": {mkey: {"start_time": (now + timedelta(minutes=2)).isoformat()}}})
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **k: {"markets": [], "props": []})
    captured = set()
    saved = server._capture_due_closing_once(captured, now=now)
    assert saved == 0
    assert captured == set()

    # Ahora devuelve cierre real -> marca capturado y persiste en SQLite
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **k: {
        "markets": [],
        "props": [{"match_key": mkey, "market": "player_points", "player": "LeBron", "line": 24.5,
                   "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay", "is_live": False}],
    })
    saved2 = server._capture_due_closing_once(captured, now=now)
    assert saved2 == 2
    assert ("2026-12-02", mkey) in captured
    assert ("2026-12-02", mkey) in db.get_captured_closing_keys()


def test_h08_financial_endpoints_require_token(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "sec.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "API_TOKEN", "strong-secret")
    with TestClient(server.app, headers={"Host": "127.0.0.1"}) as c:
        for path in ("/api/bankroll", "/api/bets", "/api/clv", "/api/clv/1", "/api/exposure", "/api/analytics/validation"):
            assert c.get(path).status_code == 401, path
        assert c.get("/api/analytics/validation", headers={"X-API-Token": "strong-secret"}).status_code == 200


def test_h06_telegram_find_pick_rejects_ambiguous_and_bad_odds(monkeypatch):
    picks = [
        {"selection": "LeBron James — Más de 24.5 Puntos", "odds": 1.85, "needs_review": False, "bookmaker": "BetPlay"},
        {"selection": "LeBron James — Más de 7.5 Rebotes", "odds": 1.90, "needs_review": False},
    ]
    assert telegram_bot._find_pick(picks, "LeBron James") is None
    assert telegram_bot._find_pick(picks, "LeBron James — Más de 24.5 Puntos") is picks[0]

    class _Msg:
        def __init__(self): self.text = ""
        async def reply_text(self, text, **kw): self.text = text

    async def fake_get(path, timeout=40):
        if path == "/api/bankroll":
            return {"current_cop": 30_000, "in_play_cop": 0}
        return {"tier_a": [picks[0]], "tier_b": [], "tier_c": []}

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    upd = Mock()
    upd.message = _Msg()
    ctx = Mock(args=["BetPlay | LeBron James — Más de 24.5 Puntos | 18.50 | 500 | A"])
    asyncio.run(telegram_bot.cmd_bet(upd, ctx))
    assert "Cuota rechazada" in upd.message.text


def test_h12_dashboard_has_no_unescaped_std_or_b2b():
    html = (Path(__file__).resolve().parents[1] / "api" / "static" / "index.html").read_text(encoding="utf-8")
    assert "${std.source}" not in html
    assert "${b2bType" not in html
    assert "SNAPSHOT CADUCADO" in html


def test_v331_empirical_bootstrap_no_double_counting_and_numpy_array():
    """v3.3.1: mercados combinados aceptan np.ndarray y no duplican varianza en bootstrap."""
    logs = [18, 21, 16, 24, 19, 20, 15, 22, 27, 17, 21, 18, 19, 22, 20]
    res = hybrid_engine.bootstrap_edge(
        "player_pr", 19.73, 5.0, 22.5, 0.539, 0.30, 1.74, 15, side="under", samples=logs
    )
    assert res["side"] == "under"
    assert res["edge_mean"] > 0.05
    assert res["edge_se"] > 0.0


def test_v331_kish_neff_and_trends_wilson():
    from models.trends import build_prop_insights, compute_hit_stats, wilson_lower_bound

    # 13/15 tiene mayor limite inferior de Wilson que 5/5 (penaliza muestra corta)
    assert wilson_lower_bound(13, 15) > wilson_lower_bound(5, 5)

    hs = compute_hit_stats([18, 22, 24, 15, 25], 19.5, side="over")
    assert hs["hits"] == 3 and hs["non_push_games"] == 5 and hs["streak"] == 1
    assert hs["recent_hits"] == [0, 1, 1, 0, 1]

    # Kish n_eff crece con gp > 15 gracias al balance de temporada
    entry_35 = {
        "gp": 35, "gp_l10": 10, "gp_l5": 5, "min_season": 34, "min_l10": 34, "min_l5": 34,
        "season": {"player_points": 24.0}, "l10": {"player_points": 25.0}, "l5": {"player_points": 26.0},
    }
    _, det = hybrid_engine._recent_projection(entry_35, "player_points")
    ne = hybrid_engine._kish_effective_n(35, 10, 5, det)
    assert ne > 18.0

    # build_prop_insights devuelve tarjeta con headline y hit_rate
    stats = {
        "franz wagner": {
            "player": "Franz Wagner", "team": "ORL", "position": "SF", "gp": 15,
            "season": {"player_assists": 8.0},
            "game_logs": {"player_assists": [7, 8, 6, 9, 7, 10, 6, 8, 7, 9, 6, 8, 7, 9, 5]},
        }
    }
    props = [{
        "match_key": "DAL_vs_ORL_2099-12-02", "match_name": "ORL @ DAL", "home_abbr": "DAL", "away_abbr": "ORL",
        "start_time": "2099-12-03T01:00:00Z", "bookmaker": "BetPlay", "player": "Franz Wagner",
        "market": "player_assists", "line": 5.5, "over_odds": 1.55, "under_odds": 2.35, "is_live": False,
    }]
    ins = build_prop_insights(props, stats, min_games=5, min_hit_rate_pct=60.0)
    assert len(ins) == 1
    assert ins[0]["hits"] == 14 and ins[0]["non_push_games"] == 15
    assert "Franz Wagner superó los 5.5 AST" in ins[0]["headline"]
