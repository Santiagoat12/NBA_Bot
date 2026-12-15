"""Regresiones v4.2.4: bajas triviales, protagonismo de secundarios y banca de estrellas."""
from copy import deepcopy
from datetime import datetime, timezone

import pytest

import config
from models import hybrid_engine
from models.funnel import Funnel
from models.rotation import _detect_recent_benched_stars, build_rotation_context
from models.slate_audit import build_slate_coverage

MARKET = "player_points"
MATCH = "DEN_vs_PHI_2099-01-10"
NOW = datetime(2099, 1, 10, 12, tzinfo=timezone.utc)
DATES = [f"2026-11-{d:02d}" for d in range(1, 21)]


def player(name, position="G", minutes=30.0, value=20.0, team="PHI", dates=None, log_minutes=None):
    dates = dates or DATES
    log_minutes = log_minutes or [minutes] * len(dates)
    return dict(
        player=name,
        team=team,
        position=position,
        gp=len(dates),
        gp_l5=5,
        gp_l10=10,
        min_season=minutes,
        min_l10=minutes,
        min_l5=minutes,
        season={MARKET: value},
        l5={MARKET: value},
        l10={MARKET: value},
        game_dates=dates,
        minutes_logs=log_minutes,
        game_logs={MARKET: [value] * len(dates)},
    )


def injuries(records):
    return {"by_team": {"PHI": records}}


def test_trivial_absence_does_not_block_the_team():
    own = player("Target", "G", 34.0, 24.0)
    bench = player("Bench Piece", "F", 2.1, 1.0)
    stats = {"target": own, "bench piece": bench}
    rotation = build_rotation_context(
        own, MARKET, stats,
        injuries([dict(player="Bench Piece", status="OUT", minutes=2.1, updated_at="2099-01-10")]),
        MATCH, 34,
    )
    assert rotation["missing_minutes"] == pytest.approx(2.1)
    assert rotation["hard_uncertain"] is False
    assert rotation["needs_review"] is False
    assert rotation["star_absences"] == []


def test_philadelphia_stars_out_allow_beneficiary_over_but_block_under():
    own = player("Tyrese Maxey", "G", 36.0, 26.0)
    embiid = player("Joel Embiid", "C", 34.0, 24.0)
    george = player("Paul George", "F", 33.0, 20.0)
    stats = {"tyrese maxey": own, "joel embiid": embiid, "paul george": george}
    inj = injuries([
        dict(player="Joel Embiid", status="OUT", minutes=34, updated_at="2099-01-09"),
        dict(player="Paul George", status="OUT", minutes=33, updated_at="2099-01-09"),
    ])
    props = [
        dict(match_key=MATCH, match_name="DEN @ PHI", home_abbr="PHI", away_abbr="DEN",
             player="Tyrese Maxey", market=MARKET, line=24.5, over_odds=1.85, under_odds=1.95,
             bookmaker="BetPlay", start_time="2099-01-10T23:00:00Z"),
        dict(match_key=MATCH, match_name="DEN @ PHI", home_abbr="PHI", away_abbr="DEN",
             player="Tyrese Maxey", market=MARKET, line=32.5, over_odds=1.68, under_odds=2.15,
             bookmaker="BetPlay", start_time="2099-01-10T23:00:00Z"),
    ]
    funnel = Funnel()
    picks = hybrid_engine.evaluate_player_props(
        props, stats, {}, inj, {"b2b_teams": []}, 1_000_000, diagnostics=funnel
    )
    assert picks
    over = next(p for p in picks if p["side"] == "over" and p["line"] == 24.5)
    under = next(p for p in picks if p["side"] == "under" and p["line"] == 32.5)
    assert over["rotation_context"]["role_elevation"] == "high"
    assert over["rotation_context"]["advisory_beneficiary"] is True
    assert over["needs_review"] is False
    assert over["tier"] in ("A", "B")
    assert any("Joel Embiid" in w and "Paul George" in w and "Protagonismo elevado" in w for w in over["warnings"])
    assert under["needs_review"] is True
    assert under["payout"]["stake_cop"] == 0
    assert under["tier"] in ("A", "B", "C")


def test_positional_affinity_and_240_minute_budget():
    target_g = player("Guard One", "G", 30.0, 20.0)
    guard_two = player("Guard Two", "G", 28.0, 18.0)
    guard_three = player("Guard Three", "G", 26.0, 15.0)
    forward = player("Forward One", "F", 28.0, 17.0)
    injured_guard = player("Injured Guard", "G", 30.0, 22.0)
    stats = {
        "guard one": target_g,
        "guard two": guard_two,
        "guard three": guard_three,
        "forward one": forward,
        "injured guard": injured_guard,
    }
    inj = injuries([dict(player="Injured Guard", status="OUT", minutes=30, updated_at="2099-01-09")])
    g_rotation = build_rotation_context(target_g, MARKET, stats, inj, MATCH, 30)
    f_rotation = build_rotation_context(forward, MARKET, stats, inj, MATCH, 28)
    assert g_rotation["added_minutes"] > f_rotation["added_minutes"]
    assert g_rotation["missing_minutes"] >= 12.0
    total_added = sum(
        build_rotation_context(stat, MARKET, stats, inj, MATCH, float(stat["min_season"]))["added_minutes"]
        for stat in (target_g, guard_two, guard_three, forward)
    )
    assert total_added <= g_rotation["missing_minutes"] + 1e-6
    assert total_added <= 240.0


def test_benched_stars_detected_without_future_leakage():
    own = player("Target", "G", 34.0, 24.0)
    rested = player("Joel Embiid", "C", 32.0, 22.0,
                    dates=[f"2026-11-{d:02d}" for d in range(1, 19)])
    limited = player("Paul George", "F", 30.0, 20.0,
                     dates=DATES, log_minutes=[30.0] * 19 + [8.0])
    stats = {"target": own, "joel embiid": rested, "paul george": limited}
    rotation = build_rotation_context(own, MARKET, stats, {"by_team": {}}, MATCH, 34)
    benched = {row["player"] for row in rotation["benched_stars"]}
    assert {"Joel Embiid", "Paul George"} <= benched
    assert "banca" in rotation["advisory_note"]
    assert all(row["game_date"] < "2099-01-10" for row in rotation["benched_stars"])

    # Un partido futuro no debe cambiar la deteccion (sin fuga temporal).
    leaked = deepcopy(stats)
    leaked["joel embiid"]["game_dates"].append("2099-01-11")
    leaked["joel embiid"]["minutes_logs"].append(32.0)
    leaked["joel embiid"]["game_logs"][MARKET].append(22.0)
    assert _detect_recent_benched_stars(
        {key: value for key, value in leaked.items()}, "target", "2099-01-10", set()
    ) == rotation["benched_stars"]


def test_benched_star_alert_reaches_pick_warnings():
    own = player("Target", "G", 34.0, 26.0)
    rested = player("Joel Embiid", "C", 32.0, 22.0,
                    dates=[f"2026-11-{d:02d}" for d in range(1, 19)])
    stats = {"target": own, "joel embiid": rested}
    prop = dict(match_key=MATCH, match_name="DEN @ PHI", home_abbr="PHI", away_abbr="DEN",
                player="Target", market=MARKET, line=22.5, over_odds=1.85, under_odds=1.95,
                bookmaker="BetPlay", start_time="2099-01-10T23:00:00Z")
    picks = hybrid_engine.evaluate_player_props([prop], stats, {}, {"by_team": {}}, {"b2b_teams": []}, 1_000_000)
    assert picks
    over = next(p for p in picks if p["side"] == "over")
    assert any("banca" in w and "Joel Embiid" in w for w in over["warnings"])


def test_benched_detection_tolerates_dnp_and_none_minutes():
    own = player("Target", "G", 34.0, 24.0)
    rested = player("Joel Embiid", "C", 32.0, 22.0,
                    dates=[f"2026-11-{d:02d}" for d in range(1, 19)])
    rested["minutes_logs"] = rested["minutes_logs"][:-1] + [None]
    limited = player("Paul George", "F", 30.0, 20.0, dates=DATES,
                     log_minutes=[30.0] * 19 + ["DNP"])
    stats = {"target": own, "joel embiid": rested, "paul george": limited}
    rotation = build_rotation_context(own, MARKET, stats, {"by_team": {}}, MATCH, 34)
    benched = {row["player"] for row in rotation["benched_stars"]}
    assert {"Joel Embiid", "Paul George"} <= benched


def test_philadelphia_over_executes_with_submitted_official_report():
    own = player("Tyrese Maxey", "G", 36.0, 26.0)
    embiid = player("Joel Embiid", "C", 34.0, 24.0)
    george = player("Paul George", "F", 33.0, 20.0)
    stats = {"tyrese maxey": own, "joel embiid": embiid, "paul george": george}
    inj = dict(
        by_team={"PHI": [
            dict(player="Joel Embiid", status="OUT", minutes=34, updated_at="2099-01-09"),
            dict(player="Paul George", status="OUT", minutes=33, updated_at="2099-01-09"),
        ]},
        fetched_at="2099-01-10T12:00:00+00:00",
        event_availability={"teams": {"PHI": "submitted"}, "report_at": "2099-01-10T11:00:00+00:00"},
    )
    prop = dict(match_key=MATCH, match_name="DEN @ PHI", home_abbr="PHI", away_abbr="DEN",
                player="Tyrese Maxey", market=MARKET, line=24.5, over_odds=1.85, under_odds=1.95,
                bookmaker="BetPlay", start_time="2099-01-10T23:00:00Z")
    picks = hybrid_engine.evaluate_player_props([prop], stats, {}, inj, {"b2b_teams": []}, 1_000_000)
    assert picks
    over = next(p for p in picks if p["side"] == "over")
    assert over["rotation_context"]["advisory_beneficiary"] is True
    assert over["needs_review"] is False


def test_slate_coverage_exposes_advisory_note():
    own = player("Target", "G", 34.0, 26.0)
    rested = player("Joel Embiid", "C", 32.0, 22.0,
                    dates=[f"2026-11-{d:02d}" for d in range(1, 19)])
    rotation_note = "Estrellas en banca en el último juego (Joel Embiid) — revisar rotación"
    pick = dict(kind="prop", match_key=MATCH, needs_review=False, rotation_context=dict(
        needs_review=False, availability_source="ESPN", missing_minutes=0, advisory_note=rotation_note,
        benched_stars=[dict(player="Joel Embiid")]))
    data = dict(events={MATCH: dict(match_name="DEN @ PHI", start_time="2099-01-10T23:00:00Z")}, props=[])
    rows = build_slate_coverage(data, {}, [pick], {})
    assert rows[0]["advisory_note"] == rotation_note
    assert rows[0]["benched_stars"][0]["player"] == "Joel Embiid"


def _unilateral_fixture(logs):
    dates = [f"2026-11-{d:02d}" for d in range(1, len(logs) + 1)]
    stat = dict(player="SGA", team="OKC", position="G", gp=20, gp_l5=5, gp_l10=10,
                min_season=35.0, min_l10=35.0, min_l5=35.0,
                season={MARKET: 30.5}, l10={MARKET: 32.0}, l5={MARKET: 34.0},
                game_dates=dates, minutes_logs=[35.0] * len(dates), game_logs={MARKET: logs})
    prop = dict(match_key="OKC_vs_DEN_2099-01-10", match_name="DEN @ OKC", home_abbr="OKC",
                away_abbr="DEN", player="SGA", market=MARKET, line=29.5, line_label="30+",
                over_odds=1.63, under_odds=None, bookmaker="BetPlay",
                start_time="2099-01-10T23:00:00Z")
    return stat, prop


def test_sga_unilateral_stays_in_review_despite_streak():
    logs = [30, 31, 32, 33, 34, 35, 36, 33, 32, 31, 30, 34, 33, 35, 34, 36, 35, 33, 32, 34]
    stat, prop = _unilateral_fixture(logs)
    picks = hybrid_engine.evaluate_player_props(
        [prop], {"sga": stat}, {}, {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 1_000_000
    )
    assert picks
    pick = picks[0]
    assert pick["tier"] == "C"
    assert pick["needs_review"] is True
    assert pick["payout"]["stake_cop"] == 0


def test_sga_unilateral_without_streak_stays_in_review():
    logs = [22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22, 28, 22]
    stat, prop = _unilateral_fixture(logs)
    prop = dict(prop, line=24.5, line_label="25+", over_odds=2.20)
    stat = dict(stat, season={MARKET: 25.0}, l5={MARKET: 25.0}, l10={MARKET: 25.0})
    picks = hybrid_engine.evaluate_player_props(
        [prop], {"sga": stat}, {}, {"by_team": {}, "by_player": {}}, {"b2b_teams": []}, 1_000_000
    )
    assert picks
    assert picks[0]["needs_review"] is True
    assert picks[0]["payout"]["stake_cop"] == 0


def test_star_absence_cap_allows_more_than_regular_cap():
    assert config.MAX_STAR_ABSENCE_ADJUSTMENT > config.MAX_TOTAL_ADJUSTMENT
    assert config.VERSION == "4.3.0"
