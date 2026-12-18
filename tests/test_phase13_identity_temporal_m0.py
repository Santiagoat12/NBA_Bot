"""Fase 13: identidad exacta temporal, R8 semantico, M0/dedupe e invalidacion auditables."""
from __future__ import annotations

import copy
import hashlib
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import config
from collectors.results import (
    normalize_espn_summary,
    normalize_nba_stats_final,
)
from storage.db import Database
from storage.settlement import compare_final_evidence
from tools.prospective_report import build_prospective_readiness_report
from utils.model_identity import model_fingerprint
from utils.player_identity import (
    CONTRADICTORY,
    UNKNOWN,
    VERIFIED,
    annotate_market_identity,
    build_roster_index,
    verify_prop_identity,
)
from utils.prop_pipeline import audit_prop_pipeline, dedupe_prop_offers

NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
START = datetime(2026, 12, 18, 0, 0, tzinfo=timezone.utc)  # Dec 17 19:00 ET
MATCH = "LAL_vs_MIN_2026-12-17"


def _event(match_key=MATCH, *, start=START, home="MIN", away="LAL", state="pre"):
    return {
        "match_key": match_key,
        "start_time": start.isoformat(),
        "home_abbr": home,
        "away_abbr": away,
        "game_state": state,
        "is_live": state in ("in", "live"),
        "schedule_verification": {"status": "confirmed"},
    }


def _prop(**overrides):
    row = {
        "match_key": MATCH,
        "player": "Test Player",
        "canonical_player": "Test Player",
        "market": "player_points",
        "line": 20.5,
        "over_odds": 1.9,
        "under_odds": 1.95,
        "bookmaker": "BetPlay",
        "captured_at": (NOW - timedelta(minutes=2)).isoformat(),
        "start_time": START.isoformat(),
        "is_live": False,
        "source_format": "over_under",
        "line_label": "20.5",
        "period": "full_game_including_overtime",
        "overtime_included": True,
        "rules_signature": "player_points|kambi_full_game_including_overtime",
    }
    row.update(overrides)
    return row


def _roster_meta(captured=NOW):
    return {"snapshot_id": 77, "captured_at": captured.isoformat(), "source": "player_stats_snapshot"}


def _stats():
    return {
        "test player": {"player": "Test Player", "team": "MIN", "player_id": "p1"},
        "other player": {"player": "Other Player", "team": "LAL", "player_id": "p2"},
        "rival player": {"player": "Rival Player", "team": "BOS", "player_id": "p3"},
    }


# ---------------------------------------------------------------------------
# 1. Identidad exacta jugador-equipo-partido con evidencia temporal
# ---------------------------------------------------------------------------
def test_identity_exact_team_verified_and_reasons_for_rejection():
    roster = build_roster_index(_stats())
    event = _event()
    ok = verify_prop_identity(_prop(), event, roster, roster_meta=_roster_meta(), now=NOW)
    assert ok["status"] == VERIFIED and ok["reason"] is None
    assert ok["player_team"] == "MIN" and ok["player_id"] == "p1"
    assert ok["evidence"]["roster_snapshot_id"] == 77
    assert ok["evidence"]["fuzzy_matching_used"] is False

    # Jugador de otro equipo (contradicción) y equipo declarado contradictorio.
    wrong_team = verify_prop_identity(
        _prop(player="Rival Player", canonical_player="Rival Player"),
        event, roster, roster_meta=_roster_meta(), now=NOW,
    )
    assert wrong_team["status"] == CONTRADICTORY and wrong_team["reason"] == "player_team_mismatch"
    declared = verify_prop_identity(
        _prop(player_team="BOS"), event, roster, roster_meta=_roster_meta(), now=NOW,
    )
    assert declared["status"] == CONTRADICTORY and declared["reason"] == "prop_player_team_mismatch"

    # Nombre difuso/desconocido nunca se acepta como única prueba.
    fuzzy = verify_prop_identity(
        _prop(player="Test Playr", canonical_player="Test Playr"),
        event, roster, roster_meta=_roster_meta(), now=NOW,
    )
    assert fuzzy["status"] == UNKNOWN and fuzzy["reason"] == "player_identity_unknown"
    assert verify_prop_identity(
        _prop(player="Test Player III", canonical_player="Test Player III"),
        event, build_roster_index({"test player": {"player": "Test Player", "team": "MIN", "player_id": "p1"}}),
        roster_meta=_roster_meta(), now=NOW,
    )["status"] == UNKNOWN

    ambiguous_stats = {
        "test player": {"player": "Test Player", "team": "MIN", "player_id": "p1"},
        "test player copy": {"player": "Test Player", "team": "LAL", "player_id": "p1"},
    }
    ambiguous = verify_prop_identity(
        _prop(), event, build_roster_index(ambiguous_stats), roster_meta=_roster_meta(), now=NOW,
    )
    assert ambiguous["status"] == UNKNOWN and ambiguous["reason"] == "player_identity_ambiguous"

    # Sin evidencia de roster o sin timestamp de captura no se verifica.
    missing = verify_prop_identity(_prop(), event, {}, roster_meta=None, now=NOW)
    assert missing["status"] == UNKNOWN and missing["reason"] == "roster_evidence_missing"
    no_capture = verify_prop_identity(_prop(), event, roster, roster_meta={}, now=NOW)
    assert no_capture["status"] == UNKNOWN and no_capture["reason"] == "roster_capture_timestamp_missing"


def test_identity_temporal_event_and_roster_validity_and_no_cross_game_transfer():
    roster = build_roster_index(_stats())
    # Snapshot posterior al inicio del partido o a la fecha del evento no es evidencia válida.
    later = verify_prop_identity(
        _prop(), _event(), roster,
        roster_meta=_roster_meta(START + timedelta(minutes=1)),
        now=START + timedelta(minutes=5),
    )
    assert later["status"] == UNKNOWN and later["reason"] == "roster_snapshot_after_event_start"
    future_snap = verify_prop_identity(
        _prop(), _event(), roster,
        roster_meta=_roster_meta(NOW + timedelta(minutes=5)), now=NOW,
    )
    assert future_snap["status"] == UNKNOWN and future_snap["reason"] == "roster_capture_in_future"

    # match_key/fecha ET y equipos del evento deben coincidir; el prop no se traslada de partido.
    other_event = _event("DEN_vs_BOS_2026-12-17", home="BOS", away="DEN")
    mismatch_teams = verify_prop_identity(
        _prop(home_abbr="BOS", away_abbr="LAL"), other_event, roster,
        roster_meta=_roster_meta(), now=NOW,
    )
    assert mismatch_teams["status"] == CONTRADICTORY
    date_bad = verify_prop_identity(
        _prop(match_key="LAL_vs_MIN_2026-12-18"), _event("LAL_vs_MIN_2026-12-18"), roster,
        roster_meta=_roster_meta(), now=NOW,
    )
    # event start_time is Dec 17 ET while match_key says Dec 18 -> contradictory.
    assert date_bad["status"] == CONTRADICTORY and date_bad["reason"] == "event_date_mismatch"
    cross = verify_prop_identity(
        _prop(match_key="LAL_vs_MIN_2026-12-16"),
        _event("LAL_vs_MIN_2026-12-16", start=START - timedelta(hours=6)), roster,
        roster_meta=_roster_meta(NOW - timedelta(hours=8)), now=NOW,
    )
    assert cross["status"] == CONTRADICTORY and cross["reason"] == "event_date_mismatch"

    # team_history temporal: válido para la fecha del evento, inválido fuera de vigencia.
    history_stats = {
        "test player": {
            "player": "Test Player", "player_id": "p1", "team": "MIN",
            "team_history": [
                {"team": "BOS", "valid_from": "2026-01-01", "valid_to": "2026-11-30", "player_id": "p1"},
                {"team": "MIN", "valid_from": "2026-12-01", "valid_to": None, "player_id": "p1"},
            ],
        }
    }
    active = verify_prop_identity(
        _prop(), _event(), build_roster_index(history_stats),
        roster_meta=_roster_meta(), now=NOW,
    )
    assert active["status"] == VERIFIED and active["player_team"] == "MIN"
    expired = verify_prop_identity(
        _prop(match_key="LAL_vs_MIN_2026-12-17"),
        _event("LAL_vs_MIN_2026-12-17"),
        build_roster_index({"test player": {**history_stats["test player"], "team_history": [
            {"team": "BOS", "valid_from": "2026-01-01", "valid_to": "2026-11-30", "player_id": "p1"},
        ]}}),
        roster_meta=_roster_meta(NOW - timedelta(hours=1)),
        now=NOW,
    )
    assert expired["status"] == UNKNOWN and expired["reason"] == "affiliation_not_valid_on_event_date"


def test_annotation_preserves_declared_fields_and_engine_rejects_unverified_identity():
    market = {
        "events": {MATCH: _event()},
        "props": [
            _prop(),
            _prop(player="Rival Player", canonical_player="Rival Player"),
            _prop(player="Unknown Guy", canonical_player="Unknown Guy"),
        ],
    }
    annotated, summary = annotate_market_identity(
        market, _stats(), _roster_meta(), now=NOW, require_capture=True,
    )
    assert summary["rows_total"] == 3
    assert summary["rows_verified"] == 1
    assert summary["rows_contradictory"] == 1
    assert summary["rows_unknown"] == 1
    assert annotated["props"][0]["identity_eligible"] is True
    assert annotated["props"][1]["identity_status"] == CONTRADICTORY
    assert annotated["props"][2]["identity_eligible"] is False
    # El payload original no se mutó.
    assert "identity_status" not in market["props"][0]
    # declared player_team contradictorio no se sobrescribe con el equipo resuelto.
    annotated_declared, _ = annotate_market_identity(
        {"events": {MATCH: _event()}, "props": [_prop(player_team="BOS")]},
        _stats(), _roster_meta(), now=NOW,
    )
    assert annotated_declared["props"][0]["player_team"] == "BOS"
    assert annotated_declared["props"][0]["identity_status"] == CONTRADICTORY

    # El motor no debe producir ningún pick aunque exista player_stats, si la anotación no es verified.
    from models import hybrid_engine

    rejected_analysis = hybrid_engine.run_full_analysis(
        {"events": {MATCH: _event()}, "props": annotated["props"][1:]},
        _stats(), {}, {}, {}, 1_000_000,
    )
    assert rejected_analysis["tier_a"] == []
    assert rejected_analysis["tier_b"] == []
    assert rejected_analysis["tier_c"] == []
    reasons = {r["reason"] for r in rejected_analysis["funnel"]["reasons"]}
    assert any(r.startswith("identity_contradictory") for r in reasons)
    assert any(r.startswith("identity_unknown") for r in reasons)


# ---------------------------------------------------------------------------
# 2. Dedupe M0: oferta unica, par, oportunidad canonica, elegible y denominadores
# ---------------------------------------------------------------------------
def test_m0_dedupe_equivalent_threshold_preserves_refs_and_denominators():
    threshold = _prop(
        source_format="threshold_yes_no", line_label="21+", over_odds=1.9, under_odds=None,
        captured_at=(NOW - timedelta(minutes=1)).isoformat(),
    )
    other_house = _prop(bookmaker="Rushbet", over_odds=1.92, under_odds=1.94)
    other_rules = _prop(
        market="player_points", line=20.5, over_odds=1.85, under_odds=1.9,
        period="first_half", rules_signature="player_points|first_half",
        line_label="20.5", source_format="over_under",
    )
    wrong_push = _prop(
        source_format="threshold_yes_no", line_label="22+", over_odds=1.9, under_odds=None,
    )
    props = [ _prop(), threshold, other_house, other_rules, wrong_push ]
    market = {"events": {MATCH: _event()}, "props": props}
    injuries = {
        "official_report_at": NOW.isoformat(),
        "by_event": {MATCH: {"teams": {"MIN": "submitted", "LAL": "submitted"}}},
    }
    dedupe = dedupe_prop_offers(props)
    dup = dedupe["duplicates"]
    assert dup["raw_provider_rows"] == 5
    assert dup["unique_provider_offers"] == 4  # BetPlay1+threshold, Rushbet, other_rules, wrong_push
    assert dup["duplicate_groups"] == 1
    assert dup["duplicate_equivalent_rows"] == 1
    group = dup["groups"][0]
    assert group["source_row_indexes"] == [0, 1]
    assert group["source_rows"][1]["source_format"] == "threshold_yes_no"
    assert {r["row_index"] for r in group["source_rows"]} == {0, 1}
    assert group["conflict_reason"] is None
    offer = next(o for o in dedupe["offers"] if o["canonical_offer_id"] == group["offer_id"])
    assert offer["source_row_indexes"] == [0, 1]
    assert offer["duplicate_group_size"] == 2
    assert offer["rules_signature"] == "player_points|kambi_full_game_including_overtime"

    audit = audit_prop_pipeline(
        market, injuries, NOW,
        raw_market_data={"events": market["events"], "props": props},
        player_stats=_stats(), roster_meta=_roster_meta(),
    )
    counts = audit["counts"]
    assert counts["props_received_raw"] == 5
    assert counts["unique_provider_offers"] == 4
    assert counts["duplicate_equivalent_rows"] == 1
    assert counts["valid_two_sided"] == 3  # BetPlay, Rushbet y reglas distintas (first_half)
    assert counts["canonical_opportunities_total"] == 2  # reglas Kambi y reglas first_half
    assert counts["canonical_opportunities_with_valid_pair"] == 2
    units = audit["units"]
    assert units["raw_provider_rows"] == 5
    assert units["unique_provider_offers"] == 4
    assert units["valid_two_sided_pairs_by_bookmaker"]["BetPlay"] == 2
    assert units["valid_two_sided_pairs_by_bookmaker"]["Rushbet"] == 1
    legacy = units["coverage"]["raw_row_valid_pair_historical"]
    assert legacy["numerator"] == 3 and legacy["denominator"] == 5
    assert "14,9" in legacy["label"] or "filas crudas" in legacy["label"]
    primary = units["coverage"]["unique_offer_valid_pair"]
    assert primary["numerator"] == 3 and primary["denominator"] == 4
    assert units["coverage"]["by_bookmaker"]["BetPlay"]["unique_provider_offers"] == 3
    assert units["coverage"]["by_bookmaker"]["Rushbet"]["unique_provider_offers"] == 1
    # Los duplicados equivalentes no se cuentan como rechazos: cada oferta se procesa una vez.
    # La fila threshold equivalente se colapsó con over_under; solo wrong_push (label 22+ no
    # equivalente a línea 20.5) queda como one_sided, no dos filas.
    assert audit["exclusions"].get("one_sided", 0) == 1
    assert sum(audit["exclusions"].values()) == 1
    assert audit["m0"]["valid_two_sided"] == counts["valid_two_sided"]
    sample = audit["m0"]["sample_contracts"][0]
    assert sample["canonical_offer_id"]
    assert sample["source_row_indexes"] == [0, 1]
    assert sample["identity_status"] == VERIFIED

    # Reglas distintas no se deduplican entre sí y generan oportunidades canónicas separadas.
    canonical_keys = {
        (o.get("rules_signature"), o.get("bookmaker"))
        for o in dedupe["offers"]
    }
    assert ("player_points|first_half", "BetPlay") in canonical_keys
    assert ("player_points|kambi_full_game_including_overtime", "BetPlay") in canonical_keys
    assert ("player_points|kambi_full_game_including_overtime", "Rushbet") in canonical_keys


def test_identity_unverified_blocks_m0_and_keeps_identity_counts_separate():
    market = {"events": {MATCH: _event()}, "props": [_prop(player="Rival Player", canonical_player="Rival Player")]}
    injuries = {"official_report_at": NOW.isoformat(), "by_event": {MATCH: {"teams": {"MIN": "submitted", "LAL": "submitted"}}}}
    audit = audit_prop_pipeline(
        market, injuries, NOW, raw_market_data={"events": market["events"], "props": market["props"]},
        player_stats=_stats(), roster_meta=_roster_meta(),
    )
    assert audit["counts"]["valid_two_sided"] == 0
    assert audit["counts"]["identity_contradictory_offers"] == 1
    assert audit["exclusions"]["player_team_mismatch"] == 1
    assert audit["m0"]["sample_contracts"] == []


# ---------------------------------------------------------------------------
# 3. R8 temporal: conceptos separados, sin tolerancias para forzar acuerdo
# ---------------------------------------------------------------------------
def _nba_payloads(start="2026-12-17T02:30:00Z"):
    summary = {
        "meta": {"time": "2026-12-17T19:32:51Z"},
        "boxScoreSummary": {
            "gameId": "0022600380", "gameStatus": 3, "gameStatusText": "Final",
            "period": 4, "gameTimeUTC": start, "gameEt": "2026-12-16T21:30:00Z",
            "gameCode": "20261216/LALMIN", "homeTeamId": 1, "awayTeamId": 2,
            "homeTeam": {"teamId": 1, "teamTricode": "MIN"},
            "awayTeam": {"teamId": 2, "teamTricode": "LAL"},
        },
    }
    box = {
        "meta": {"time": "2026-12-17T19:32:51Z"},
        "boxScoreTraditional": {
            "gameId": "0022600380",
            "homeTeam": {
                "teamId": 1, "teamTricode": "MIN", "statistics": {"points": 20},
                "players": [
                    {"personId": 1, "firstName": "Test", "familyName": "Player", "comment": "",
                     "statistics": {"minutes": "30:00", "points": 20, "reboundsTotal": 5, "assists": 4, "threePointersMade": 2}},
                    {"personId": 3, "firstName": "Bench", "familyName": "Guy", "comment": "DNP",
                     "statistics": {"minutes": "", "points": 0, "reboundsTotal": 0, "assists": 0, "threePointersMade": 0}},
                ],
            },
            "awayTeam": {
                "teamId": 2, "teamTricode": "LAL", "statistics": {"points": 90},
                "players": [
                    {"personId": 2, "firstName": "Other", "familyName": "Player", "comment": "",
                     "statistics": {"minutes": "30:00", "points": 90, "reboundsTotal": 5, "assists": 4, "threePointersMade": 2}},
                ],
            },
        },
    }
    return summary, box


def _espn_payload(date="2026-12-17T02:47Z", wallclock="2026-12-17T02:47:38Z"):
    return {
        "header": {
            "id": "401910129", "timeValid": True,
            "competitions": [{
                "id": "401910129", "date": date, "timeValid": True,
                "status": {"period": 4, "type": {"name": "STATUS_FINAL", "state": "post", "completed": True}},
                "competitors": [
                    {"homeAway": "home", "team": {"id": "1", "displayName": "Minnesota Timberwolves", "abbreviation": "MIN"}, "score": "20"},
                    {"homeAway": "away", "team": {"id": "2", "displayName": "Los Angeles Lakers", "abbreviation": "LAL"}, "score": "90"},
                ],
            }],
        },
        "plays": [{"wallclock": wallclock}] if wallclock else [],
        "boxscore": {
            "players": [
                {"team": {"id": "1"}, "statistics": [{"labels": ["PTS", "REB", "AST", "3PT"], "athletes": [
                    {"athlete": {"id": "1", "displayName": "Test Player"}, "didNotPlay": False, "stats": ["20", "5", "4", "2"]},
                    {"athlete": {"id": "3", "displayName": "Bench Guy"}, "didNotPlay": True},
                ]}]},
                {"team": {"id": "2"}, "statistics": [{"labels": ["PTS", "REB", "AST", "3PT"], "athletes": [
                    {"athlete": {"id": "2", "displayName": "Other Player"}, "didNotPlay": False, "stats": ["90", "5", "4", "2"]},
                ]}]},
            ]
        },
    }


def test_r8_separates_provider_scheduled_actual_captured_and_reschedule_evidence():
    match_key = "LAL_vs_MIN_2026-12-16"
    nba_sum, nba_box = _nba_payloads()
    nba = normalize_nba_stats_final(
        nba_sum, nba_box, match_key, "0022600380",
        expected_start_time="2026-12-17T02:30:00Z", captured_at="2026-12-17T19:32:52+00:00",
    )
    espn = normalize_espn_summary(
        _espn_payload(), match_key, "401910129",
        expected_scheduled_start_time="2026-12-17T02:30:00Z",
        captured_at="2026-12-17T19:32:52+00:00",
    )
    assert nba["provider_start_time"] == "2026-12-17T02:30:00+00:00"
    assert nba["scheduled_start_time"] == "2026-12-17T02:30:00+00:00"
    assert nba["actual_start_time"] is None
    assert nba["provider_start_time_semantics"] == "scheduled"
    assert espn["start_time"] == "2026-12-17T02:47:00+00:00"
    assert espn["provider_start_time"] == "2026-12-17T02:47:00+00:00"
    assert espn["actual_start_time"] == "2026-12-17T02:47:38+00:00"
    assert espn["scheduled_start_time"] == "2026-12-17T02:30:00+00:00"
    assert espn["provider_start_time_semantics"] == "actual_start_minute"
    assert espn["captured_at"] == "2026-12-17T19:32:52+00:00"
    assert espn["reschedule_evidence"]["first_play_wallclock"] == "2026-12-17T02:47:38+00:00"
    comparison = compare_final_evidence(nba, espn)
    assert comparison["agree"] is True and comparison["differences"] == []
    temporal = comparison["identity"]["temporal"]
    assert temporal["provider_start_time"]["NBA"] != temporal["provider_start_time"]["ESPN"]
    assert temporal["scheduled_start_time"]["NBA"] == temporal["scheduled_start_time"]["ESPN"]
    assert temporal["actual_start_time"]["ESPN"] == "2026-12-17T02:47:38+00:00"
    assert temporal["reschedule_evidence"]["NBA"]["scheduled_start_time_mismatch"] is False

    # Sin evidencia de primer play, la hora ESPN no demuestra semántica "actual": review.
    espn_no_actual = normalize_espn_summary(
        _espn_payload(wallclock=None), match_key, "401910129",
        expected_scheduled_start_time="2026-12-17T02:30:00Z",
    )
    assert espn_no_actual["provider_start_time_semantics"] == "unresolved"
    assert compare_final_evidence(nba, espn_no_actual)["agree"] is False
    assert "start_time_semantics_unresolved" in compare_final_evidence(nba, espn_no_actual)["differences"]

    # Misma hora programada discrepante => review (no se amplía tolerancia).
    nba_late_schedule = copy.deepcopy(nba)
    nba_late_schedule["scheduled_start_time"] = "2026-12-17T02:35:00+00:00"
    nba_late_schedule["provider_start_time"] = "2026-12-17T02:35:00+00:00"
    discord = compare_final_evidence(nba_late_schedule, espn)
    assert discord["agree"] is False and "scheduled_start_time_mismatch" in discord["differences"]

    # Retraso evidenciado por actual_start_time: permitido si está ordenado y dentro del día deportivo.
    delayed = _espn_payload(date="2026-12-17T03:15Z", wallclock="2026-12-17T03:15:10Z")
    espn_delayed = normalize_espn_summary(
        delayed, match_key, "401910129", expected_scheduled_start_time="2026-12-17T02:30:00Z",
    )
    assert compare_final_evidence(nba, espn_delayed)["agree"] is True
    # Actual anterior a lo programado => review.
    early = _espn_payload(date="2026-12-17T02:20Z", wallclock="2026-12-17T02:20:05Z")
    espn_early = normalize_espn_summary(
        early, match_key, "401910129", expected_scheduled_start_time="2026-12-17T02:30:00Z",
    )
    assert compare_final_evidence(nba, espn_early)["agree"] is False
    assert "actual_start_before_scheduled" in compare_final_evidence(nba, espn_early)["differences"]

    # Evidencia de reprogramación: si la hora programada de la fuente NBA discrepa de la
    # agenda oficial, queda registrada y conserva review.
    nba_resched = normalize_nba_stats_final(
        nba_sum, nba_box, match_key, "0022600380",
        expected_start_time="2026-12-17T01:45:00Z",
    )
    assert nba_resched["reschedule_evidence"]["scheduled_start_time_mismatch"] is True
    assert compare_final_evidence(nba_resched, espn)["agree"] is False

    # Cruce de medianoche ET: el match_key deriva del horario programado, no de la hora real.
    midnight_match = "LAL_vs_MIN_2026-12-16"
    nba_mid = normalize_nba_stats_final(
        _nba_payloads(start="2026-12-17T04:55:00Z")[0],
        _nba_payloads(start="2026-12-17T04:55:00Z")[1],
        midnight_match, "0022600380", expected_start_time="2026-12-17T04:55:00Z",
    )
    espn_mid = normalize_espn_summary(
        _espn_payload(date="2026-12-17T05:10Z", wallclock="2026-12-17T05:10:20Z"),
        midnight_match, "401910129", expected_scheduled_start_time="2026-12-17T04:55:00Z",
    )
    assert espn_mid["match_key"] == midnight_match
    assert compare_final_evidence(nba_mid, espn_mid)["agree"] is True

    # Equipos/rivales equivocados o ambiguos se rechazan en identidad ESPN.
    wrong = _espn_payload()
    wrong["header"]["competitions"][0]["competitors"][0]["team"]["displayName"] = "Denver Nuggets"
    with pytest.raises(ValueError):
        normalize_espn_summary(wrong, match_key, "401910129")


# ---------------------------------------------------------------------------
# 4. Invalidación auditable separada, sin borrar ni reescribir filas
# ---------------------------------------------------------------------------
def _insert(db, table, **values):
    with db._transaction() as conn:
        cols = ",".join(values)
        marks = ",".join("?" for _ in values)
        conn.execute(f"INSERT INTO {table} ({cols}) VALUES ({marks})", tuple(values.values()))


def test_invalidation_is_separate_auditable_and_excluded_from_consumers(tmp_path):
    db = Database(str(tmp_path / "invalidation.sqlite"))
    fp = model_fingerprint()
    trial_started = datetime.now(timezone.utc) - timedelta(hours=1)
    with db._transaction() as conn:
        conn.execute(
            "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, 'experiment_seed', ?)",
            ((trial_started - timedelta(days=1)).isoformat(), json.dumps({"seed": True})),
        )
        seed_id = conn.execute("SELECT MAX(id) FROM snapshots").fetchone()[0]
        conn.execute(
            """INSERT INTO trial_run
               (id, started_at, ends_at, fingerprint, policy, model_fingerprint,
                experiment_id, status, data_snapshot_id)
               VALUES (1, ?, ?, ?, ?, ?, 'exp-phase13', 'open', ?)""",
            (trial_started.isoformat(), (trial_started + timedelta(days=13)).isoformat(),
             fp, config.MODEL_POLICY, fp, seed_id),
        )
    pick_start = datetime.now(timezone.utc) + timedelta(hours=6)
    analysis = {
        "summary": {"version": config.VERSION},
        "tier_a": [{
            "kind": "prop", "player": "Test Player", "match_key": MATCH,
            "market": "Puntos", "market_code": "player_points", "side": "over",
            "line": 20.5, "bookmaker": "BetPlay", "odds": 1.9,
            "start_time": pick_start.isoformat(),
            "model_probability": 0.65, "market_probability": 0.52,
            "push_probability": 0.0, "est_prob_pct": 65, "market_prob_pct": 52,
            "stats_prob_pct": 60, "needs_review": False, "market_style": "two_way",
            "bettable": True, "signal_status": "BETTABLE", "tier": "A",
            "identity_status": VERIFIED, "identity_evidence": {"source": "player_stats_snapshot"},
        }],
        "tier_b": [], "tier_c": [], "candidate_audit": [{
            "match_key": MATCH, "player": "Rejected Player", "player_key": "rejected player",
            "market_code": "player_points", "side": "over", "line": 10.5,
            "bookmaker": "BetPlay", "odds": 1.9, "raw_probability": 0.4,
            "calibrated_probability": 0.4, "reason": "below_threshold",
            "identity_status": UNKNOWN, "identity_reason": "roster_evidence_missing",
        }],
    }
    db.record_predictions(analysis, data_snapshot_id=seed_id, model_fingerprint=fp)
    pred_id = analysis["tier_a"][0]["prediction_id"]
    with db._transaction() as conn:
        conn.execute(
            "INSERT INTO prediction_results (prediction_id, actual_value, result, settled_at, source) VALUES (?,?,?,?,?)",
            (pred_id, 25.0, "WON", (NOW + timedelta(minutes=5)).isoformat(), "NBA"),
        )
    conn = db._connect()
    try:
        before_pred = dict(conn.execute("SELECT * FROM predictions WHERE id=?", (pred_id,)).fetchone())
        before_obs = [dict(r) for r in conn.execute("SELECT * FROM prediction_observations ORDER BY id").fetchall()]
    finally:
        conn.close()
    obs_id = before_obs[0]["id"]
    assert before_pred["experiment_id"] == "exp-phase13"
    before_validation = db.get_prediction_validation()
    assert before_validation["n"] == 1

    result = db.invalidate_prediction_rows(
        "prediction", [pred_id], "identidad contradictoria auditada",
        evidence={"policy": "player_team_identity_exact_v1", "reason": "player_team_mismatch"},
        invalidated_at=NOW, actor="phase13_audit", model_fingerprint=fp,
    )
    assert result["invalidated"] == 1 and result["original_rows_deleted"] == 0
    obs_result = db.invalidate_prediction_rows(
        "observation", [obs_id], "diagnóstico inválido auditado",
        evidence={"identity_status": "unknown"}, invalidated_at=NOW,
    )
    assert obs_result["invalidated"] == 1
    # Idempotente, motivo obligatorio y no permite targets inexistentes.
    again = db.invalidate_prediction_rows("prediction", [pred_id], "otra vez", invalidated_at=NOW)
    assert again["invalidated"] == 0 and again["already_invalidated"] == 1
    with pytest.raises(ValueError):
        db.invalidate_prediction_rows("prediction", [pred_id], " ", invalidated_at=NOW)
    with pytest.raises(ValueError):
        db.invalidate_prediction_rows("prediction", ["missing-id"], "x", invalidated_at=NOW)

    conn = db._connect()
    try:
        # Filas originales intactas; invalidación separada append-only e inmutable.
        assert dict(conn.execute("SELECT * FROM predictions WHERE id=?", (pred_id,)).fetchone()) == before_pred
        assert [dict(r) for r in conn.execute("SELECT * FROM prediction_observations ORDER BY id").fetchall()] == before_obs
        rows = db.list_prediction_invalidations()
        assert len(rows) == 2
        assert rows[0]["target_id"] == pred_id and rows[0]["reason"] == "identidad contradictoria auditada"
        assert rows[0]["evidence"]["reason"] == "player_team_mismatch"
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE prediction_invalidations SET reason='tampered'")
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM prediction_invalidations")
        conn.rollback()
    finally:
        conn.close()

    # Consumidores/reportes excluyen las filas invalidadas.
    validation = db.get_prediction_validation()
    assert validation["n"] == 0
    assert validation["invalidated_predictions_excluded"] == 1
    assert validation["invalidated_observations_excluded"] == 1
    listed = db.get_prediction_observations(include_invalidated=False)
    assert listed == []
    all_obs = db.get_prediction_observations(include_invalidated=True)
    assert all_obs[0]["invalidated"] is True
    report = build_prospective_readiness_report(
        db.db_path, now=NOW + timedelta(minutes=1), bootstrap_samples=10,
    )
    # La observación invalidada no aparece en el agregado de observaciones del reporte.
    obs_summary = report.get("observations") or report.get("observation_summary") or {}
    if isinstance(obs_summary, dict) and "total" in obs_summary:
        assert obs_summary["total"] == 0
    audit = db.get_calibration_audit(now=NOW)
    assert audit["segments"]["accepted"]["n"] == 0
    assert audit["rejections"]["predictions_total"] == 0
    assert audit["rejections"]["observations_total"] == 0


# ---------------------------------------------------------------------------
# 5. Refresh: rechazos de identidad trazables y duplicados no contados dos veces
# ---------------------------------------------------------------------------
def test_perform_refresh_identity_rejections_payload_lineage_and_no_duplicate_counts(tmp_path, monkeypatch):
    from api import server
    from collectors import schedule_consensus
    from zoneinfo import ZoneInfo

    now = datetime.now(timezone.utc)
    start_dt = now + timedelta(hours=4)
    match_date = start_dt.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    match_key = f"LAL_vs_MIN_{match_date}"
    other_key = f"BOS_vs_DEN_{match_date}"
    db = Database(str(tmp_path / "refresh-phase13.sqlite"))
    monkeypatch.setattr(server, "db", db)
    stats = _stats()
    stats["test player"]["game_logs"] = {
        "player_points": [20, 21, 22, 23, 24, 25, 20, 21, 22, 23, 24, 25],
        "player_rebounds": [5, 6, 5, 7, 6, 5, 6, 5, 6, 5, 6, 5],
        "player_assists": [4, 5, 4, 5, 4, 5, 4, 5, 4, 5, 4, 5],
        "player_threes": [2, 2, 1, 3, 2, 2, 1, 3, 2, 2, 1, 3],
        "player_pra": [29, 32, 31, 35, 34, 35, 30, 31, 32, 33, 34, 35],
    }
    stats["test player"]["minutes_logs"] = [32, 33, 31, 34, 32, 33, 31, 35, 32, 34, 33, 32]
    stats["test player"]["volume_logs"] = {"fg3a": [5, 6, 4, 7, 5, 6, 5, 6, 4, 7, 5, 6]}
    stats["test player"]["season"] = {"player_points": 22.0, "player_rebounds": 5.5,
                                      "player_assists": 4.5, "player_threes": 2.0, "player_pra": 32.0}
    stats["test player"]["min_season"] = 30.0
    stats["test player"]["gp"] = 12
    with db._transaction() as conn:
        for kind, payload in {
            "player_stats": stats,
            "team_metrics": {"MIN": {"pace": 100.0, "def_rtg": 108.0}, "LAL": {"pace": 101.0, "def_rtg": 110.0}},
            "player_std": {"test player": {"std": 5.0, "n": 12}},
        }.items():
            conn.execute(
                "INSERT INTO snapshots (created_at, kind, payload_json) VALUES (?, ?, ?)",
                (now.isoformat(), kind, json.dumps(payload)),
            )
    start = start_dt.isoformat()
    raw = {
        "events": {
            match_key: {"start_time": start, "home_abbr": "MIN", "away_abbr": "LAL", "game_state": "pre"},
            other_key: {"start_time": start, "home_abbr": "DEN", "away_abbr": "BOS", "game_state": "pre"},
        },
        "props": [
            # Representación over_under y threshold equivalente para la misma oferta.
            _prop(match_key=match_key, home_abbr="MIN", away_abbr="LAL",
                  player="Test Player", canonical_player="Test Player",
                  captured_at=now.isoformat(), start_time=start),
            _prop(match_key=match_key, home_abbr="MIN", away_abbr="LAL",
                  player="Test Player", canonical_player="Test Player",
                  captured_at=(now + timedelta(seconds=1)).isoformat(), start_time=start,
                  source_format="threshold_yes_no", line_label="21+", under_odds=None),
            # Jugador de otro equipo (identidad contradictoria).
            _prop(match_key=match_key, home_abbr="MIN", away_abbr="LAL",
                  player="Rival Player", canonical_player="Rival Player",
                  captured_at=now.isoformat(), start_time=start),
            # Disponibilidad excluida.
            _prop(match_key=other_key, home_abbr="DEN", away_abbr="BOS",
                  player="Other Player", canonical_player="Other Player",
                  captured_at=now.isoformat(), start_time=start),
        ],
        "markets": [], "book_counts": {}, "errors": {}, "scraper_stats": {},
    }
    monkeypatch.setattr(server, "fetch_all_colombia", lambda **kwargs: copy.deepcopy(raw))
    monkeypatch.setattr(server, "fetch_nba_injuries", lambda **kwargs: {"by_player": {}, "by_team": {}})
    import collectors.availability as avail_mod
    monkeypatch.setattr(avail_mod, "enrich_availability", lambda injuries, player_stats, events: {
        **injuries, "official_report_at": now.isoformat(),
        "by_event": {
            match_key: {"teams": {"MIN": "submitted", "LAL": "submitted"}, "by_team": {"MIN": [], "LAL": []}},
            other_key: {"teams": {"BOS": "submitted", "DEN": "not_submitted"}, "by_team": {}},
        },
    })
    monkeypatch.setattr(avail_mod, "enrich_schedule", lambda data, now=None: data)
    monkeypatch.setattr(server, "fetch_back_to_back_teams", lambda *args, **kwargs: {"team_b2b_type": {}, "team_b2b_by_date": {}})
    monkeypatch.setattr(schedule_consensus, "fetch_schedule", lambda db: {"games": []})
    monkeypatch.setattr(schedule_consensus, "reconcile_schedule", lambda data, official: data)
    scope_day = "today" if start_dt.astimezone(ZoneInfo("America/Bogota")).date() == now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    result = server.perform_refresh(False, scope_day=scope_day)
    assert result["ok"] is True
    conn = db._connect()
    try:
        raw_snap = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='colombia_raw' ORDER BY id LIMIT 1"
        ).fetchone()[0])
        input_snap = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='colombia_input' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0])
        assert len(raw_snap["props"]) == 4
        assert len(input_snap["props"]) == 4
        assert all("identity_status" in p for p in input_snap["props"])
        assert input_snap["props"][2]["identity_status"] == CONTRADICTORY
        assert input_snap["props"][2]["identity_reason"] == "player_team_mismatch"
        # La oferta duplicada se colapsó y no generó dos observaciones/predicciones.
        observations = [dict(r) for r in conn.execute("SELECT * FROM prediction_observations ORDER BY id").fetchall()]
        assert not any(o["player_key"] == "test player" and o["reject_reason"] == "one_sided" for o in observations)
        rejected_identity = [o for o in observations if o["player"] == "Rival Player"]
        assert len(rejected_identity) == 1
        payload = json.loads(rejected_identity[0]["payload_json"])
        assert rejected_identity[0]["reject_reason"] == "identity_contradictory:player_team_mismatch"
        assert payload["identity_reason"] == "player_team_mismatch"
        assert payload["canonical_offer_id"]
        assert payload["source_row_indexes"] and payload["source_rows"]
        # La oferta de disponibilidad excluida también conserva motivo/payload.
        rejected_avail = [o for o in observations if o["player"] == "Other Player"]
        assert len(rejected_avail) == 1 and rejected_avail[0]["reject_reason"].startswith("availability:")
        assert len([p for p in observations if p["player"] == "Rival Player"]) == 1
        # Linaje de predicciones contiene metadatos de identidad y dedupe.
        saved_picks = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='picks' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0])
        pred_count = conn.execute("SELECT COUNT(*) FROM predictions").fetchone()[0]
        assert pred_count >= 1, json.dumps({
            "tiers": {k: len(saved_picks.get(k) or []) for k in ("tier_a", "tier_b", "tier_c")},
            "funnel_reasons": (saved_picks.get("summary") or {}).get("funnel", {}).get("reasons"),
            "props_count": (saved_picks.get("summary") or {}).get("props_count"),
            "blocked": (saved_picks.get("summary") or {}).get("blocked_reason"),
            "candidate_audit": (saved_picks.get("candidate_audit") or [])[:3],
        }, ensure_ascii=False, default=str)[:3000]
        lineage = conn.execute(
            "SELECT metadata_json FROM prediction_lineage WHERE role='colombia_market_input' LIMIT 1"
        ).fetchone()
        meta = json.loads(lineage[0])
        assert meta["identity_policy"] == "player_team_identity_exact_v1"
        assert meta["raw_provider_rows"] == 4 and meta["unique_provider_offers"] == 3
        assert meta["duplicate_equivalent_rows"] == 1
        saved_picks = json.loads(conn.execute(
            "SELECT payload_json FROM snapshots WHERE kind='picks' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0])
        funnel = saved_picks["summary"]["props_funnel"]
        assert funnel["counts"]["props_received_raw"] == 4
        assert funnel["counts"]["unique_provider_offers"] == 3
        assert funnel["counts"]["duplicate_equivalent_rows"] == 1
        assert funnel["identity"]["unique_offers_verified"] == 1
        assert funnel["identity"]["unique_offers_contradictory"] == 2
        assert saved_picks["summary"]["identity_summary"]["rows_verified"] == 2
        assert saved_picks["summary"]["identity_summary"]["rows_contradictory"] == 2
        assert conn.execute("SELECT COUNT(*) FROM trial_run").fetchone()[0] == 0
    finally:
        conn.close()
