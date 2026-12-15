"""Regresiones v4.2.3: proteccion de Tier A, ventanas de jornada y operacion."""
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import threading

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

import api.server as server
import config
from collectors import availability
from collectors.schedule_consensus import reconcile_schedule, rest_context
from models import hybrid_engine, model_lab
from models.funnel import Funnel
from models.rotation import build_rotation_context
from storage.db import Database

NOW = datetime(2099, 1, 10, 12, tzinfo=timezone.utc)
MARKET = "player_points"


def _stat(logs, dates=None, minutes=None, player="SGA", team="OKC", season=31.0, l5=34.0, l10=32.0):
    dates = dates or [f"2026-11-{d:02d}" for d in range(1, len(logs) + 1)]
    return dict(
        player=player,
        team=team,
        position="G",
        gp=len(dates),
        gp_l10=min(10, len(dates)),
        gp_l5=min(5, len(dates)),
        min_season=35.0,
        min_l10=35.0,
        min_l5=35.0,
        season={MARKET: season},
        l10={MARKET: l10},
        l5={MARKET: l5},
        game_dates=dates,
        minutes_logs=minutes or [35.0] * len(dates),
        game_logs={MARKET: logs},
    )


def _one_sided_prop(line, odds, player="SGA", label="30+", match="OKC_vs_DEN_2099-01-10"):
    return dict(
        match_key=match,
        match_name="DEN @ OKC",
        home_abbr="OKC",
        away_abbr="DEN",
        player=player,
        market=MARKET,
        line=line,
        line_label=label,
        over_odds=odds,
        under_odds=None,
        bookmaker="BetPlay",
        start_time="2099-01-10T23:00:00Z",
    )


def test_one_sided_high_probability_streak_stays_observation():
    # 30+ @ 1.63 con L5 > 34 y racha de 4+ juegos: debe clasificar por sus umbrales.
    logs = [30, 31, 32, 33, 34, 35, 36, 33, 32, 31, 30, 34, 33, 35, 34, 36, 35, 33, 32, 34]
    stats = {"sga": _stat(logs)}
    funnel = Funnel()
    picks = hybrid_engine.evaluate_player_props(
        [_one_sided_prop(29.5, 1.63)],
        stats,
        {},
        {"by_team": {}, "by_player": {}},
        {"b2b_teams": []},
        1_000_000,
        diagnostics=funnel,
    )
    assert picks
    pick = picks[0]
    assert pick["tier"] == "C"
    assert pick["needs_review"] is True
    assert pick["signal_status"] == "REVIEW_BLOCKED"
    assert pick["market_style"] == "one_sided"
    assert pick["devig_method"] == "unpaired_implied_anchor"
    # Margen conservador: nunca usa la implicita cruda del precio unilateral.
    assert pick["market_probability"] == pytest.approx(1 / 1.63)
    assert pick["market_probability"] <= 0.95
    assert pick["expected_minutes"] * pick["rate_per_min"] == pytest.approx(pick["projection"], abs=0.05)
    assert any(c["reason"] == "one_sided" for c in funnel.candidates)


def test_one_sided_without_streak_stays_in_review():
    logs = [22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22]
    stats = {"a": _stat(logs, player="A", season=25.0, l5=25.0, l10=25.0)}
    funnel = Funnel()
    picks = hybrid_engine.evaluate_player_props(
        [_one_sided_prop(24.5, 2.20, player="A", label="25+")],
        stats,
        {},
        {"by_team": {}, "by_player": {}},
        {"b2b_teams": []},
        1_000_000,
        diagnostics=funnel,
    )
    assert picks
    pick = picks[0]
    assert pick["tier"] == "C"
    assert pick["needs_review"] is True
    assert pick["bettable"] is False
    assert pick["payout"]["stake_cop"] == 0
    assert any(c["reason"] == "one_sided" for c in funnel.candidates)


def test_stat_weight_rewards_stable_role_and_caps_at_052(monkeypatch):
    base = hybrid_engine._stat_weight(MARKET, 1, False)
    assert base == pytest.approx(0.25)
    stable = hybrid_engine._stat_weight(MARKET, 1, False, gp=20, minutes_cv=0.10)
    assert stable == pytest.approx(0.25)
    # gp corto, CV alto o regreso de lesion no reciben el bonus.
    assert hybrid_engine._stat_weight(MARKET, 1, False, gp=10, minutes_cv=0.10) == pytest.approx(base)
    assert hybrid_engine._stat_weight(MARKET, 1, False, gp=20, minutes_cv=0.25) == pytest.approx(base)
    assert hybrid_engine._stat_weight(MARKET, 1, False, gp=20, minutes_cv=0.10, return_from_injury=True) == pytest.approx(
        config.LOW_SAMPLE_MAX_STAT_WEIGHT
    )
    monkeypatch.setitem(config.MARKET_STAT_WEIGHTS, MARKET, 0.45)
    assert hybrid_engine._stat_weight(MARKET, 1, False, gp=20, minutes_cv=0.10) == pytest.approx(0.25)


def test_adverse_selection_uses_tolerant_gap_for_verified_over_streak():
    w_base = 0.35
    # gap 0.20: sin racha se atenua; con racha de Over y proyeccion alta, no.
    plain, gap_plain, _ = hybrid_engine._adverse_selection_weight(w_base, 0.68, 0.48)
    assert gap_plain == pytest.approx(0.20)
    assert plain < w_base
    streak, gap_streak, risk = hybrid_engine._adverse_selection_weight(
        w_base, 0.68, 0.48, side="over", over_hits_l5=5, streak=5, proj=25.0, line=20.0
    )
    assert streak == pytest.approx(plain)
    assert gap_streak == pytest.approx(0.20)
    assert risk is False
    # La tolerancia no aplica si la proyeccion no supera la linea con holgura.
    weak_proj, _, _ = hybrid_engine._adverse_selection_weight(
        w_base, 0.68, 0.48, side="over", over_hits_l5=5, streak=5, proj=20.5, line=20.0
    )
    assert weak_proj < w_base


def test_tier_sort_breaks_ties_by_expected_minutes_and_wilson(monkeypatch):
    def pick(player, minutes, wilson, start):
        return dict(
            kind="prop",
            tier="A",
            alpha_valid=True,
            alpha_score=80.0,
            est_prob_pct=65.0,
            ev_pct=5.0,
            ev_shrunk_pct=5.0,
            wilson_lb_pct=wilson,
            expected_minutes=minutes,
            start_time=start,
            match_key=f"G_{player}",
            player=player,
            canonical_player=player,
            signal_status="BETTABLE",
            needs_review=False,
        )

    picks = [
        pick("Small", 24.0, 70.0, "2099-01-10T23:00:00Z"),
        pick("Big", 36.0, 55.0, "2099-01-10T23:00:00Z"),
        pick("Medium", 30.0, 90.0, "2099-01-10T23:00:00Z"),
        pick("Wilson", 30.0, 60.0, "2099-01-10T23:00:00Z"),
    ]
    monkeypatch.setattr(hybrid_engine, "evaluate_player_props", lambda *a, **k: deepcopy(picks))
    monkeypatch.setattr(hybrid_engine, "evaluate_game_markets", lambda *a, **k: [])
    monkeypatch.setattr(hybrid_engine, "build_safe_parlays", lambda *a, **k: [])
    result = hybrid_engine.run_full_analysis({}, {}, {}, {}, {}, 30000)
    order = [p["player"] for p in result["tier_a"]]
    assert order[:2] == ["Big", "Medium"]
    assert order[2:] == ["Wilson", "Small"]


def _schedule_game(hours=5, state="pre", start=None, match="DEN_vs_PHI_2099-01-10"):
    return dict(
        match_key=match,
        start_time=(start or (NOW + timedelta(hours=hours))).isoformat(),
        home_abbr="PHI",
        away_abbr="DEN",
        home_team="PHI",
        away_team="DEN",
        nba_game_id="1",
        game_state=state,
        postponed=False,
        neutral_site=False,
        arena="Test",
        city="Philadelphia",
        source="NBA",
    )


def _reconciled(provider_start, official_game, stale=False, fetched_hours=1):
    key = official_game["match_key"]
    raw = {
        "events": {key: {"start_time": provider_start.isoformat()}},
        "props": [dict(match_key=key)],
        "markets": [dict(match_key=key)],
    }
    official = {"games": [official_game], "fetched_at": (NOW - timedelta(hours=fetched_hours)).isoformat()}
    if stale:
        official["stale"] = True
    return reconcile_schedule(raw, official, NOW)


def test_schedule_tolerance_absorbs_15_minutes_but_blocks_more_than_20():
    official = _schedule_game()
    ok = _reconciled(NOW + timedelta(hours=5, minutes=15), official)
    assert ok["events"][official["match_key"]]["schedule_conflict"] is False
    assert ok["events"][official["match_key"]]["schedule_verification"]["status"] == "confirmed"

    conflict = _reconciled(NOW + timedelta(hours=5, minutes=25), official)
    assert conflict["events"][official["match_key"]]["schedule_conflict"] is True
    assert conflict["events"][official["match_key"]]["schedule_verification"]["status"] == "conflict"
    assert conflict["props"][0]["schedule_conflict"] is True


def test_fresh_stale_schedule_cache_is_a_warning_not_a_slate_blocker():
    official = _schedule_game()
    fresh = _reconciled(NOW + timedelta(hours=5, minutes=15), official, stale=True, fetched_hours=1)
    verification = fresh["events"][official["match_key"]]["schedule_verification"]
    assert verification["status"] == "stale"
    assert fresh["events"][official["match_key"]]["schedule_conflict"] is False
    assert fresh["props"][0]["schedule_conflict"] is False
    assert fresh["markets"][0]["schedule_conflict"] is False

    old = _reconciled(NOW + timedelta(hours=5, minutes=15), official, stale=True, fetched_hours=25)
    assert old["events"][official["match_key"]]["schedule_conflict"] is True
    assert old["props"][0]["schedule_conflict"] is True


def test_rest_context_counts_a_game_that_started_more_than_four_hours_ago():
    prior = _schedule_game(start=NOW - timedelta(hours=5), state="in", match="DEN_vs_PHI_2099-01-09")
    current = _schedule_game(hours=2)
    result = rest_context(current, "PHI", [prior, current], NOW)
    assert result["known"] is True
    assert result["previous_game"] == prior["match_key"]
    assert result["tipoff_gap_hours"] == 7


def test_closing_capture_keeps_pre_tipoff_rows_when_batch_finishes_late(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "clv.sqlite"))
    monkeypatch.setattr(server, "db", database)
    start = NOW + timedelta(minutes=3)
    match = "DEN_vs_PHI_2099-01-10"
    database.save_snapshot("colombia_raw", {"events": {match: {"start_time": start.isoformat()}}})
    data = {
        "markets": [],
        "props": [
            dict(
                match_key=match,
                market=MARKET,
                player="A",
                line=20.5,
                over_odds=1.90,
                under_odds=1.95,
                bookmaker="BetPlay",
                captured_at=(start - timedelta(seconds=10)).isoformat(),
            ),
            dict(
                match_key=match,
                market=MARKET,
                player="A",
                line=20.5,
                over_odds=2.50,
                under_odds=1.70,
                bookmaker="Rushbet",
                captured_at=(start + timedelta(seconds=20)).isoformat(),
            ),
        ],
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda *a, **k: data)
    captured = set()
    saved = server._capture_due_closing_once(captured, now=NOW)
    # Solo las dos cuotas de BetPlay fueron capturadas antes del tip-off.
    assert saved == 2
    assert captured == {("2099-01-10", match)}
    with database._connect() as conn:
        rows = conn.execute(
            "SELECT bookmaker, closing_odds FROM closing_lines WHERE match_key=? ORDER BY bookmaker",
            (match,),
        ).fetchall()
    assert [(r["bookmaker"], r["closing_odds"]) for r in rows] == [("BetPlay", 1.90), ("BetPlay", 1.95)]


def test_api_slate_keeps_per_game_spread_and_total_fallback(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "slate.sqlite"))
    monkeypatch.setattr(server, "db", database)
    upcoming = datetime.now(timezone.utc) + timedelta(hours=3)
    match_a = "DEN_vs_PHI_2099-01-10"
    match_b = "LAL_vs_BOS_2099-01-10"
    events = {
        match_a: dict(match_name="DEN @ PHI", home_abbr="PHI", away_abbr="DEN",
                      start_time=upcoming.isoformat(), game_state="pre"),
        match_b: dict(match_name="LAL @ BOS", home_abbr="BOS", away_abbr="LAL",
                      start_time=(upcoming + timedelta(hours=1)).isoformat(), game_state="pre"),
    }
    markets = [
        # Partido A: sin pareja simetrica exacta -> respaldo fila a fila.
        dict(match_key=match_a, bookmaker="BetPlay", market="spread", home_abbr="PHI",
             away_abbr="DEN", selection="PHI", line=-3.5, odds=1.90),
        dict(match_key=match_a, bookmaker="BetPlay", market="total", selection="Over", line=220.5, odds=1.90),
        # Partido B: pareja principal -5.5 y alternativa -1.5; debe mandar la balanceada.
        dict(match_key=match_b, bookmaker="BetPlay", market="spread", home_abbr="BOS",
             away_abbr="LAL", selection="BOS", line=-5.5, odds=1.90),
        dict(match_key=match_b, bookmaker="BetPlay", market="spread", home_abbr="BOS",
             away_abbr="LAL", selection="LAL", line=5.5, odds=1.90),
        dict(match_key=match_b, bookmaker="BetPlay", market="spread", home_abbr="BOS",
             away_abbr="LAL", selection="BOS", line=-1.5, odds=1.30),
        dict(match_key=match_b, bookmaker="BetPlay", market="spread", home_abbr="BOS",
             away_abbr="LAL", selection="LAL", line=1.5, odds=3.70),
        dict(match_key=match_b, bookmaker="BetPlay", market="total", selection="Over", line=215.5, odds=1.90),
        dict(match_key=match_b, bookmaker="BetPlay", market="total", selection="Under", line=215.5, odds=1.90),
    ]
    database.save_snapshot("colombia_raw", {"events": events, "props": [], "markets": markets})
    payload = server.api_slate(None)
    games = {g["match_key"]: g for g in payload["games"]}
    assert games[match_a]["home_spread"] == pytest.approx(-3.5)
    assert games[match_a]["total_line"] == pytest.approx(220.5)
    assert games[match_b]["home_spread"] == pytest.approx(-5.5)
    assert games[match_b]["total_line"] == pytest.approx(215.5)


def test_rotation_uses_primary_out_empirical_fallback_with_multiple_absences():
    october = [f"2026-10-{d:02d}" for d in range(1, 31)]
    own_dates = [f"2026-11-{d:02d}" for d in range(1, 16)]

    def player(name, dates, value, minutes, team="PHI"):
        return dict(
            player=name,
            team=team,
            min_season=minutes,
            min_l5=minutes,
            gp=len(dates),
            gp_l5=5,
            gp_l10=10,
            season={MARKET: value},
            l5={MARKET: value},
            l10={MARKET: value},
            game_dates=dates,
            minutes_logs=[minutes] * len(dates),
            game_logs={MARKET: [value] * len(dates)},
        )

    own = player("Target", own_dates, 30.0, 35.0)
    # Star One (32 min) falta 11/01-11/05; Star Two (20 min) falta 11/01-11/02.
    one_dates = october + [f"2026-11-{d:02d}" for d in range(6, 16)]
    two_dates = october + [f"2026-11-{d:02d}" for d in range(3, 16)]
    stats = {
        "target": own,
        "star one": player("Star One", one_dates, 30.0, 32.0),
        "star two": player("Star Two", two_dates, 20.0, 20.0),
    }
    injuries = {"by_team": {"PHI": [
        dict(player="Star One", status="OUT", minutes=32, updated_at="2099-01-09"),
        dict(player="Star Two", status="OUT", minutes=20, updated_at="2099-01-09"),
    ]}}
    rotation = build_rotation_context(own, MARKET, stats, injuries, "DEN_vs_PHI_2099-01-10", 35)
    assert rotation["major_change"] is True
    assert rotation["empirical_fallback"] is True
    assert rotation["primary_out"] == "Star One"
    assert rotation["historical_absent_games"] >= 3
    assert rotation["needs_review"] is False


def test_official_pdf_accepts_partial_headers_without_spaces(monkeypatch):
    header = [
        (23, 115, "Game"), (53, 115, "Date"), (119, 115, "Game"), (149, 115, "Time"),
        (200, 115, "MATCHUP"), (264, 115, "Team Name"), (425, 115, "Player Name"),
        (585, 115, "Current Status"), (666, 115, "Reason"),
    ]
    rows = header + [
        (24, 136, "12/02/2026"), (201, 136, "DEN@PHI"), (265, 136, "Philadelphia 76ers"),
        (426, 136, "Brown, Jaylen"), (586, 136, "Out"), (667, 136, "Hamstring"),
    ]

    class Page:
        def extract_text(self, visitor_text):
            for x, y, t in rows:
                visitor_text(t, None, [1, 0, 0, 1, x, y], None, 10)
            return "Injury Report: 12/02/26 06:00 PM"

    class Reader:
        def __init__(self, *a):
            self.pages = [Page()]

    monkeypatch.setattr(availability, "PdfReader", Reader)
    parsed = availability.parse_official_pdf(b"fixture", "NBA")
    by_team = parsed["by_event"]["DEN_vs_PHI_2026-12-02"]["by_team"]["PHI"]
    assert [r["player"] for r in by_team] == ["Jaylen Brown"]
    assert by_team[0]["status"] == "OUT"


def test_perform_refresh_surfaces_official_availability_error(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "refresh.sqlite"))
    monkeypatch.setattr(server, "db", database)
    for kind, data in (
        ("player_stats", {"a": {"game_logs": {MARKET: [1, 2, 3, 4, 5]}}}),
        ("team_metrics", {"PHI": {}}),
        ("player_std", {"a": {}}),
    ):
        database.save_snapshot(kind, data)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: {"events": {}, "props": [], "markets": []})
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"availability_error": "PDF caido"})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *a, **k: {})
    monkeypatch.setattr(availability, "enrich_availability", lambda injuries, *a, **k: injuries)
    monkeypatch.setattr(
        server,
        "run_full_analysis",
        lambda **kwargs: dict(summary={"version": config.VERSION}, tier_a=[], tier_b=[], tier_c=[], parlays=[]),
    )
    result = server.perform_refresh(False)
    assert result["ok"] is True
    assert any("PDF caido" in w for w in result["summary"]["warnings"])


def test_model_lab_reports_current_version_and_drops_truncated_games(monkeypatch):
    captured = []

    def fake_projection(snapshot, stat, fallback):
        captured.append(snapshot)
        return dict(
            base_projection=20.0,
            expected_minutes=30.0,
            rate_per_min=0.6667,
            rate_per_36=24.0,
            method="fake",
            opportunity_signal=None,
            dist_extra={},
        )

    monkeypatch.setattr(model_lab, "project_minutes_and_rate", fake_projection)
    dates = [f"2026-11-{d:02d}" for d in range(1, 17)]
    minutes = [30.0, 31.0, 30.0, 4.0, 30.0, 31.0, 30.0, 30.0, 31.0, 30.0, 30.0, 31.0, 30.0, 30.0, 31.0, 30.0]
    values = [20.0, 21.0, 20.0, 0.0, 20.0, 21.0, 20.0, 20.0, 21.0, 20.0, 20.0, 21.0, 20.0, 20.0, 21.0, 20.0]
    registry = model_lab.train_registry({"a": _stat(values, dates=dates, minutes=minutes, player="A")})
    assert registry["version"] == config.VERSION
    assert captured
    for snapshot in captured:
        assert min(snapshot["minutes_logs"]) >= 0.35 * 30.0
        assert 0.0 not in snapshot["game_logs"][MARKET]


def test_model_lab_retries_refresh_when_busy(tmp_path, monkeypatch):
    database = Database(str(tmp_path / "lab.sqlite"))
    database.save_snapshot("player_stats", {"a": {}})
    calls = {"refresh": 0}

    def fake_refresh(refresh_stats=False):
        calls["refresh"] += 1
        if calls["refresh"] == 1:
            return {"ok": False, "busy": True}
        return {"ok": True}

    monkeypatch.setattr(server, "db", database)
    import api.research_routes as research_routes

    monkeypatch.setattr(research_routes, "train_registry", lambda stats, max_players: {})
    monkeypatch.setattr(research_routes, "fetch_team_history", lambda: [])
    monkeypatch.setattr(research_routes, "train_team_models", lambda games: {})
    app = FastAPI()
    research_routes.register_research_routes(
        app, lambda: database, lambda: None, threading.Lock(), fake_refresh
    )
    with TestClient(app) as client:
        response = client.post("/api/analytics/model-lab/train", json={"max_players": 30})
        assert response.status_code == 202
        job = client.get("/api/analytics/model-lab").json()["job"]
    assert calls["refresh"] == 2
    assert job["stage"] == "done"


def test_telegram_bet_prefers_pick_side_field(monkeypatch):
    import bot.telegram_bot as telegram_bot

    class Msg:
        text = ""

        async def reply_text(self, text, **kwargs):
            self.text = text

    class Update:
        update_id = 1

        def __init__(self):
            self.message = Msg()

    class Context:
        args = ["BetPlay | Jugador Pick | 1.90 | 600 | A"]

    async def fake_get(path, timeout=40):
        if path == "/api/bankroll":
            return {"current_cop": 100000, "in_play_cop": 0}
        return {
            "tier_a": [
                dict(
                    match_name="DEN @ PHI",
                    bookmaker="BetPlay",
                    market="Puntos",
                    selection="Jugador Pick — Más de 20.5 Puntos",
                    odds=1.90,
                    tier="A",
                    needs_review=False,
                    bettable=True,
                    match_key="M",
                    market_code=MARKET,
                    player="Jugador Pick",
                    side="under",
                    line=20.5,
                )
            ]
        }

    posted = {}

    async def fake_post(path, payload, timeout=40):
        posted.update(payload)
        return {"bet_id": 7, "bankroll": {"current_cop": 99400}}

    monkeypatch.setattr(telegram_bot, "_api_get", fake_get)
    monkeypatch.setattr(telegram_bot, "_api_post", fake_post)
    monkeypatch.setattr(telegram_bot, "_find_pick", lambda picks, selection: picks[0])
    import asyncio

    update = Update()
    asyncio.run(telegram_bot.cmd_bet(update, Context()))
    assert posted, update.message.text
    assert posted["side"] == "under"


def test_version_is_423_or_newer():
    parts = tuple(int(p) for p in config.VERSION.split("."))
    assert parts >= (4, 2, 3)
