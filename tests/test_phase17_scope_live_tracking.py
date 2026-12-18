"""Fase 17: alcance Hoy/Mañana Bogota/UTC, rendimiento de adquisicion y
seguimiento live provisional + cierre local R8 idempotente de registros nuevos.

Todas las pruebas usan SQLite temporal/sintetico y proveedores simulados; no
tocan staging, la instalacion historica ni envian apuestas o dinero.
"""
from __future__ import annotations

import copy
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

import config
from storage.db import Database
from utils.analysis_scope import (
    filter_colombia_to_scope,
    normalize_scope_day,
    resolve_analysis_scope,
    scope_match_keys_from_schedule,
    start_in_scope,
)
from utils.teams import make_match_key

BOGOTA = ZoneInfo("America/Bogota")
ET = ZoneInfo("America/New_York")
FIXED_START = "2026-12-18T23:00:00+00:00"  # 18:00 ET / 18:00 Bogota


def _api_client(tmp_path, monkeypatch):
    from api import server

    db = Database(str(tmp_path / "api.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_AUTO_SETTLEMENT", False)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    client = TestClient(server.app, headers={"X-API-Token": "test-token", "Host": "127.0.0.1"})
    return client, db, server


# ---------------------------------------------------------------------------
# Scope resolution and filtering
# ---------------------------------------------------------------------------
def test_scope_midnight_utc_bogota_windows_and_filtering_without_mutation():
    # 2026-12-18 04:30 UTC == 2026-12-17 23:30 America/Bogota.
    now = datetime(2026, 12, 18, 4, 30, tzinfo=timezone.utc)
    today = resolve_analysis_scope("today", now=now)
    tomorrow = resolve_analysis_scope("tomorrow", now=now)
    assert today["target_date"] == "2026-12-17"
    assert today["start_utc"] == "2026-12-17T05:00:00+00:00"
    assert today["end_utc"] == "2026-12-18T05:00:00+00:00"
    assert tomorrow["target_date"] == "2026-12-18"
    assert tomorrow["start_utc"] == today["end_utc"]
    assert tomorrow["end_utc"] == "2026-12-19T05:00:00+00:00"
    assert today["clock"]["local_now"].startswith("2026-12-17T23:30:00")

    # Half-open boundaries: exact start belongs, one second before end belongs;
    # exact end belongs to tomorrow, not today.
    assert start_in_scope("2026-12-17T05:00:00+00:00", today)
    assert start_in_scope("2026-12-18T04:59:59+00:00", today)
    assert not start_in_scope("2026-12-18T05:00:00+00:00", today)
    assert start_in_scope("2026-12-18T05:00:00+00:00", tomorrow)
    assert not start_in_scope("2026-12-17T04:59:59+00:00", today)

    # Crossing local midnight changes "today" and excludes the previous event.
    later = datetime(2026, 12, 18, 5, 0, 1, tzinfo=timezone.utc)  # 00:00:01 Dec 18 Bogota
    new_today = resolve_analysis_scope("today", now=later)
    assert new_today["target_date"] == "2026-12-18"
    assert not start_in_scope("2026-12-18T04:59:59+00:00", new_today)
    assert start_in_scope("2026-12-18T05:00:00+00:00", new_today)

    colombia = {
        "events": {
            "TODAY": {"match_key": "TODAY", "start_time": "2026-12-18T04:00:00+00:00"},
            "FUTURE": {"match_key": "FUTURE", "start_time": "2026-12-19T04:00:00+00:00"},
        },
        "props": [
            {"match_key": "TODAY", "player": "A"},
            {"match_key": "FUTURE", "player": "B"},
            {"match_key": "ORPHAN", "start_time": "2026-12-18T03:00:00+00:00", "player": "C"},
            {"match_key": "ORPHAN", "start_time": "2026-12-19T03:00:00+00:00", "player": "D"},
        ],
        "markets": [
            {"match_key": "TODAY", "market": "moneyline"},
            {"match_key": "FUTURE", "market": "total"},
        ],
        "book_counts": {"BetPlay": 2},
    }
    original = copy.deepcopy(colombia)
    filtered = filter_colombia_to_scope(colombia, today)
    assert colombia == original  # no mutation of provider input
    assert set(filtered["events"]) == {"TODAY"}
    assert [p["player"] for p in filtered["props"]] == ["A", "C"]
    assert [m["match_key"] for m in filtered["markets"]] == ["TODAY"]
    assert filtered["scope_filter"]["events_before"] == 2
    assert filtered["scope_filter"]["events_in_scope"] == 1
    assert filtered["scope_filter"]["props_in_scope"] == 2
    assert filtered["book_counts"] == {"BetPlay": 2}

    assert normalize_scope_day("hoy") == "today"
    assert normalize_scope_day("mañana") == "tomorrow"
    with pytest.raises(ValueError):
        normalize_scope_day("weekend")

    # Calendar helper keeps only scheduled (non-postponed) games in window.
    games = [
        {"match_key": "A", "start_time": "2026-12-18T04:00:00+00:00"},
        {"match_key": "B", "start_time": "2026-12-18T04:00:00+00:00", "postponed": True},
        {"match_key": "C", "start_time": "2026-12-19T04:00:00+00:00"},
    ]
    assert scope_match_keys_from_schedule(games, today) == {"A"}
    assert scope_match_keys_from_schedule(games, tomorrow) == {"C"}


def test_kambi_filters_listing_before_expensive_event_detail_calls(monkeypatch):
    from collectors import colombia_scraper as scraper
    from types import SimpleNamespace

    detail_calls = []

    def ev(ev_id, home, away, start):
        return {
            "id": ev_id, "homeName": home, "awayName": away,
            "start": start, "state": "NOT_STARTED", "name": f"{away} @ {home}",
        }

    listing = [
        ev(101, "Boston Celtics", "Los Angeles Lakers", "2026-12-18T23:00:00Z"),
        ev(202, "Miami Heat", "New York Knicks", "2026-12-20T23:00:00Z"),
        ev(303, "Dallas Mavericks", "Philadelphia 76ers", "2026-12-18T23:00:00Z"),
    ]

    def fake_get(url, **kwargs):
        if "listView" in url:
            return SimpleNamespace(data={"events": [{"event": e, "betOffers": []} for e in listing]})
        detail_calls.append(url)
        ev_id = "101" if "/event/101." in url else ("202" if "/event/202." in url else "303")
        participant = "In Scope Player" if ev_id == "101" else "Out Player"
        return SimpleNamespace(data={"betOffers": [{
            "criterion": {"englishLabel": "Points scored by the player - including overtime"},
            "outcomes": [{"status": "OPEN", "participant": participant, "line": 24500, "odds": 1900, "type": "OT_OVER"}],
        }]})

    monkeypatch.setattr(scraper, "http_get_json", fake_get)
    monkeypatch.setattr(config, "KAMBI_DEBUG_SAMPLE", False)
    inscope_key = make_match_key("BOS", "LAL", "2026-12-18")
    # Filter by match_keys + window: only 101 may trigger betoffer detail.
    res = scraper.fetch_kambi_operator(
        "BetPlay", match_keys={inscope_key},
        scope_start_utc="2026-12-18T05:00:00+00:00",
        scope_end_utc="2026-12-19T05:00:00+00:00",
    )
    assert len(detail_calls) == 1 and "/event/101." in detail_calls[0]
    assert set(res["events"]) == {inscope_key}
    assert res["props"] and all(p["match_key"] == inscope_key for p in res["props"])
    assert all(p["player"] == "In Scope Player" for p in res["props"])

    # Even within the time window, a different match_keys allow-list prevents details.
    detail_calls.clear()
    excluded = scraper.fetch_kambi_operator(
        "BetPlay", match_keys={"NONE_2026-12-18"},
        scope_start_utc="2026-12-18T05:00:00+00:00",
        scope_end_utc="2026-12-19T05:00:00+00:00",
    )
    assert detail_calls == []
    assert excluded["events"] == {} and excluded["props"] == []


# ---------------------------------------------------------------------------
# API scope contract (Hoy/Mañana, mismatch, legacy filtering)
# ---------------------------------------------------------------------------
def test_api_scope_mismatch_requires_explicit_scoped_refresh(tmp_path, monkeypatch):
    client, db, server = _api_client(tmp_path, monkeypatch)
    try:
        today_scope = resolve_analysis_scope("today")
        start_local = datetime.fromisoformat(today_scope["start_utc"]) + timedelta(hours=18)
        mk = make_match_key("BOS", "LAL", start_local.astimezone(ET).date().isoformat())
        db.save_snapshot("analysis_context", {"analysis_scope": today_scope})
        db.save_snapshot("colombia_raw", {
            "events": {mk: {"match_key": mk, "start_time": start_local.isoformat(),
                            "home_abbr": "BOS", "away_abbr": "LAL"}},
            "props": [{"match_key": mk, "player": "Test Player", "market": "player_points",
                       "line": 20.5, "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay",
                       "start_time": start_local.isoformat()}],
            "markets": [],
        })
        db.save_snapshot("picks", {
            "summary": {"version": config.VERSION, "model_fingerprint": server.current_model_fingerprint(db)},
            "tier_a": [{"match_key": mk, "player": "Test Player", "market_code": "player_points",
                        "line": 20.5, "side": "over", "start_time": start_local.isoformat()}],
            "tier_b": [], "tier_c": [], "parlays": [], "paper_parlays": [],
        })

        with client:
            mismatch_picks = client.get("/api/nba/picks?day=tomorrow").json()
            assert mismatch_picks["scope"]["status"] == "mismatch"
            assert mismatch_picks["scope_mismatch"] is True
            assert mismatch_picks["action_required"] == "refresh_scope"
            assert mismatch_picks["tier_a"] == [] and mismatch_picks["tier_b"] == []
            assert "candidate_audit" not in mismatch_picks
            assert "input_rejections" not in mismatch_picks
            assert mismatch_picks["scope"]["snapshot_scope"]["target_date"] == today_scope["target_date"]

            mismatch_slate = client.get("/api/nba/slate?day=tomorrow").json()
            assert mismatch_slate["games"] == [] and mismatch_slate["count"] == 0
            assert mismatch_slate["scope"]["status"] == "mismatch"
            assert mismatch_slate["action_required"] == "refresh_scope"

            mismatch_props = client.get("/api/nba/props?day=tomorrow").json()
            assert mismatch_props["props"] == [] and mismatch_props["scope_mismatch"] is True
            mismatch_ins = client.get("/api/nba/insights?day=tomorrow").json()
            assert mismatch_ins["insights"] == [] and mismatch_ins["events"] == {}
            mismatch_events = client.get("/api/nba/events?day=tomorrow").json()
            assert mismatch_events["events"] == {} and mismatch_events["scope_mismatch"] is True

            today_props = client.get("/api/nba/props?day=today").json()
            assert today_props["scope"]["status"] == "scoped"
            assert [p["player"] for p in today_props["props"]] == ["Test Player"]
            today_slate = client.get("/api/nba/slate?day=today").json()
            assert today_slate["scope"]["status"] == "scoped"
            assert "scope_mismatch" not in today_slate
            # Pre-game API still filters already-started or non-upcoming games;
            # every returned game must belong to today's scope window.
            assert all(start_in_scope(g["start_time"], today_scope) for g in today_slate["games"])
            assert all(g["match_key"] == mk for g in today_slate["games"])
    finally:
        client.close()


def test_legacy_snapshot_without_scope_is_filtered_by_requested_bogota_day(tmp_path, monkeypatch):
    client, db, _server = _api_client(tmp_path, monkeypatch)
    try:
        tomorrow_scope = resolve_analysis_scope("tomorrow")
        day_after_scope = resolve_analysis_scope("tomorrow", now=datetime.now(timezone.utc) + timedelta(days=1))
        t_tomorrow = datetime.fromisoformat(tomorrow_scope["start_utc"]) + timedelta(hours=18)
        t_out = datetime.fromisoformat(day_after_scope["start_utc"]) + timedelta(hours=18)
        mk_in = make_match_key("BOS", "LAL", t_tomorrow.astimezone(ET).date().isoformat())
        mk_out = make_match_key("MIA", "NYK", t_out.astimezone(ET).date().isoformat())
        assert mk_in != mk_out
        db.save_snapshot("colombia_raw", {
            "events": {
                mk_in: {"match_key": mk_in, "start_time": t_tomorrow.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL"},
                mk_out: {"match_key": mk_out, "start_time": t_out.isoformat(), "home_abbr": "MIA", "away_abbr": "NYK"},
            },
            "props": [
                {"match_key": mk_in, "player": "In Player", "market": "player_points", "line": 20.5,
                 "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay", "start_time": t_tomorrow.isoformat()},
                {"match_key": mk_out, "player": "Out Player", "market": "player_points", "line": 20.5,
                 "over_odds": 1.9, "under_odds": 1.9, "bookmaker": "BetPlay", "start_time": t_out.isoformat()},
            ],
            "markets": [],
        })
        with client:
            props = client.get("/api/nba/props?day=tomorrow").json()
            assert props["scope"]["status"] == "filtered_legacy_snapshot"
            assert [p["player"] for p in props["props"]] == ["In Player"]
            events = client.get("/api/nba/events?day=tomorrow").json()
            assert set(events["events"]) == {mk_in}
            slate = client.get("/api/nba/slate?day=tomorrow").json()
            assert slate["scope"]["status"] == "filtered_legacy_snapshot"
            assert [g["match_key"] for g in slate["games"]] == [mk_in]
            assert slate["date_range"]["distinct_dates"] == [t_tomorrow.astimezone(BOGOTA).date().isoformat()]
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Refresh scope, manifest/replay, no-events skip
# ---------------------------------------------------------------------------
def _seed_fresh_stats(db, now, players):
    from collectors.nba_stats import build_player_std_snapshot

    stats = {}
    for key, entry in players.items():
        stats[key] = {
            "player": entry["player"], "canonical_player": entry["player"],
            "team": entry["team"], "player_id": entry["player_id"],
            "min_season": 32.0, "gp": 12,
            "minutes_logs": [32, 33, 31, 34, 32, 33, 31, 35, 32, 34, 33, 32],
            "game_logs": {
                "player_points": [20, 21, 22, 23, 24, 25, 20, 21, 22, 23, 24, 25],
                "player_rebounds": [5, 6, 5, 7, 6, 5, 6, 5, 6, 5, 6, 5],
                "player_assists": [4, 5, 4, 5, 4, 5, 4, 5, 4, 5, 4, 5],
                "player_threes": [2, 2, 1, 3, 2, 2, 1, 3, 2, 2, 1, 3],
                "player_pra": [29, 32, 31, 35, 34, 35, 30, 31, 32, 33, 34, 35],
            },
            "season": {"player_points": 22.0, "player_rebounds": 5.5, "player_assists": 4.5,
                       "player_threes": 2.0, "player_pra": 32.0},
            "volume_logs": {"fg3a": [5, 6, 4, 7, 5, 6, 5, 6, 4, 7, 5, 6]},
        }
    team_metrics = {"BOS": {"pace": 100.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "def_rtg": 110.0},
                    "PHI": {"pace": 99.0, "def_rtg": 109.0}, "DAL": {"pace": 102.0, "def_rtg": 112.0}}
    std = build_player_std_snapshot(copy.deepcopy(stats), {k: "G" for k in stats})
    with db._transaction() as conn:
        for kind, payload in (("player_stats", stats), ("team_metrics", team_metrics), ("player_std", std)):
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), kind, json.dumps(payload)),
            )
    return stats, team_metrics


def _patch_refresh_dependencies(monkeypatch, now, raw, schedule_games):
    from api import server
    from collectors import schedule_consensus
    import collectors.availability as avail_mod

    events = raw["events"]
    enemy = {}
    for mk, ev in events.items():
        enemy[mk] = {
            "teams": {ev["home_abbr"]: "submitted", ev["away_abbr"]: "submitted"},
            "by_team": {ev["home_abbr"]: [], ev["away_abbr"]: []},
        }

    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db, now=None: {"games": copy.deepcopy(schedule_games)})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events_in: {
        **(injuries or {}), "official_report_at": now.isoformat(), "by_event": enemy,
    })
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *a, **k: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(server, "fetch_player_baselines", lambda: (_ for _ in ()).throw(AssertionError("cache fresco, no descargar stats")))
    monkeypatch.setattr(server, "fetch_team_advanced_metrics", lambda: (_ for _ in ()).throw(AssertionError("cache fresco, no descargar team metrics")))
    monkeypatch.setattr(server, "fetch_player_positions", lambda *a, **k: {})


def _two_day_refresh_fixture(now):
    start_in = now + timedelta(hours=2)
    start_out = now + timedelta(days=2, hours=2)
    mk_in = make_match_key("BOS", "LAL", start_in.astimezone(ET).date().isoformat())
    mk_out = make_match_key("PHI", "DAL", start_out.astimezone(ET).date().isoformat())
    base = {
        "home_abbr": "BOS", "away_abbr": "LAL", "player": "Test Player",
        "canonical_player": "Test Player", "market": "player_points", "line": 20.5,
        "line_label": "20.5", "over_odds": 1.9, "under_odds": 1.95, "bookmaker": "BetPlay",
        "captured_at": now.isoformat(), "start_time": start_in.isoformat(), "is_live": False,
        "source_format": "over_under", "period": "full_game_including_overtime",
        "overtime_included": True, "rules_signature": "player_points|kambi_full_game_including_overtime",
    }
    raw = {
        "events": {
            mk_in: {"match_key": mk_in, "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
                    "home_team": "Boston Celtics", "away_team": "Los Angeles Lakers",
                    "start_time": start_in.isoformat(), "game_state": "pre", "is_live": False},
            mk_out: {"match_key": mk_out, "match_name": "DAL @ PHI", "home_abbr": "PHI", "away_abbr": "DAL",
                     "home_team": "Philadelphia 76ers", "away_team": "Dallas Mavericks",
                     "start_time": start_out.isoformat(), "game_state": "pre", "is_live": False},
        },
        "props": [
            {**base, "match_key": mk_in},
            {**base, "match_key": mk_out, "home_abbr": "PHI", "away_abbr": "DAL",
             "player": "Other Player", "canonical_player": "Other Player", "line": 18.5,
             "line_label": "18.5", "start_time": start_out.isoformat(),
             "rules_signature": "player_points|kambi_full_game_including_overtime"},
        ],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    players = {
        "test player": {"player": "Test Player", "team": "BOS", "player_id": "101"},
        "other player": {"player": "Other Player", "team": "DAL", "player_id": "202"},
    }
    return mk_in, mk_out, start_in, start_out, raw, players


def test_refresh_scope_limits_provider_inference_manifest_and_replays(tmp_path, monkeypatch):
    from api import server
    from tools.replay_analysis import replay_run

    now = datetime.now(timezone.utc)
    mk_in, mk_out, start_in, start_out, raw, players = _two_day_refresh_fixture(now)
    scope_day = "today" if start_in.astimezone(BOGOTA).date() == now.astimezone(BOGOTA).date() else "tomorrow"
    expected_scope = resolve_analysis_scope(scope_day, now=now)
    assert start_in.astimezone(BOGOTA).date().isoformat() == expected_scope["target_date"]
    assert start_out.astimezone(BOGOTA).date().isoformat() not in (
        expected_scope["target_date"],
        resolve_analysis_scope("tomorrow", now=now)["target_date"],
    )

    db_path = tmp_path / "scope-refresh.sqlite"
    db = Database(str(db_path))
    monkeypatch.setattr(server, "db", db)
    _seed_fresh_stats(db, now, players)
    schedule_games = [
        {"match_key": mk_in, "start_time": start_in.isoformat(), "home_abbr": "BOS", "away_abbr": "LAL"},
        {"match_key": mk_out, "start_time": start_out.isoformat(), "home_abbr": "PHI", "away_abbr": "DAL"},
    ]
    _patch_refresh_dependencies(monkeypatch, now, raw, schedule_games)
    calls = []

    def fake_fetch_all_colombia(*args, **kwargs):
        calls.append(copy.deepcopy(kwargs))
        return copy.deepcopy(raw)

    monkeypatch.setattr(server, "fetch_all_colombia", fake_fetch_all_colombia)
    refresh = server.perform_refresh(False, scope_day=scope_day)
    assert refresh["ok"] is True
    assert len(calls) == 1
    assert calls[0]["match_keys"] == {mk_in}
    assert calls[0]["scope_start_utc"] == expected_scope["start_utc"]
    assert calls[0]["scope_end_utc"] == expected_scope["end_utc"]
    assert refresh["analysis_scope"]["target_date"] == expected_scope["target_date"]
    assert refresh["acquisition"].get("skipped") is False

    # Stored inputs and inference only contain the requested Bogota day.
    conn = db._connect()
    try:
        ci = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='colombia_input' ORDER BY id DESC LIMIT 1"
        ).fetchone()["payload_json"])
        ctx = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='analysis_context' ORDER BY id DESC LIMIT 1"
        ).fetchone()["payload_json"])
        manifest_row = conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='analysis_run_manifest' ORDER BY id DESC LIMIT 1"
        ).fetchone()
        manifest = json.loads(manifest_row["payload_json"])
    finally:
        conn.close()
    assert set(ci["events"]) == {mk_in}
    assert [p["match_key"] for p in ci["props"]] == [mk_in]
    assert ci["scope_filter"]["events_before"] == 2 and ci["scope_filter"]["events_in_scope"] == 1
    assert ctx["analysis_scope"]["target_date"] == expected_scope["target_date"]
    assert manifest["analysis_scope"]["target_date"] == expected_scope["target_date"]
    assert manifest["analysis_scope"]["start_utc"] == expected_scope["start_utc"]
    assert manifest["analysis_scope"]["end_utc"] == expected_scope["end_utc"]
    picks_snap = db.get_snapshot(refresh["picks_snapshot_id"])
    assert picks_snap["data"]["summary"]["analysis_scope"]["target_date"] == expected_scope["target_date"]
    assert picks_snap["data"]["summary"].get("events_count", 0) <= 1

    replayed = replay_run(db_path, manifest_snapshot_id=refresh["analysis_run_manifest_snapshot_id"])
    assert replayed["status"] == "reproducible" and replayed["reproducible"] is True, json.dumps({
        "reasons": replayed.get("reasons"),
        "missing_inputs": replayed.get("missing_inputs"),
        "diff_counts": (replayed.get("comparison") or {}).get("difference_counts"),
    }, ensure_ascii=False, default=str)[:2500]
    assert replayed["run"]["analysis_scope"]["target_date"] == expected_scope["target_date"]
    assert replayed["comparison"]["total_differences"] == 0


def test_refresh_without_events_in_scope_skips_provider_and_runs_empty_input(tmp_path, monkeypatch):
    from api import server

    now = datetime.now(timezone.utc)
    mk_in, mk_out, start_in, start_out, raw, players = _two_day_refresh_fixture(now)
    # Choose the day that does NOT contain mk_in: only mk_out is scheduled.
    scope_day = "tomorrow" if start_in.astimezone(BOGOTA).date() == now.astimezone(BOGOTA).date() else "today"
    scope = resolve_analysis_scope(scope_day, now=now)
    assert start_in.astimezone(BOGOTA).date().isoformat() != scope["target_date"]
    if start_out.astimezone(BOGOTA).date().isoformat() == scope["target_date"]:
        # Near a far-day boundary, push the out-of-scope game further away.
        start_out = now + timedelta(days=5)
        mk_out = make_match_key("PHI", "DAL", start_out.astimezone(ET).date().isoformat())
        raw["events"][mk_out] = {"match_key": mk_out, "start_time": start_out.isoformat(),
                                 "home_abbr": "PHI", "away_abbr": "DAL", "game_state": "pre"}
        raw["events"].pop(next(k for k, v in raw["events"].items() if k != mk_in and k != mk_out), None)
    db = Database(str(tmp_path / "no-events.sqlite"))
    monkeypatch.setattr(server, "db", db)
    _seed_fresh_stats(db, now, players)
    schedule_games = [{"match_key": mk_out, "start_time": start_out.isoformat(), "home_abbr": "PHI", "away_abbr": "DAL"}]
    _patch_refresh_dependencies(monkeypatch, now, raw, schedule_games)
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: (_ for _ in ()).throw(AssertionError("no debe consultar proveedores sin partidos en la jornada")))
    captured = {}

    def fake_analysis(**kwargs):
        captured["events"] = kwargs["colombia_data"].get("events")
        captured["props"] = kwargs["colombia_data"].get("props")
        return {
            "summary": {"version": config.VERSION, "events_count": 0},
            "tier_a": [], "tier_b": [], "tier_c": [], "parlays": [], "candidate_audit": [],
        }

    monkeypatch.setattr(server, "run_full_analysis", fake_analysis)
    result = server.perform_refresh(False, scope_day=scope_day)
    assert result["ok"] is True
    assert result["acquisition"]["skipped"] is True
    assert result["acquisition"]["reason"] == "no_events_in_scope"
    assert result["acquisition"]["scope_target_date"] == scope["target_date"]
    assert captured["events"] == {} and captured["props"] == []
    assert result["analysis_scope"]["target_date"] == scope["target_date"]


# ---------------------------------------------------------------------------
# Bet registration: frozen terms, identity/rules, compatibility
# ---------------------------------------------------------------------------
def _registration_snapshots(db):
    now = datetime.now(timezone.utc).isoformat()
    match_key = "LAL_vs_BOS_2026-12-18"
    db.save_snapshot("colombia_input", {
        "events": {
            match_key: {
                "match_key": match_key, "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
                "start_time": FIXED_START, "is_live": False, "game_state": "pre",
                "provider_event_id": "evt-1", "provider_event_name": "Lakers @ Celtics",
            }
        },
        "props": [{
            "match_key": match_key, "match_name": "LAL @ BOS", "home_abbr": "BOS", "away_abbr": "LAL",
            "player": "Test Player", "canonical_player": "Test Player", "team": "BOS",
            "market": "player_points", "market_code": "player_points", "line": 20.5, "line_label": "20.5",
            "over_odds": 1.95, "under_odds": 1.90, "bookmaker": "BetPlay",
            "captured_at": now, "start_time": FIXED_START, "is_live": False,
            "identity_status": "verified", "identity_eligible": True, "identity_player_id": "101",
            "identity_player_team": "BOS", "identity_reason": None,
            "period": "full_game_including_overtime", "overtime_included": True,
            "rules_signature": "player_points|kambi_full_game_including_overtime",
            "resolution_key": "player_points|kambi_full_game_including_overtime",
            "source_format": "over_under", "provider_event_id": "evt-1", "provider_event_name": "Lakers @ Celtics",
            "provider_betoffer_id": "bo-1", "provider_market_id": "m-1",
            "provider_market_label": "Points scored by the player - Including Overtime",
            "provider_player_id": "101", "provider_outcome_ids": {"over": "o1", "under": "o2"},
            "provider_team_participant_id": "BOS", "raw_provider_props_index": 0,
        }],
        "markets": [],
    })
    db.save_snapshot("player_stats", {
        "test player": {"player": "Test Player", "canonical_player": "Test Player", "team": "BOS", "player_id": "101"},
        "other player": {"player": "Other Player", "canonical_player": "Other Player", "team": "LAL", "player_id": "202"},
    })
    return match_key


def test_bet_registration_frozen_terms_identity_rules_and_manual_validation(tmp_path, monkeypatch):
    client, db, _server = _api_client(tmp_path, monkeypatch)
    match_key = _registration_snapshots(db)
    try:
        payload = {
            "match_name": "LAL @ BOS", "bookmaker": "BetPlay", "market": "Puntos",
            "market_code": "player_points", "selection": "Test Player Más de 20.5 Puntos",
            "player": "Test Player", "side": "over", "line": 20.5,
            "match_key": match_key, "odds": 1.93, "stake_cop": 500, "tier": "B",
            "operation_id": "op-fase17-0001", "auto_settle": True,
        }
        with client:
            r = client.post("/api/bets", json=payload)
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["tracking_scope"] == "local_tracking_v1"
            assert body["compatibility_status"] == "compatible"
            assert body["auto_settle"] is True
            bet_id = body["bet_id"]
            row = db.get_bet(bet_id)
            assert row["market_code"] == "player_points"
            assert row["registered_odds"] == 1.93 and row["registered_line"] == 20.5
            assert row["registered_stake_cop"] == 500 and row["registered_at"]
            assert row["registered_odds"] == row["odds"] and row["registered_line"] == row["line"]
            identity = json.loads(row["bet_identity_json"])
            rules = json.loads(row["bet_rules_json"])
            assert identity["status"] == "verified" and identity["player_id"] == "101"
            assert identity["provider_fields"]["provider_betoffer_id"] == "bo-1"
            assert identity["provider_fields"]["provider_event_id"] == "evt-1"
            assert identity["provider_fields"]["provider_player_id"] == "101"
            assert identity["provider_fields"]["provider_event_name"] == "Lakers @ Celtics"
            assert rules["period"] == "full_game_including_overtime" and rules["overtime_included"] is True
            assert rules["rules_signature"] == "player_points|kambi_full_game_including_overtime"
            assert rules["declared_by_registration"] is False

            # Market snapshot moves: frozen terms and identity provider IDs remain intact.
            snap = db.get_latest_snapshot("colombia_input")["data"]
            moved = copy.deepcopy(snap)
            moved["props"][0]["line"] = 22.5
            moved["props"][0]["over_odds"] = 2.15
            moved["props"][0]["raw_provider_props_index"] = 9
            db.save_snapshot("colombia_input", moved)
            after = db.get_bet(bet_id)
            assert after["registered_line"] == 20.5 and after["odds"] == 1.93
            assert json.loads(after["bet_identity_json"])["provider_fields"]["provider_betoffer_id"] == "bo-1"
            conn = sqlite3.connect(db.db_path)
            try:
                with pytest.raises(sqlite3.IntegrityError, match="frozen"):
                    conn.execute("UPDATE bets SET odds=2.15, line=22.5 WHERE id=?", (bet_id,))
            finally:
                conn.close()

            # Manual bet without prediction: identity verified from player_stats snapshot,
            # standard full-game rules declared by registration; no provider prop needed.
            manual = {
                "match_name": "LAL @ BOS", "bookmaker": "Rushbet", "market": "Rebotes",
                "market_code": "player_rebounds", "selection": "Other Player Menos de 10.5 Rebotes",
                "player": "Other Player", "side": "under", "line": 10.5,
                "match_key": match_key, "odds": 1.88, "stake_cop": 200, "tier": "C",
                "operation_id": "op-fase17-0002", "auto_settle": True,
            }
            r2 = client.post("/api/bets", json=manual)
            assert r2.status_code == 200, r2.text
            b2 = r2.json()
            assert b2["compatibility_status"] == "compatible" and b2["auto_settle"] is True
            row2 = db.get_bet(b2["bet_id"])
            assert row2["prediction_id"] is None
            assert row2["tracking_scope"] == "local_tracking_v1"
            id2 = json.loads(row2["bet_identity_json"])
            assert id2["status"] == "verified" and id2["source"] == "player_stats_snapshot"
            rules2 = json.loads(row2["bet_rules_json"])
            assert rules2["declared_by_registration"] is True
            assert rules2["period"] == "full_game_including_overtime"

            # Ambiguous/unsupported market stays review and never auto-settles automatically.
            bad = {
                "match_name": "LAL @ BOS", "bookmaker": "BetPlay", "market": "Alternativo",
                "market_code": "player_alt", "selection": "Test Player Alternativo",
                "player": "Test Player", "side": "over", "line": 1.5,
                "match_key": match_key, "odds": 2.5, "stake_cop": 100, "tier": "C",
                "operation_id": "op-fase17-0003", "auto_settle": True, "risk_override": True,
            }
            r3 = client.post("/api/bets", json=bad)
            assert r3.status_code == 200, r3.text
            b3 = r3.json()
            assert b3["compatibility_status"] == "review"
            assert b3["compatibility_reason"] == "unsupported_market_for_local_tracking"
            assert b3["auto_settle"] is False
            row3 = db.get_bet(b3["bet_id"])
            assert row3["auto_settle"] == 0
            assert "no activado" in (row3["settlement_note"] or "").lower()

            listed = client.get("/api/bets?limit=20").json()["bets"]
            item = next(x for x in listed if x["id"] == bet_id)
            assert item["bet_identity"]["status"] == "verified"
            assert item["evidence_review"] is False
            assert item["tracking_scope"] == "local_tracking_v1"
    finally:
        client.close()


# ---------------------------------------------------------------------------
# R8 local closing: isolated new scope, idempotence, push/VOID/DNP/review
# ---------------------------------------------------------------------------
def _final_game(match_key, source="NBA", points=25, players=None, home_score=110, away_score=100):
    game = {
        "match_key": match_key, "game_id": f"{source}-game-1", "source": source, "final": True,
        "start_time": FIXED_START, "home": "BOS", "away": "LAL",
        "home_score": home_score, "away_score": away_score,
        "players": players or {
            "test player": {
                "played": True,
                "stats": {"player_points": points, "player_rebounds": 5, "player_assists": 3,
                          "player_threes": 2, "player_pra": points + 8},
            },
            "other player": {
                "played": True,
                "stats": {"player_points": 10, "player_rebounds": 4, "player_assists": 6,
                          "player_threes": 1, "player_pra": 20},
            },
        },
        "source_url": "https://example.invalid/summary",
    }
    return game


def _new_bet(db, match_key, *, player="Test Player", market="player_points", side="over",
             line=20.5, odds=1.9, stake=500, auto=True, market_label="Puntos"):
    return db.add_bet(
        "LAL @ BOS", "BetPlay", market_label, f"{player} {side} {line}", odds, stake, tier="B",
        match_key=match_key, market_code=market, player=player, side=side, line=line,
        execution_context={"auto_settle": auto}, enforce_limits=False,
        bet_identity={"event_start_time": FIXED_START, "status": "verified"},
        bet_rules={"period": "full_game_including_overtime", "overtime_included": True},
    )


def test_historical_bets_excluded_from_automatic_closing_and_new_bet_settles_idempotent(tmp_path):
    from storage.settlement import compare_final_evidence

    match_key = make_match_key("BOS", "LAL", "2026-12-18")
    db = Database(str(tmp_path / "settle.sqlite"))
    now = datetime(2026, 12, 19, 3, 0, tzinfo=timezone.utc)
    # Simulate an imported legacy row: columns default to legacy_imported/unverified.
    with db._transaction() as conn:
        cur = conn.execute(
            """INSERT INTO bets
               (created_at, match_name, bookmaker, market, selection, tier, odds, stake_cop,
                potential_return_cop, status, match_key, market_code, player, side, line, auto_settle)
               VALUES (?, 'LAL @ BOS', 'BetPlay', 'Puntos', 'Test Player over', 'B', 1.9, 500,
                       950, 'PENDING', ?, 'player_points', 'Test Player', 'over', 20.5, 1)""",
            (now.isoformat(), match_key),
        )
        legacy_id = int(cur.lastrowid)
    legacy = db.get_bet(legacy_id)
    assert legacy["tracking_scope"] == "legacy_imported"
    assert legacy["compatibility_status"] == "unverified"
    new_id = _new_bet(db, match_key)
    bank_before = db.get_bankroll()["current_cop"]
    nba = _final_game(match_key, "NBA")
    espn = _final_game(match_key, "ESPN")
    # Temporal semantics of both fixtures are identical and agree provider-independently.
    assert compare_final_evidence(nba, espn)["agree"] is True
    assert db.observe_result(match_key, nba, now) is False
    assert db.observe_result(match_key, espn, now + timedelta(seconds=1)) is True
    first = db.apply_official_result(match_key)
    assert first["bets"] == 1
    assert db.get_bet(new_id)["status"] == "WON"
    bank_after = db.get_bankroll()["current_cop"]
    assert bank_after == pytest.approx(bank_before + 500 * 1.9)
    # Historical row remains PENDING and untouched; it is outside automatic closing scope.
    legacy_after = db.get_bet(legacy_id)
    assert legacy_after["status"] == "PENDING" and legacy_after["settled_at"] is None
    # Repeating the closing does not duplicate ledger rows or credits.
    again = db.apply_official_result(match_key)
    assert again["bets"] == 0
    assert db.get_bankroll()["current_cop"] == pytest.approx(bank_after)
    conn = db._connect()
    try:
        audits = conn.execute("SELECT bet_id, COUNT(*) n FROM settlement_audit GROUP BY bet_id").fetchall()
        assert [(r["bet_id"], r["n"]) for r in audits] == [(new_id, 1)]
        status = db.settlement_status()
        assert status["historical_auto_excluded"] == 1
        assert status["pending_auto"] == 0
        assert status["tracking_scope"] == config.LIVE_TRACKING_SCOPE
    finally:
        conn.close()
    with pytest.raises(ValueError, match="histórico"):
        db.set_bet_automation(legacy_id, True)
    # Manual auditable settlement remains available for imported history.
    manual = db.settle_bet(legacy_id, "VOID")
    assert manual and manual["status"] == "VOID" and manual["settlement_source"] == "manual"
    bank_after_manual = db.get_bankroll()["current_cop"]
    assert bank_after_manual == pytest.approx(bank_after + 500)  # VOID returns stake

    # Post-confirmation contradiction keeps prior evidence and flags review without re-crediting.
    changed = _final_game(match_key, "NBA", points=31)
    assert db.observe_result(match_key, changed, now + timedelta(hours=1)) is False
    row = db._connect().execute("SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key,)).fetchone()
    assert row["state"] == "review" and row["confirmed"] == 0
    assert db.official_game(match_key) is None
    assert db.apply_official_result(match_key)["bets"] == 0
    assert db.get_bankroll()["current_cop"] == pytest.approx(bank_after_manual)
    evidence = db._connect().execute(
        "SELECT source, COUNT(*) n FROM result_evidence WHERE match_key=? GROUP BY source", (match_key,)
    ).fetchall()
    assert {r["source"]: r["n"] for r in evidence} == {"NBA": 2, "ESPN": 1}


def test_r8_push_void_dnp_and_ambiguous_contracts_never_bet_guessed(tmp_path):
    now = datetime(2026, 12, 19, 4, 0, tzinfo=timezone.utc)
    match_key = make_match_key("BOS", "LAL", "2026-12-18")

    # Integer line push => VOID, stake returned, zero profit.
    db_void = Database(str(tmp_path / "void.sqlite"))
    void_id = _new_bet(db_void, match_key, line=25.0)
    db_void.observe_result(match_key, _final_game(match_key, "NBA", points=25), now)
    db_void.observe_result(match_key, _final_game(match_key, "ESPN", points=25), now + timedelta(seconds=1))
    bank_before = db_void.get_bankroll()["current_cop"]
    assert db_void.apply_official_result(match_key)["bets"] == 1
    row = db_void.get_bet(void_id)
    assert row["status"] == "VOID" and row["profit_cop"] == 0
    assert db_void.get_bankroll()["current_cop"] == pytest.approx(bank_before + 500)

    # DNP is not automatically VOID: stays pending with review note and money not returned.
    db_dnp = Database(str(tmp_path / "dnp.sqlite"))
    dnp_id = _new_bet(db_dnp, match_key, player="DNP Player")
    players = {
        "dnp player": {"played": False, "stats": {}},
        "test player": {"played": True, "stats": {"player_points": 25}},
    }
    db_dnp.observe_result(match_key, _final_game(match_key, "NBA", players=players), now)
    db_dnp.observe_result(match_key, _final_game(match_key, "ESPN", players=players), now + timedelta(seconds=1))
    bank_before = db_dnp.get_bankroll()["current_cop"]
    result = db_dnp.apply_official_result(match_key)
    assert result["bets"] == 0 and result["review"] == 1
    assert db_dnp.get_bet(dnp_id)["status"] == "PENDING"
    assert "participó" in (db_dnp.get_bet(dnp_id)["settlement_note"] or "")
    assert db_dnp.get_bankroll()["current_cop"] == pytest.approx(bank_before)

    # Unsupported/ambiguous market stays pending/review.
    db_amb = Database(str(tmp_path / "amb.sqlite"))
    amb_id = _new_bet(db_amb, match_key, market="player_alt", market_label="Alternativo")
    db_amb.observe_result(match_key, _final_game(match_key, "NBA"), now)
    db_amb.observe_result(match_key, _final_game(match_key, "ESPN"), now + timedelta(seconds=1))
    res = db_amb.apply_official_result(match_key)
    assert res["bets"] == 0 and res["review"] == 1
    assert db_amb.get_bet(amb_id)["status"] == "PENDING"

    # Provider disagreement prevents confirmation and settlement.
    db_rev = Database(str(tmp_path / "review.sqlite"))
    rev_id = _new_bet(db_rev, match_key, line=20.5)
    db_rev.observe_result(match_key, _final_game(match_key, "NBA", points=25), now)
    db_rev.observe_result(match_key, _final_game(match_key, "ESPN", points=24), now + timedelta(seconds=1))
    row = db_rev._connect().execute("SELECT state, confirmed, reason FROM result_games WHERE match_key=?", (match_key,)).fetchone()
    assert row["state"] == "review" and row["confirmed"] == 0
    assert "player_stats_mismatch" in row["reason"]
    assert db_rev.official_game(match_key) is None
    bank_before = db_rev.get_bankroll()["current_cop"]
    assert db_rev.apply_official_result(match_key)["bets"] == 0
    assert db_rev.get_bet(rev_id)["status"] == "PENDING"
    assert db_rev.get_bankroll()["current_cop"] == pytest.approx(bank_before)


# ---------------------------------------------------------------------------
# Live provisional tracking: shared boxscore, cache/backoff, states, separation
# ---------------------------------------------------------------------------
def _espn_teams(home_score="55", away_score="48"):
    return {
        "competitors": [
            {"homeAway": "home", "team": {"id": "2", "abbreviation": "BOS", "displayName": "Boston Celtics"}, "score": home_score},
            {"homeAway": "away", "team": {"id": "13", "abbreviation": "LAL", "displayName": "Los Angeles Lakers"}, "score": away_score},
        ],
        "date": FIXED_START,
    }


def _live_scoreboard_payload(event_id="401", state="in", home_score="55", away_score="48", status=None):
    status = status or {"period": 2, "displayClock": "05:12", "type": {
        "state": state, "name": "STATUS_IN_PROGRESS" if state == "in" else ("STATUS_FINAL" if state == "post" else "STATUS_SCHEDULED"),
        "shortDetail": "Q2 5:12" if state == "in" else ("Final" if state == "post" else "Scheduled"),
    }}
    competition = _espn_teams(home_score, away_score)
    competition["status"] = status
    return {"events": [{
        "id": event_id, "date": FIXED_START, "status": status,
        "competitions": [competition],
    }]}


def _live_summary_payload(event_id="401", state="in", home_score="55", away_score="48",
                          period=2, clock="05:12", detail="Q2 5:12",
                          test_player=None, dnp=True, other_player=None):
    test_player = test_player if test_player is not None else ["14", "5", "3", "2-4"]
    other_player = other_player if other_player is not None else ["10", "4", "6", "1-3"]
    type_name = "STATUS_IN_PROGRESS" if state == "in" else ("STATUS_FINAL" if state == "post" else "STATUS_SCHEDULED")
    status = {"period": period, "displayClock": clock, "type": {
        "state": state, "name": type_name, "shortDetail": detail, "description": detail,
    }}
    competition = _espn_teams(home_score, away_score)
    competition["status"] = status
    return {
        "header": {"id": str(event_id), "competitions": [competition]},
        "boxscore": {"players": [
            {"team": {"id": "2"}, "statistics": [{
                "labels": ["PTS", "REB", "AST", "3PT"],
                "athletes": [
                    {"athlete": {"id": "1", "displayName": "Test Player"}, "didNotPlay": False, "stats": test_player},
                    {"athlete": {"id": "2", "displayName": "DNP Player"}, "didNotPlay": bool(dnp), "stats": []},
                ],
            }]},
            {"team": {"id": "13"}, "statistics": [{
                "labels": ["PTS", "REB", "AST", "3PT"],
                "athletes": [
                    {"athlete": {"id": "3", "displayName": "Other Player"}, "didNotPlay": False, "stats": other_player},
                ],
            }]},
        ]},
    }


def _live_bet(db, match_key, *, player="Test Player", market="player_points", side="over",
              line=20.5, odds=1.9, stake=300, start=FIXED_START):
    return db.add_bet(
        "LAL @ BOS", "BetPlay", "Puntos", f"{player} {side} {line}", odds, stake, tier="B",
        match_key=match_key, market_code=market, player=player, side=side, line=line,
        execution_context={"auto_settle": True}, enforce_limits=False,
        bet_identity={"event_start_time": start, "status": "verified"},
        bet_rules={"period": "full_game_including_overtime", "overtime_included": True},
    )


def test_live_tracking_shares_one_boxscore_caches_and_applies_backoff(tmp_path, monkeypatch):
    from collectors import live_service

    match_key = make_match_key("BOS", "LAL", "2026-12-18")
    now = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)  # in-progress
    db = Database(str(tmp_path / "live.sqlite"))
    b1 = _live_bet(db, match_key, player="Test Player", line=20.5)
    b2 = _live_bet(db, match_key, player="Other Player", market="player_assists", side="under", line=6.5)
    # Far future match: inside the pregame window? No, it must not be polled.
    far_key = make_match_key("PHI", "DAL", "2026-12-20")
    far_start = "2026-12-20T23:00:00+00:00"
    _live_bet(db, far_key, player="Far Player", start=far_start)
    counts = {"scoreboard": 0, "summary": 0}

    def fake_scoreboard(date_et, db=None, *, now=None, force=False):
        counts["scoreboard"] += 1
        return {"payload": _live_scoreboard_payload(), "captured_at": now, "provider": "ESPN_scoreboard"}

    def fake_summary(event_id, db=None, *, now=None, force=False):
        counts["summary"] += 1
        return {"payload": _live_summary_payload(), "captured_at": now, "provider": "ESPN_summary"}

    monkeypatch.setattr(live_service, "fetch_espn_scoreboard", fake_scoreboard)
    monkeypatch.setattr(live_service, "fetch_espn_summary", fake_summary)

    out = live_service.build_live_bets_payload(db, now=now)
    assert counts == {"scoreboard": 1, "summary": 1}
    assert out["provisional"] is True and out["notice"].startswith("Datos live provisionales")
    # All active tracked records are listed; the far-future game is scheduled
    # without any provider call (pregame window skip).
    assert len(out["bets"]) == 3
    assert out["refresh_report"]["skipped"] == 1
    by_id = {x["bet_id"]: x for x in out["bets"]}
    far_bet = next(x for x in out["bets"] if x["match_key"] == far_key)
    assert far_bet["status_key"] == "scheduled" and far_bet["status_label"] == "Programado"
    assert far_bet["live"]["captured_at"] is None and far_bet["live"]["polling_note"]
    assert by_id[b1]["status_key"] == "live" and by_id[b1]["status_label"] == "En vivo"
    assert by_id[b1]["live"]["current_value"] == 14.0
    assert by_id[b1]["live"]["difference_to_line"] == -6.5
    assert by_id[b1]["live"]["provisional_label"] == "por debajo de la línea por ahora"
    # Under is provisional "below the line for now", never "Ganada".
    assert by_id[b2]["side"] == "under"
    assert by_id[b2]["live"]["current_value"] == 6.0
    assert by_id[b2]["live"]["provisional_label"] == "por debajo de la línea por ahora"
    assert "ganada" not in by_id[b2]["live"]["provisional_label"].lower()
    assert by_id[b2]["status_label"] == "En vivo"
    assert by_id[b2]["live"]["score_display"] == "LAL 48 - 55 BOS"
    assert "probability" not in json.dumps(by_id[b2]["live"]).lower()
    assert "projection" not in json.dumps(by_id[b2]["live"]).lower()
    assert db.live_snapshot_counts()["provisional_snapshots"] == 1
    conn = db._connect()
    try:
        assert conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM result_games").fetchone()[0] == 0
    finally:
        conn.close()
    assert by_id[b1]["ledger_status"] == "PENDING"
    assert db.get_bet(b1)["status"] == "PENDING"

    # Same snapshot reused within poll/cache seconds: no provider call.
    out_cached = live_service.build_live_bets_payload(db, now=now + timedelta(seconds=5))
    assert counts == {"scoreboard": 1, "summary": 1}
    assert {x["bet_id"]: x for x in out_cached["bets"]}[b1]["live"]["captured_at"] == now.isoformat()
    # After backoff window expires, provider is queried once per match, not per bet.
    out_next = live_service.build_live_bets_payload(db, now=now + timedelta(seconds=20))
    assert counts == {"scoreboard": 2, "summary": 2}
    assert len(out_next["bets"]) == 3
    assert db.live_snapshot_counts()["provisional_snapshots"] == 2

    # Stale presentation without a fresh provider call is explicitly visible.
    stale = live_service.build_live_bets_payload(db, now=now + timedelta(seconds=20 + config.LIVE_STALE_SECONDS + 1), refresh=False)
    stale_bet = {x["bet_id"]: x for x in stale["bets"]}[b1]
    assert stale_bet["live"]["stale"] is True
    assert any(i["type"] == "stale" for i in stale_bet["live"]["issues"])
    assert "obsoleto" in stale_bet["status_detail"]

    # Error + exponential backoff per match; no exception escapes to caller.
    db_err = Database(str(tmp_path / "live-err.sqlite"))
    err_bet = _live_bet(db_err, match_key)
    calls = {"n": 0}

    def failing_summary(event_id, db=None, *, now=None, force=False):
        calls["n"] += 1
        raise RuntimeError("provider down secret-url")

    monkeypatch.setattr(live_service, "fetch_espn_scoreboard", fake_scoreboard)
    monkeypatch.setattr(live_service, "fetch_espn_summary", failing_summary)
    first_err = live_service.build_live_bets_payload(db_err, now=now)
    assert calls["n"] == 1 and first_err["refresh_report"]["errors"] == 1
    err_item = {x["bet_id"]: x for x in first_err["bets"]}[err_bet]
    assert err_item["status_key"] == "review" and err_item["live"]["error"]
    assert "secret-url" not in err_item["live"]["error"]
    assert "RuntimeError" in err_item["live"]["error"]
    # Within backoff: skipped, provider not called.
    second_err = live_service.build_live_bets_payload(db_err, now=now + timedelta(seconds=5))
    assert calls["n"] == 1 and second_err["refresh_report"]["skipped"] == 1
    # After retry time: retried and failures increment.
    live_service.build_live_bets_payload(db_err, now=now + timedelta(seconds=config.LIVE_BACKOFF_BASE_SECONDS + 1))
    assert calls["n"] == 2
    state = db_err.get_live_fetch_state(match_key)
    assert state["consecutive_failures"] == 2


def test_live_provider_fetch_functions_cache_responses_in_db(tmp_path, monkeypatch):
    from collectors import live_scores

    db = Database(str(tmp_path / "cache.sqlite"))
    now = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)
    calls = []

    def fake_get(url, **kwargs):
        calls.append(url)
        from types import SimpleNamespace
        return SimpleNamespace(data=_live_scoreboard_payload() if "scoreboard" in url else _live_summary_payload())

    monkeypatch.setattr(live_scores, "http_get_json", fake_get)
    a = live_scores.fetch_espn_scoreboard("2026-12-18", db, now=now)
    b = live_scores.fetch_espn_scoreboard("2026-12-18", db, now=now + timedelta(seconds=5))
    assert a["cache_hit"] is False and b["cache_hit"] is True
    assert len(calls) == 1
    c = live_scores.fetch_espn_scoreboard("2026-12-18", db, now=now + timedelta(seconds=config.LIVE_SCOREBOARD_CACHE_SECONDS + 1))
    assert c["cache_hit"] is False and len(calls) == 2
    s1 = live_scores.fetch_espn_summary("401", db, now=now)
    s2 = live_scores.fetch_espn_summary("401", db, now=now + timedelta(seconds=5))
    assert s1["cache_hit"] is False and s2["cache_hit"] is True and len(calls) == 3
    # Contract safety: URL never contains auth/token; provider fetch still separates R8.
    assert all("token" not in u.lower() for u in calls)


def _save_live_snapshot(db, match_key, payload, *, captured_at, phase=None, state=None):
    from collectors.live_scores import normalize_live_summary
    summary = payload
    normalized = normalize_live_summary(
        match_key, "401", summary,
        scoreboard_event=_live_scoreboard_payload(state=state or "in")["events"][0],
        captured_at=captured_at, observed_at=captured_at,
    )
    return db.save_live_provisional_snapshot(
        match_key, provider="ESPN_live", event_id="401",
        phase=phase or normalized["phase"], state=state or normalized["state"],
        payload=normalized["payload"], captured_at=captured_at, observed_at=captured_at,
        identity=normalized["identity"], final_pending=normalized["final_pending"],
    )


def test_live_states_combined_stat_dnp_unknown_halftime_and_final_pending(tmp_path):
    from collectors import live_service

    match_key = make_match_key("BOS", "LAL", "2026-12-18")
    now = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)
    db = Database(str(tmp_path / "states.sqlite"))
    pra_id = _live_bet(db, match_key, player="Test Player", market="player_pra", side="over", line=20.5)
    dnp_id = _live_bet(db, match_key, player="DNP Player", line=20.5)
    unknown_id = _live_bet(db, match_key, player="Missing Player", line=20.5)
    _save_live_snapshot(db, match_key, _live_summary_payload(), captured_at=now - timedelta(seconds=5))
    out = live_service.build_live_bets_payload(db, now=now, refresh=False)
    by_id = {x["bet_id"]: x for x in out["bets"]}
    # Combined stat = PTS + REB + AST = 14 + 5 + 3 = 22.
    assert by_id[pra_id]["live"]["current_value"] == 22.0
    assert by_id[pra_id]["live"]["stat_label"] == "Puntos+Rebotes+Asistencias"
    assert by_id[pra_id]["live"]["difference_to_line"] == 1.5
    assert by_id[pra_id]["live"]["provisional_label"] == "por encima de la línea por ahora"
    # DNP stays review, never automatically VOID; unknown player is not zero.
    assert by_id[dnp_id]["status_key"] == "review" and by_id[dnp_id]["live"]["current_value"] is None
    assert any(i["type"] == "dnp" for i in by_id[dnp_id]["live"]["issues"])
    assert by_id[unknown_id]["status_key"] == "review" and by_id[unknown_id]["live"]["current_value"] is None
    assert any(i["type"] == "unknown_player" for i in by_id[unknown_id]["live"]["issues"])
    assert db.get_bet(dnp_id)["status"] == "PENDING"

    # Halftime state.
    ht = _live_summary_payload(state="in", detail="Halftime", clock="0:00", period=2)
    from collectors.live_scores import normalize_live_summary
    normalized = normalize_live_summary(
        match_key, "401", ht,
        scoreboard_event=_live_scoreboard_payload(status={
            "period": 2, "displayClock": "0:00", "type": {"state": "in", "name": "STATUS_HALFTIME", "shortDetail": "Halftime"},
        })["events"][0],
        captured_at=now, observed_at=now,
    )
    assert normalized["phase"] == "halftime"
    snap_ht = db.save_live_provisional_snapshot(
        match_key, provider="ESPN_live", event_id="401", phase="halftime", state="in",
        payload=normalized["payload"], captured_at=now, observed_at=now,
    )
    ht_bet = live_service.present_bet_live(db.get_bet(pra_id), snap_ht, None, None, now)
    assert ht_bet["status_key"] == "halftime" and ht_bet["status_label"] == "Descanso"

    # Final provisionally complete via ESPN: still "Final pendiente de confirmar", not WON.
    final_payload = _live_summary_payload(event_id="401", state="post", period=4, clock="0:00", detail="Final")
    final_norm = normalize_live_summary(
        match_key, "401", final_payload,
        scoreboard_event=_live_scoreboard_payload(state="post")["events"][0],
        captured_at=now, observed_at=now,
    )
    assert final_norm["phase"] == "final_pending_r8" and final_norm["final_pending"] is True
    assert final_norm["payload"]["final"] is False and final_norm["payload"]["r8_confirmed"] is False
    snap_final = db.save_live_provisional_snapshot(
        match_key, provider="ESPN_live", event_id="401", phase="final_pending_r8", state="post",
        payload=final_norm["payload"], captured_at=now, observed_at=now, final_pending=True,
    )
    final_bet = live_service.present_bet_live(db.get_bet(pra_id), snap_final, None, None, now)
    assert final_bet["status_key"] == "final_pending"
    assert final_bet["status_label"] == "Final pendiente de confirmar"
    assert final_bet["raw_status"] == "PENDING"
    assert db.get_bet(pra_id)["status"] == "PENDING"

    # Scoreboard/summary disagreement is visible conflict and forces review.
    conflict_norm = normalize_live_summary(
        match_key, "401", _live_summary_payload(home_score="55"),
        scoreboard_event=_live_scoreboard_payload(home_score="54")["events"][0],
        captured_at=now, observed_at=now,
    )
    assert conflict_norm["conflict_reason"] == "scoreboard_summary_score_mismatch"
    snap_conflict = db.save_live_provisional_snapshot(
        match_key, provider="ESPN_live", event_id="401", phase="live", state="in",
        payload=conflict_norm["payload"], captured_at=now, observed_at=now,
    )
    conflict_bet = live_service.present_bet_live(db.get_bet(pra_id), snap_conflict, None, None, now)
    assert conflict_bet["status_key"] == "review" and conflict_bet["status_label"] == "En revisión"
    assert any(i["type"] == "conflict" for i in conflict_bet["live"]["issues"])


def test_player_headshot_proxy_caches_png_and_rejects_invalid_ids(tmp_path, monkeypatch):
    client, db, server = _api_client(tmp_path, monkeypatch)
    png = b"\x89PNG\r\n\x1a\n" + b"phase17-test"
    calls = []

    def fake_fetch(player_id):
        calls.append(player_id)
        return png

    monkeypatch.setattr(server, "_fetch_player_headshot_bytes", fake_fetch)
    try:
        with client:
            first = client.get("/api/player-headshot/2544")
            assert first.status_code == 200
            assert first.content == png
            assert first.headers["content-type"].startswith("image/png")
            assert "max-age=43200" in first.headers.get("cache-control", "")
            cache_file = tmp_path / "headshots" / "2544.png"
            assert cache_file.is_file() and cache_file.read_bytes() == png
            second = client.get("/api/player-headshot/2544")
            assert second.status_code == 200 and second.content == png
            assert calls == ["2544"]  # second request served from local cache
            assert client.get("/api/player-headshot/not-a-number").status_code == 404
            monkeypatch.setattr(server, "_fetch_player_headshot_bytes", lambda player_id: None)
            assert client.get("/api/player-headshot/999999").status_code == 404
    finally:
        client.close()


def test_live_to_final_r8_confirmation_transition_and_api_payload(tmp_path, monkeypatch):
    from collectors import live_service

    match_key = make_match_key("BOS", "LAL", "2026-12-18")
    client, db, _server = _api_client(tmp_path, monkeypatch)
    try:
        bet_id = _live_bet(db, match_key, player="Test Player", line=20.5, stake=500)
        now_live = datetime(2026, 12, 19, 0, 30, tzinfo=timezone.utc)
        snap = _save_live_snapshot(db, match_key, _live_summary_payload(), captured_at=now_live - timedelta(seconds=3))
        from collectors import live_service as svc
        live_presented = svc.build_live_bets_payload(db, now=now_live, refresh=False)
        assert live_presented["bets"][0]["status_key"] == "live"
        assert live_presented["bets"][0]["provisional"] is True

        # Final provisional ESPN snapshot does not settle.
        final_now = datetime(2026, 12, 19, 2, 30, tzinfo=timezone.utc)
        final_payload = _live_summary_payload(state="post", period=4, clock="0:00", detail="Final")
        from collectors.live_scores import normalize_live_summary
        final_norm = normalize_live_summary(
            match_key, "401", final_payload,
            scoreboard_event=_live_scoreboard_payload(state="post")["events"][0],
            captured_at=final_now, observed_at=final_now,
        )
        db.save_live_provisional_snapshot(
            match_key, provider="ESPN_live", event_id="401", phase="final_pending_r8", state="post",
            payload=final_norm["payload"], captured_at=final_now, observed_at=final_now, final_pending=True,
        )
        presented = svc.build_live_bets_payload(db, now=final_now, refresh=False)
        assert presented["bets"][0]["status_label"] == "Final pendiente de confirmar"
        assert db.get_bet(bet_id)["status"] == "PENDING"

        # Independent NBA + ESPN final R8 evidence settles the ledger exactly once.
        nba = _final_game(match_key, "NBA", points=25)
        espn = _final_game(match_key, "ESPN", points=25)
        assert db.observe_result(match_key, nba, final_now) is False
        assert db.observe_result(match_key, espn, final_now + timedelta(seconds=1)) is True
        assert db.apply_official_result(match_key)["bets"] == 1
        assert db.get_bet(bet_id)["status"] == "WON"
        presented_after = svc.build_live_bets_payload(db, now=final_now + timedelta(seconds=2), refresh=False)
        assert presented_after["bets"] == []  # no active pending records polled
        # Provisional snapshots remain in their separate table and never became R8 evidence.
        conn = db._connect()
        try:
            assert conn.execute("SELECT COUNT(*) FROM live_provisional_snapshots").fetchone()[0] == 2
            assert conn.execute("SELECT COUNT(*) FROM result_evidence").fetchone()[0] == 2
        finally:
            conn.close()

        # API exposes live provisional payload (protected) and no fake money/settlement side effects.
        with client:
            unauth = client.get("/api/bets/live", headers={"X-API-Token": "wrong"})
            assert unauth.status_code == 401
            r = client.get("/api/bets/live")
            assert r.status_code == 200
            body = r.json()
            assert body["provisional"] is True and body["policy"] == "live_provisional_separate_from_r8_v1"
            assert body["bets"] == []
            bets = client.get("/api/bets?limit=10").json()["bets"]
            assert bets[0]["status"] == "WON" and bets[0]["evidence_review"] is False
            settlement = client.get("/api/settlement").json()
            assert settlement["tracking_scope"] == config.LIVE_TRACKING_SCOPE
            assert "historical_auto_excluded" in settlement
    finally:
        client.close()
