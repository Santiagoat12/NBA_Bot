"""Fase 11: pruebas de la sonda acotada y del contrato M0 (fixtures, sin red)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from collectors.colombia_scraper import _parse_kambi_betoffer
from tools.probe_pregame_m0 import (
    _m0_detail,
    _provider_statuses,
    _valid_odds,
    duplicate_stats,
    probe_state_class,
)
from utils.prop_pipeline import audit_prop_pipeline

NOW = datetime(2026, 12, 17, 5, 24, tzinfo=timezone.utc)


def _event(match_key, *, start, state="pre"):
    return {
        "match_key": match_key,
        "start_time": start.isoformat(),
        "home_abbr": match_key.split("_")[2].split("_")[0][:3],
        "away_abbr": match_key.split("_")[0][:3],
        "game_state": state,
        "is_live": state in ("in", "live"),
        "schedule_verification": {"status": "confirmed"},
    }


def test_probe_state_class_requires_explicit_state_or_live_flag():
    future = (NOW + timedelta(hours=2)).isoformat()
    past = (NOW - timedelta(minutes=5)).isoformat()
    assert probe_state_class({"start_time": future}, {}, NOW) == "unknown_temporal_or_state"
    assert probe_state_class({"start_time": future}, {"game_state": ""}, NOW) == "unknown_temporal_or_state"
    assert probe_state_class({"start_time": future}, {"game_state": "pre"}, NOW) == "pregame_explicit_state"
    assert probe_state_class({"start_time": future, "is_live": True},
                             {"game_state": "pre", "is_live": False}, NOW) == "live"
    assert probe_state_class({"start_time": future, "is_live": False},
                             {"game_state": "pre", "is_live": True}, NOW) == "live"
    assert probe_state_class({"start_time": past, "is_live": False},
                             {"game_state": "pre"}, NOW) == "event_started"
    assert probe_state_class({"start_time": past, "is_live": True},
                             {"game_state": "post"}, NOW) == "live"


def test_duplicate_stats_detects_listing_detail_duplicates():
    row = {
        "match_key": "BOS_vs_LAL_2026-12-17", "bookmaker": "BetPlay", "player": "Test Player",
        "canonical_player": "Test Player", "market": "player_points", "line": 20.5,
        "over_odds": 1.9, "under_odds": 1.9, "captured_at": NOW.isoformat(), "is_live": False,
        "start_time": (NOW + timedelta(hours=2)).isoformat(),
    }
    stats = duplicate_stats([row, dict(row), {**row, "bookmaker": "Rushbet"}])
    assert stats["rows"] == 3
    assert stats["exact_duplicate_extra_rows"] == 1
    assert stats["duplicate_provider_offer_extra_rows"] == 1
    assert stats["unique_opportunities"] == 1
    assert stats["duplicate_opportunity_extra_rows"] == 2


def test_provider_status_is_not_confused_with_healthy_errors():
    raw = {
        "events": {}, "markets": [{"bookmaker": "Betano"}], "props": [],
        "book_counts": {"Rushbet": 24, "BetPlay": 24, "Stake": 0, "Betano": 18},
        "errors": {"Stake": "HTTP 403 para https://stake.com.co/en/sports/basketball/usa/nba"},
        "scraper_stats": {
            "Rushbet": {"props": 0, "prop_betoffers": 0, "reasons": {}},
            "BetPlay": {"props": 0, "prop_betoffers": 0, "reasons": {}},
        },
    }
    statuses = _provider_statuses(raw)
    assert statuses["Rushbet"]["status"] == "responded_no_prop_markets_published"
    assert statuses["BetPlay"]["status"] == "responded_no_prop_markets_published"
    assert statuses["Stake"]["status"] == "failed_access_denied"
    assert statuses["Betano"]["status"] == "responded_no_player_props_collector"


def test_m0_detail_integer_push_definition_and_power_devig():
    sample = {
        "match_key": "ATL_vs_DEN_2026-12-17", "player": "Sample Player", "market": "player_points",
        "line": 20.0, "bookmaker": "BetPlay", "over_odds": 1.90, "under_odds": 1.90,
        "p_over_novig": 0.5, "p_under_novig": 0.5, "overround_vig_pct": 5.263,
        "captured_at": (NOW - timedelta(minutes=1)).isoformat(),
        "start_time": (NOW + timedelta(hours=2)).isoformat(),
    }
    prop = {
        **sample, "canonical_player": "Sample Player",
        "over_odds": 1.90, "under_odds": 1.90,
    }
    event = {"match_key": sample["match_key"], "start_time": sample["start_time"], "game_state": "pre", "is_live": False}
    coverage = {"event_assessments": {sample["match_key"]: {"eligible": True, "status": "submitted", "reason": None, "teams": {"ATL": {"status": "submitted"}, "DEN": {"status": "submitted"}}}}}
    detail = _m0_detail(sample, 0, "raw_fixture.json", "abc", prop, event, coverage)
    assert detail["line_push_possible"] is True
    assert detail["p_over_novig"] == pytest.approx(0.5)
    assert detail["p_under_novig"] == pytest.approx(0.5)
    assert detail["fair_prob_sum_error"] <= 1e-6
    assert detail["fair_prob_sum_within_1e6"] is True
    assert detail["pipeline_sample_matches"] is True
    assert detail["market_vig_pct"] == pytest.approx((1.0 / 1.9 + 1.0 / 1.9 - 1.0) * 100.0, abs=1e-3)
    assert "conditional win probability given no push" in detail["probability_definition"]
    assert detail["same_provider_row_both_sides"] is True
    assert detail["refs"]["raw_payload"]["props_index"] == 0


def test_prop_pipeline_does_not_pair_one_sided_rows_across_books_or_lines():
    start = NOW + timedelta(hours=2)
    events = {
        "BOS_vs_LAL_2026-12-17": _event("BOS_vs_LAL_2026-12-17", start=start),
        "DAL_vs_PHI_2026-12-17": _event("DAL_vs_PHI_2026-12-17", start=start),
    }
    injuries = {
        "official_report_at": NOW.isoformat(),
        "by_event": {
            "BOS_vs_LAL_2026-12-17": {"teams": {"BOS": "submitted", "LAL": "submitted"}},
            "DAL_vs_PHI_2026-12-17": {"teams": {"DAL": "submitted", "PHI": "submitted"}},
        },
    }
    captured = (NOW - timedelta(minutes=1)).isoformat()
    base = {
        "market": "player_points", "bar": None,
        "captured_at": captured, "start_time": start.isoformat(),
        "is_live": False, "line": 20.5,
    }
    props = [
        {**base, "match_key": "BOS_vs_LAL_2026-12-17", "player": "Bos Sample",
         "bookmaker": "BetPlay", "over_odds": 1.9, "under_odds": None},
        {**base, "match_key": "BOS_vs_LAL_2026-12-17", "player": "Bos Sample",
         "bookmaker": "Rushbet", "over_odds": None, "under_odds": 1.95},
        {**base, "match_key": "DAL_vs_PHI_2026-12-17", "player": "Dal Sample",
         "bookmaker": "BetPlay", "over_odds": 1.9, "under_odds": None},
        {**base, "match_key": "DAL_vs_PHI_2026-12-17", "player": "Dal Sample",
         "bookmaker": "BetPlay", "line": 21.5, "over_odds": None, "under_odds": 1.95},
    ]
    player_stats = {
        "bos sample": {"player": "Bos Sample", "team": "BOS", "player_id": "p-bos"},
        "dal sample": {"player": "Dal Sample", "team": "PHI", "player_id": "p-dal"},
    }
    roster_meta = {"snapshot_id": 9, "captured_at": (NOW - timedelta(minutes=5)).isoformat()}
    audit = audit_prop_pipeline(
        {"events": events, "props": props}, injuries, NOW,
        player_stats=player_stats, roster_meta=roster_meta,
    )
    assert audit["counts"]["valid_two_sided"] == 0
    assert audit["counts"]["m0_calculable"] == 0
    assert audit["exclusions"]["one_sided"] == 4
    assert audit["m0"]["sample_contracts"] == []
    assert _valid_odds(float("nan")) is None and _valid_odds(1.0) is None


def test_kambi_suspended_outcome_is_discarded_with_reason():
    bo = {
        "criterion": {"englishLabel": "Points Scored By The Player - Including Overtime"},
        "outcomes": [{
            "participant": "Sample Player", "type": "OT_OVER", "line": 20500,
            "odds": 1900, "status": "SUSPENDED",
        }],
    }
    markets, props = [], []
    diag = {"betoffers": 0, "prop_betoffers": 0, "prop_outcomes": 0, "props": 0,
            "live_props": 0, "one_sided": 0, "reasons": {}, "events": {}}
    ev_info = {
        "home_abbr": "DEN", "away_abbr": "ATL", "is_live": False,
        "match_name": "Atlanta Hawks @ Denver Nuggets",
    }
    _parse_kambi_betoffer(
        bo, "BetPlay", "ATL_vs_DEN_2026-12-17", ev_info, markets, props,
        NOW.isoformat(), diag=diag,
    )
    assert props == []
    assert diag["reasons"].get("status_not_open") == 1
