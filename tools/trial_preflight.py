"""Read-only preflight for a prospective frozen NBA trial.

This module never imports ``api.server``, never creates or migrates a SQLite
database and never starts a trial.  It inspects an explicitly selected DB with
``mode=ro`` + ``PRAGMA query_only=ON`` and emits a JSON/Markdown report with
separate local-infrastructure and real-provider checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional, Sequence, Tuple
from urllib.parse import quote
from zoneinfo import ZoneInfo

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import config
from storage.baseline import validate_baseline_compatibility
from storage.trial import classify_trial_state, is_legacy_unidentified, trial_identity_status
from utils.availability_policy import assess_availability_coverage
from utils.model_identity import model_fingerprint
from utils.prop_pipeline import audit_prop_pipeline

REPORT_VERSION = "1.0"
PREFLIGHT_MAX_AGE_SECONDS = 900
LOCAL_CATEGORY = "local_infrastructure"
PROVIDER_CATEGORY = "real_providers"
REQUIRED_LINEAGE_ROLES = (
    "colombia_raw_provider",
    "colombia_market_input",
    "player_stats",
    "team_metrics",
    "player_std",
    "injuries",
    "b2b",
    "analysis_context",
)
REQUIRED_TABLES = (
    "snapshots",
    "colombia_raw",
    "trial_run",
    "trial_history",
    "predictions",
    "prediction_results",
    "prediction_observations",
    "prediction_lineage",
    "prediction_invalidations",
    "prediction_observation_results",
    "result_games",
    "result_evidence",
    "result_raw_evidence",
    "legacy_trial_archive",
    "bets",
    "bankroll_state",
    "odds_history",
)
REQUIRED_COLUMNS = {
    "trial_run": {
        "started_at", "ends_at", "fingerprint", "policy", "model_fingerprint",
        "experiment_id", "status", "closed_at", "close_reason", "prediction_count",
        "data_snapshot_id", "preflight_report_sha256", "preflight_generated_at",
        "preflight_snapshot_id", "activation_reason", "activated_at",
        "close_kind", "legacy_archive_snapshot_id",
    },
    "predictions": {
        "id", "issued_at", "start_time", "model_fingerprint", "experiment_id",
        "data_snapshot_id", "eligible", "p_model",
    },
    "prediction_observations": {"id", "issued_at", "experiment_id", "model_fingerprint"},
    "prediction_invalidations": {
        "target_type", "target_id", "invalidated_at", "reason", "policy", "evidence_json",
    },
    "prediction_lineage": {
        "prediction_id", "snapshot_id", "role", "provider", "captured_at",
        "issued_at", "transformation", "model_fingerprint", "payload_sha256",
    },
    "result_games": {"match_key", "payload_json", "digest", "confirmed", "state", "sources_json"},
    "result_evidence": {"match_key", "source", "game_id", "observed_at", "payload_sha256"},
    "result_raw_evidence": {
        "match_key", "source", "game_id", "endpoint", "captured_at", "payload_sha256", "payload_json",
    },
    "legacy_trial_archive": {
        "source_table", "source_row_id", "archive_label", "identity_status",
        "original_row_json", "original_row_sha256", "closed_at", "close_reason",
        "closure_snapshot_id",
    },
}
REQUIRED_TRIGGERS = (
    "predictions_no_update",
    "predictions_no_delete",
    "prediction_lineage_no_update",
    "prediction_lineage_no_delete",
    "snapshots_seed_no_update",
    "snapshots_protected_no_delete",
    "result_evidence_no_update",
    "result_evidence_no_delete",
    "result_raw_evidence_no_update",
    "result_raw_evidence_no_delete",
    "legacy_trial_archive_no_update",
    "legacy_trial_archive_no_delete",
    "prediction_observation_results_no_update",
    "prediction_observation_results_no_delete",
    "prediction_invalidations_no_update",
    "prediction_invalidations_no_delete",
)
PROTOCOL_THRESHOLDS = {
    "emission_days": 14,
    "min_confirmed_results": 250,
    "min_match_days": 14,
    "min_coverage_pct": 98.0,
}


def canonical_report_sha256(report: Mapping[str, Any]) -> str:
    raw = json.dumps(report, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _as_utc(value: Any) -> datetime:
    parsed = _parse_ts(value)
    if parsed is None:
        raise ValueError("Timestamp UTC inválido")
    return parsed


def _finite_float(value: Any) -> Optional[float]:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _file_sha256(path: Path) -> Optional[str]:
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _check(check_id: str, category: str, status: str, reason: Optional[str],
           details: Optional[Mapping[str, Any]] = None, *, required: bool = True) -> Dict[str, Any]:
    return {
        "id": check_id,
        "category": category,
        "required": bool(required),
        "status": status,
        "ok": status == "passed",
        "reason": reason,
        "details": dict(details or {}),
    }


def _open_readonly(path: Path) -> sqlite3.Connection:
    uri = f"file:{quote(path.as_posix(), safe='/:')}?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA query_only=ON")
    return conn


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
    }


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}
    except sqlite3.Error:
        return set()


def _triggers(conn: sqlite3.Connection) -> set[str]:
    return {
        str(row[0]) for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='trigger'"
        ).fetchall()
    }


def _latest_snapshot(conn: sqlite3.Connection, kind: str) -> Optional[Dict[str, Any]]:
    if "snapshots" not in _tables(conn):
        return None
    row = conn.execute(
        "SELECT id, created_at, kind, payload_json FROM snapshots "
        "WHERE kind=? ORDER BY id DESC LIMIT 1",
        (kind,),
    ).fetchone()
    if row is None:
        return None
    payload_json = row["payload_json"]
    try:
        parsed = json.loads(payload_json)
        parse_error = False
    except (TypeError, ValueError):
        parsed = None
        parse_error = True
    return {
        "id": int(row["id"]),
        "created_at": row["created_at"],
        "kind": row["kind"],
        "data": parsed,
        "payload_json": payload_json,
        "parse_error": parse_error,
    }


def _snapshot_status(
    snapshot: Optional[Mapping[str, Any]],
    *,
    now: datetime,
    max_age_seconds: float,
    validate: Optional[Callable[[Any], Tuple[str, Optional[str]]]] = None,
) -> Dict[str, Any]:
    if snapshot is None:
        return {"status": "missing", "reason": "snapshot_missing", "snapshot_id": None,
                "created_at": None, "age_seconds": None}
    created = _parse_ts(snapshot.get("created_at"))
    base = {"snapshot_id": snapshot.get("id"), "created_at": snapshot.get("created_at"),
            "age_seconds": None}
    if created is None:
        return {**base, "status": "error", "reason": "snapshot_timestamp_invalid"}
    age = (now - created).total_seconds()
    base["age_seconds"] = round(age, 2)
    if age < -300:
        return {**base, "status": "error", "reason": "snapshot_timestamp_in_future"}
    if age > max_age_seconds:
        return {**base, "status": "stale", "reason": "snapshot_older_than_ttl"}
    if snapshot.get("parse_error"):
        return {**base, "status": "error", "reason": "payload_json_invalid"}
    data = snapshot.get("data")
    if validate is None:
        if isinstance(data, dict) and data.get("error"):
            return {**base, "status": "error", "reason": "provider_error"}
        if not isinstance(data, (dict, list)) or not data:
            return {**base, "status": "missing", "reason": "empty_payload"}
        return {**base, "status": "ok", "reason": None}
    status, reason = validate(data)
    return {**base, "status": status, "reason": reason}


def _validate_dict_nonempty(data: Any) -> Tuple[str, Optional[str]]:
    if not isinstance(data, dict):
        return "error", "payload_not_dict"
    if data.get("error"):
        return "error", "provider_error"
    if not data:
        return "missing", "empty_payload"
    return "ok", None


def _validate_market_snapshot(data: Any) -> Tuple[str, Optional[str]]:
    if not isinstance(data, dict):
        return "error", "payload_not_dict"
    if data.get("error"):
        return "error", "provider_error"
    if not (data.get("events") or data.get("props") or data.get("markets")):
        return "missing", "empty_market_payload"
    return "ok", None


def _availability_status(
    snapshot: Optional[Mapping[str, Any]],
    now: datetime,
    market_snapshot: Optional[Mapping[str, Any]] = None,
) -> Dict[str, Any]:
    """Event-scoped R7 availability coverage (partial report excludes only affected events).

    Missing/not submitted team reports remain unknown and never healthy. The
    check passes only when the official report is fresh/valid and at least one
    reported event has BOTH teams explicitly submitted; excluded events are
    reported explicitly and are not counted as healthy or silently eligible.
    """
    if snapshot is None:
        return {"status": "missing", "reason": "snapshot_missing", "snapshot_id": None,
                "official_report_at": None, "coverage": {}}
    data = snapshot.get("data")
    base = {
        "snapshot_id": snapshot.get("id"),
        "created_at": snapshot.get("created_at"),
        "official_report_at": None,
    }
    if snapshot.get("parse_error") or not isinstance(data, dict):
        return {**base, "status": "error", "reason": "payload_invalid", "coverage": {}}
    market_data = market_snapshot.get("data") if isinstance(market_snapshot, Mapping) and not market_snapshot.get("parse_error") else {}
    coverage = assess_availability_coverage(
        market_data if isinstance(market_data, dict) else {},
        data,
        now,
    )
    status = coverage.get("status") or "error"
    if status not in ("ok", "not_submitted", "stale", "error", "missing"):
        status = "error"
    result = {
        **base,
        "status": status,
        "reason": coverage.get("reason"),
        "official_report_at": coverage.get("official_report_at") or base.get("official_report_at"),
        "age_minutes": coverage.get("report_age_minutes"),
        "policy": coverage.get("policy"),
        "coverage": {
            "policy": coverage.get("policy"),
            "official_report_status": coverage.get("official_report_status"),
            "official_report_reason": coverage.get("official_report_reason"),
            "official_report_at": coverage.get("official_report_at"),
            "report_age_minutes": coverage.get("report_age_minutes"),
            "reported_events": coverage.get("reported_events"),
            "report_events_total": coverage.get("report_events_total"),
            "report_events_eligible": coverage.get("report_events_eligible"),
            "report_events_excluded": coverage.get("report_events_excluded"),
            "report_eligible_event_keys": coverage.get("report_eligible_event_keys"),
            "report_excluded_event_keys": coverage.get("report_excluded_event_keys"),
            "team_cells": coverage.get("team_cells"),
            "eligible_teams": coverage.get("eligible_teams"),
            "excluded_teams": coverage.get("excluded_teams"),
            "market_events_total": coverage.get("market_events_total"),
            "market_events_eligible": coverage.get("market_events_eligible"),
            "market_events_excluded": coverage.get("market_events_excluded"),
            "excluded_market_by_reason": coverage.get("excluded_market_by_reason"),
            "opportunities_total": coverage.get("opportunities_total"),
            "opportunities_eligible": coverage.get("opportunities_eligible"),
            "opportunities_excluded": coverage.get("opportunities_excluded"),
            "opportunity_exclusion_reasons": coverage.get("opportunity_exclusion_reasons"),
            "coverage_note": coverage.get("coverage_note"),
        },
    }
    return result


def _source_checks(conn: sqlite3.Connection, now: datetime) -> Dict[str, Any]:
    market_ttl = max(
        float(getattr(config, "QUOTE_MAX_AGE_MIN", 30)),
        float(getattr(config, "PICKS_MAX_AGE_MIN", 30)),
    ) * 60.0
    stats_ttl = float(getattr(config, "STATS_TTL_HOURS", 6)) * 3600.0
    latest_market = _latest_snapshot(conn, "colombia_raw")
    latest_stats = _latest_snapshot(conn, "player_stats")
    latest_team = _latest_snapshot(conn, "team_metrics")
    latest_std = _latest_snapshot(conn, "player_std")
    latest_injuries = _latest_snapshot(conn, "injuries")
    latest_b2b = _latest_snapshot(conn, "b2b")
    sources = {
        "colombia_raw": _snapshot_status(
            latest_market, now=now, max_age_seconds=market_ttl, validate=_validate_market_snapshot,
        ),
        "player_stats": _snapshot_status(
            latest_stats, now=now, max_age_seconds=stats_ttl, validate=_validate_dict_nonempty,
        ),
        "team_metrics": _snapshot_status(
            latest_team, now=now, max_age_seconds=stats_ttl, validate=_validate_dict_nonempty,
        ),
        "player_std": _snapshot_status(
            latest_std, now=now, max_age_seconds=stats_ttl, validate=_validate_dict_nonempty,
        ),
        "injuries": _snapshot_status(
            latest_injuries, now=now, max_age_seconds=stats_ttl, validate=_validate_dict_nonempty,
        ),
        "availability": _availability_status(latest_injuries, now, latest_market),
        "b2b": _snapshot_status(
            latest_b2b, now=now, max_age_seconds=stats_ttl, validate=_validate_dict_nonempty,
        ),
    }
    failed = [f"{name}:{info['status']}" for name, info in sources.items() if info["status"] != "ok"]
    return {
        "passed": not failed,
        "status": "passed" if not failed else "blocked",
        "reason": None if not failed else "sources_not_ready:" + ",".join(failed),
        "sources": sources,
    }


def _m0_check(conn: sqlite3.Connection, now: datetime) -> Dict[str, Any]:
    """Pregame two-sided no-vig M0 evidence with explicit discard reasons.

    Live props are excluded from M0 evidence (never counted as pregame
    evidence). Availability-excluded events are excluded under R7. Identity
    requires the latest player_stats snapshot with exact canonical-name match
    and temporal validity. Duplicate provider rows are collapsed only when
    equivalent; M0 coverage uses unique offers as denominator (raw-row coverage
    is reported separately as historical reference).
    """
    snapshot = _latest_snapshot(conn, "colombia_raw")
    empty = {
        "snapshot_id": None, "snapshot_created_at": None, "total_contracts": 0,
        "raw_total_contracts": 0, "unique_provider_offers": 0,
        "duplicate_equivalent_rows": 0,
        "valid_two_sided": 0, "one_sided": 0, "missing_odds": 0,
        "invalid_odds": 0, "missing_line": 0, "missing_bookmaker": 0,
        "timestamp_missing_or_invalid": 0, "timestamp_after_emission": 0,
        "timestamp_after_start": 0, "live_excluded": 0, "pregame_props": 0,
        "pregame_eligible": 0, "availability_excluded_pregame": 0,
        "identity_verified_offers": 0, "identity_contradictory_offers": 0,
        "identity_unknown_offers": 0,
        "canonical_opportunities_total": 0,
        "canonical_opportunities_eligible": 0,
        "canonical_opportunities_with_valid_pair": 0,
        "coverage_pct": 0.0, "total_coverage_pct": 0.0,
        "coverage_pct_raw_rows_legacy": 0.0,
    }
    if snapshot is None:
        return {"passed": False, "status": "blocked", "reason": "market_snapshot_missing",
                "details": {**empty, "pipeline": None}}
    if snapshot.get("parse_error") or not isinstance(snapshot.get("data"), dict):
        return {"passed": False, "status": "blocked", "reason": "market_payload_invalid",
                "details": {**empty, "pipeline": None}}
    payload = snapshot["data"]
    injuries_snapshot = _latest_snapshot(conn, "injuries")
    injuries_data = injuries_snapshot.get("data") if injuries_snapshot and not injuries_snapshot.get("parse_error") else {}
    player_stats_snapshot = _latest_snapshot(conn, "player_stats")
    player_stats_data = (
        player_stats_snapshot.get("data")
        if player_stats_snapshot and not player_stats_snapshot.get("parse_error")
        and isinstance(player_stats_snapshot.get("data"), dict)
        else None
    )
    roster_meta = None
    if player_stats_snapshot is not None:
        roster_meta = {
            "snapshot_id": player_stats_snapshot.get("id"),
            "captured_at": player_stats_snapshot.get("created_at"),
            "source": "player_stats_snapshot",
        }
    pipeline = audit_prop_pipeline(
        payload,
        injuries_data if isinstance(injuries_data, dict) else {},
        now,
        player_stats=player_stats_data,
        roster_meta=roster_meta,
    )
    counts = pipeline.get("counts") or {}
    evidence = pipeline.get("m0_evidence_counts") or {}
    exclusions = pipeline.get("exclusions") or {}
    units = pipeline.get("units") or {}
    pregame = int(counts.get("pregame_candidates") or 0)
    eligible = int(counts.get("availability_eligible_pregame") or 0)
    live_excluded = int(counts.get("live_excluded") or 0)
    valid = int(counts.get("valid_two_sided") or 0)
    availability_excluded = 0
    for key, value in exclusions.items():
        if str(key).startswith("availability_"):
            availability_excluded += int(value or 0)
    details = {
        **empty,
        "snapshot_id": snapshot.get("id"),
        "snapshot_created_at": snapshot.get("created_at"),
        "emission_cutoff_utc": now.isoformat(),
        "player_stats_snapshot_id": roster_meta.get("snapshot_id") if roster_meta else None,
        "player_stats_captured_at": roster_meta.get("captured_at") if roster_meta else None,
        "total_contracts": int(evidence.get("unique_provider_offers") or evidence.get("total_contracts") or 0),
        "raw_total_contracts": int(evidence.get("raw_total_contracts") or len(payload.get("props") or [])),
        "unique_provider_offers": int(counts.get("unique_provider_offers") or evidence.get("unique_provider_offers") or 0),
        "duplicate_equivalent_rows": int(counts.get("duplicate_equivalent_rows") or 0),
        "valid_two_sided": valid,
        "one_sided": int(evidence.get("one_sided") or 0),
        "missing_odds": int(evidence.get("missing_odds") or 0),
        "invalid_odds": int(evidence.get("invalid_odds") or 0),
        "missing_line": int(evidence.get("missing_line") or 0),
        "missing_bookmaker": int(evidence.get("missing_bookmaker") or 0),
        "timestamp_missing_or_invalid": int(evidence.get("timestamp_missing_or_invalid") or 0),
        "timestamp_after_emission": int(evidence.get("timestamp_after_emission") or 0),
        "timestamp_after_start": int(evidence.get("timestamp_after_start") or 0),
        "live_excluded": live_excluded,
        "pregame_props": pregame,
        "availability_eligible_pregame": eligible,
        "availability_excluded_pregame": availability_excluded,
        "pregame_eligible": eligible,
        "identity_verified_offers": int(counts.get("identity_verified_offers") or 0),
        "identity_contradictory_offers": int(counts.get("identity_contradictory_offers") or 0),
        "identity_unknown_offers": int(counts.get("identity_unknown_offers") or 0),
        "canonical_opportunities_total": int(counts.get("canonical_opportunities_total") or 0),
        "canonical_opportunities_eligible": int(counts.get("canonical_opportunities_eligible") or 0),
        "canonical_opportunities_with_valid_pair": int(counts.get("canonical_opportunities_with_valid_pair") or 0),
        "coverage_pct": float(evidence.get("coverage_pct") or 0.0),
        "total_coverage_pct": float((pipeline.get("m0") or {}).get("coverage_pct_of_total") or 0.0),
        "coverage_pct_raw_rows_legacy": float((pipeline.get("m0") or {}).get("coverage_pct_of_raw_rows_legacy") or 0.0),
        "pipeline": {
            "policy": pipeline.get("policy"),
            "identity_policy": pipeline.get("identity_policy"),
            "counts": counts,
            "exclusions": exclusions,
            "identity": pipeline.get("identity"),
            "dedupe": {k: v for k, v in (pipeline.get("dedupe") or {}).items() if k != "groups"},
            "units": units,
            "m0": pipeline.get("m0"),
            "events": pipeline.get("events"),
        },
    }
    if valid > 0:
        return {"passed": True, "status": "passed", "reason": None, "details": details}
    total = int(details["total_contracts"])
    identity_counts = pipeline.get("identity") or {}
    if total == 0:
        reason = "no_props_in_market_snapshot"
    elif pregame == 0:
        reason = "no_pregame_props"
    elif eligible == 0:
        reason = "no_availability_eligible_pregame_props"
    elif int(identity_counts.get("unique_offers_contradictory") or 0) or int(
        identity_counts.get("unique_offers_unknown") or 0
    ):
        reason = "market_identity_unverified"
    elif details["timestamp_after_emission"]:
        reason = "market_quote_timestamp_after_emission"
    elif details["timestamp_after_start"]:
        reason = "market_quote_timestamp_after_start"
    elif details["one_sided"]:
        reason = "market_one_sided_only"
    elif details["missing_odds"]:
        reason = "market_odds_missing"
    elif details["invalid_odds"]:
        reason = "market_odds_invalid"
    elif details["missing_line"]:
        reason = "market_line_missing"
    elif details["missing_bookmaker"]:
        reason = "market_provider_missing"
    elif details["timestamp_missing_or_invalid"]:
        reason = "market_quote_timestamp_missing_or_invalid"
    else:
        reason = "no_valid_two_sided_m0_market_evidence"
    return {"passed": False, "status": "blocked", "reason": reason, "details": details}


def _default_live_probe(now: datetime, *, timeout: float = 6.0) -> Dict[str, Any]:
    """Read-only live R8 probe: official NBA Stats V3 + ESPN recent final.

    Never writes snapshots/DB. Both sources are independent providers
    (stats.nba.com official NBA summary/boxscore and ESPN scoreboard/summary);
    identity, final score and player boxscore must agree. Network or provider
    failures are reported as unverified/blocked without exposing tokens or raw
    payloads.
    """
    result: Dict[str, Any] = {
        "verification_mode": "live",
        "read_only": True,
        "verified": False,
        "sources": {
            "NBA": {"available": False, "final": False, "identity_valid": False},
            "ESPN": {"available": False, "final": False, "identity_valid": False},
        },
        "comparison": {"comparable": False, "agree": False, "differences": []},
        "recent_final": None,
        "reason": None,
    }
    try:
        from utils.rate_limiter import http_get_json
        from collectors.results import (
            ESPN_BASE, ESPN_RESULT_PROVIDER, NBA_STATS_PROVIDER, _espn_identity,
            fetch_nba_final_candidate, fetch_nba_schedule_games, normalize_espn_summary,
        )
        from storage.settlement import compare_final_evidence

        def get_json(url: str) -> Dict[str, Any]:
            return http_get_json(url, timeout=timeout, retries=0).data

        games = fetch_nba_schedule_games(timeout=max(10.0, timeout + 10.0))
        candidates = []
        for game in games:
            start = _parse_ts(game.get("start_time"))
            if not start or start > now - timedelta(minutes=90):
                continue
            if game.get("postponed") or game.get("game_state") != "post":
                continue
            if not str(game.get("nba_game_id") or "").isdigit():
                continue
            candidates.append((start, game))
        if not candidates:
            result["reason"] = "no_recent_final_game_in_provider_schedule"
            return result
        # Bounded retry across a few recent candidates: the newest scheduled
        # game may still be in progress in one provider while an older recent
        # final is verifiable by both independent sources.
        candidates.sort(key=lambda item: item[0], reverse=True)
        attempts = []
        last_reason = None
        for start, game in candidates[:6]:
            match_key = str(game["match_key"])
            nba_id = str(game["nba_game_id"])
            result["recent_final"] = {
                "match_key": match_key,
                "start_time": start.isoformat(),
                "age_hours": round((now - start).total_seconds() / 3600.0, 2),
                "nba_game_id": nba_id,
                "nba_provider": NBA_STATS_PROVIDER,
                "espn_provider": ESPN_RESULT_PROVIDER,
            }
            nba_game = None
            espn_game = None
            nba_source = {}
            espn_source = {}
            try:
                probe_capture = now.isoformat()
                candidate = fetch_nba_final_candidate(
                    match_key, nba_id, expected_start_time=start.isoformat(),
                    captured_at=probe_capture,
                    timeout=max(10.0, timeout + 10.0),
                )
                normalized = candidate.get("normalized")
                error = candidate.get("error")
                if normalized is not None:
                    nba_game = normalized
                    nba_source = {
                        "available": True, "final": True, "identity_valid": True,
                        "game_id": nba_id, "source": "NBA", "provider": NBA_STATS_PROVIDER,
                        "provider_status": candidate.get("provider_status"),
                        "provider_endpoint": "stats.nba.com BoxScoreTraditionalV3+BoxScoreSummaryV3",
                        "raw_payload_sha256": candidate.get("raw_payload_sha256"),
                        "start_time": normalized.get("start_time"),
                        "provider_start_time": normalized.get("provider_start_time"),
                        "scheduled_start_time": normalized.get("scheduled_start_time"),
                        "actual_start_time": normalized.get("actual_start_time"),
                        "captured_at": normalized.get("captured_at"),
                        "provider_start_time_semantics": normalized.get("provider_start_time_semantics"),
                        "reschedule_evidence": normalized.get("reschedule_evidence"),
                        "home": normalized.get("home"), "away": normalized.get("away"),
                        "home_score": normalized.get("home_score"),
                        "away_score": normalized.get("away_score"),
                        "players_graded": len(normalized.get("players") or {}),
                    }
                elif error == "not_final" or candidate.get("provider_status") != 3:
                    nba_source = {
                        "available": True, "final": False, "identity_valid": True,
                        "error": "not_final", "game_id": nba_id, "provider": NBA_STATS_PROVIDER,
                        "provider_status": candidate.get("provider_status"),
                        "raw_payload_sha256": candidate.get("raw_payload_sha256"),
                    }
                else:
                    nba_source = {
                        "available": True, "final": False, "identity_valid": False,
                        "error": (error if isinstance(error, str) else type(error).__name__),
                        "game_id": nba_id, "provider": NBA_STATS_PROVIDER,
                        "raw_payload_sha256": candidate.get("raw_payload_sha256"),
                    }
            except Exception as exc:
                nba_source = {
                    "available": False, "final": False, "identity_valid": False,
                    "error": type(exc).__name__, "provider": NBA_STATS_PROVIDER,
                }
            try:
                date_slug = match_key.rsplit("_", 1)[-1].replace("-", "")
                scoreboard = get_json(ESPN_BASE + "scoreboard?dates=" + date_slug)
                event_ids = []
                for event in scoreboard.get("events") or []:
                    for competition in event.get("competitions") or []:
                        try:
                            if _espn_identity(competition, expected_key=match_key)[0] == match_key:
                                event_ids.append(str(event.get("id")))
                        except Exception:
                            continue
                if len(event_ids) != 1 or not event_ids[0].isdigit():
                    raise ValueError("ESPN event identity ambiguous or missing")
                espn_id = event_ids[0]
                summary = get_json(ESPN_BASE + "summary?event=" + espn_id)
                espn_game = normalize_espn_summary(
                    summary, match_key, espn_id,
                    expected_scheduled_start_time=start.isoformat(),
                    captured_at=now.isoformat(),
                )
                if espn_game is None:
                    espn_source = {
                        "available": True, "final": False, "identity_valid": True,
                        "error": "not_final", "game_id": espn_id, "provider": ESPN_RESULT_PROVIDER,
                    }
                else:
                    espn_source = {
                        "available": True, "final": True, "identity_valid": True,
                        "game_id": espn_id, "source": "ESPN", "provider": ESPN_RESULT_PROVIDER,
                        "start_time": espn_game.get("start_time"),
                        "provider_start_time": espn_game.get("provider_start_time"),
                        "scheduled_start_time": espn_game.get("scheduled_start_time"),
                        "actual_start_time": espn_game.get("actual_start_time"),
                        "captured_at": espn_game.get("captured_at"),
                        "provider_start_time_semantics": espn_game.get("provider_start_time_semantics"),
                        "reschedule_evidence": espn_game.get("reschedule_evidence"),
                        "home": espn_game.get("home"), "away": espn_game.get("away"),
                        "home_score": espn_game.get("home_score"),
                        "away_score": espn_game.get("away_score"),
                        "players_graded": len(espn_game.get("players") or {}),
                    }
            except Exception as exc:
                espn_source = {
                    "available": False, "final": False, "identity_valid": False,
                    "error": type(exc).__name__, "provider": ESPN_RESULT_PROVIDER,
                }
            result["sources"] = {"NBA": nba_source, "ESPN": espn_source}
            attempts.append({
                "match_key": match_key,
                "nba_final": bool(nba_game is not None),
                "espn_final": bool(espn_game is not None),
                "nba_error": nba_source.get("error"),
                "espn_error": espn_source.get("error"),
            })
            if nba_game is not None and espn_game is not None:
                comparison = compare_final_evidence(nba_game, espn_game)
                result["comparison"] = {
                    "comparable": True,
                    "agree": bool(comparison.get("agree")),
                    "differences": list(comparison.get("differences") or []),
                    "temporal": (comparison.get("identity") or {}).get("temporal"),
                }
                result["verified"] = bool(comparison.get("agree"))
                if not comparison.get("agree"):
                    result["reason"] = "r8_provider_evidence_disagreement"
                else:
                    result["reason"] = None
                break
            if nba_game is not None or espn_game is not None:
                last_reason = "r8_single_provider_only"
            else:
                last_reason = "r8_providers_unavailable_or_not_final"
        result["recent_final"]["candidate_attempts"] = attempts
        if not result["verified"] and result["reason"] is None:
            result["reason"] = last_reason or "r8_providers_unavailable_or_not_final"
    except Exception as exc:
        result["reason"] = "r8_live_probe_unverified:" + type(exc).__name__
    return result


probe_live_providers = _default_live_probe


def _normalize_probe_result(raw: Any) -> Dict[str, Any]:
    if not isinstance(raw, dict):
        return {
            "verification_mode": "unverified", "verified": False,
            "sources": {"NBA": {"available": False}, "ESPN": {"available": False}},
            "comparison": {"comparable": False, "agree": False, "differences": []},
            "recent_final": None, "reason": "provider_probe_invalid_result",
        }
    sources = raw.get("sources") if isinstance(raw.get("sources"), dict) else {}
    nba = sources.get("NBA") if isinstance(sources.get("NBA"), dict) else raw.get("NBA") or raw.get("nba") or {}
    espn = sources.get("ESPN") if isinstance(sources.get("ESPN"), dict) else raw.get("ESPN") or raw.get("espn") or {}
    nba = dict(nba) if isinstance(nba, Mapping) else {}
    espn = dict(espn) if isinstance(espn, Mapping) else {}
    comparison = raw.get("comparison") if isinstance(raw.get("comparison"), dict) else {}
    mode = str(raw.get("verification_mode") or "unverified")
    nba_ok = bool(nba.get("available")) and bool(nba.get("final", True)) and bool(nba.get("identity_valid", True)) and not nba.get("error")
    espn_ok = bool(espn.get("available")) and bool(espn.get("final", True)) and bool(espn.get("identity_valid", True)) and not espn.get("error")
    verified = bool(raw.get("verified"))
    comparison_ok = True
    if comparison:
        comparison_ok = bool(comparison.get("comparable", True)) and bool(
            comparison.get("agree", comparison.get("verified", False))
        )
    if not nba_ok and not espn_ok:
        status = "unverified" if mode in ("live", "unverified") else "blocked"
        reason = str(raw.get("reason") or "r8_providers_unavailable_or_not_final")
    elif nba_ok != espn_ok:
        status = "blocked"
        reason = "r8_single_provider_only"
    elif not verified or not comparison_ok:
        status = "unverified" if mode in ("live", "unverified") and not raw.get("reason") else "blocked"
        reason = str(raw.get("reason") or "r8_provider_evidence_not_comparable_or_not_agreed")
    else:
        status = "passed"
        reason = None
    return {
        "verification_mode": mode,
        "verified": bool(verified and nba_ok and espn_ok and comparison_ok),
        "sources": {"NBA": nba, "ESPN": espn},
        "comparison": {
            "comparable": bool(comparison.get("comparable", nba_ok and espn_ok)),
            "agree": bool(comparison.get("agree", verified and nba_ok and espn_ok)),
            "differences": list(comparison.get("differences") or [])[:20],
            "temporal": comparison.get("temporal"),
        },
        "recent_final": raw.get("recent_final"),
        "reason": reason,
        "status": status,
        "read_only": True,
    }


def _check_database_schema(conn: sqlite3.Connection) -> Dict[str, Any]:
    tables = _tables(conn)
    missing_tables = sorted(set(REQUIRED_TABLES) - tables)
    missing_columns = {}
    for table, required in REQUIRED_COLUMNS.items():
        if table not in tables:
            continue
        existing = _columns(conn, table)
        absent = sorted(set(required) - existing)
        if absent:
            missing_columns[table] = absent
    triggers = _triggers(conn)
    missing_triggers = sorted(set(REQUIRED_TRIGGERS) - triggers)
    ok = not (missing_tables or missing_columns or missing_triggers)
    return {
        "passed": ok,
        "status": "passed" if ok else "blocked",
        "reason": None if ok else "schema_outdated_or_incompatible",
        "missing_tables": missing_tables,
        "missing_columns": missing_columns,
        "missing_triggers": missing_triggers,
    }


def _check_protocol_document() -> Dict[str, Any]:
    path = _ROOT / "docs" / "NEXT_EXPERIMENT_PROTOCOL.md"
    if not path.exists():
        return {"passed": False, "reason": "protocol_document_missing", "path": str(path)}
    text = path.read_text(encoding="utf-8")
    normalized = text.lower()
    checks = {
        "days_14": "14 días" in normalized or "14 dias" in normalized,
        "results_250": "250 resultados" in normalized,
        "match_days_14": "14 jornadas" in normalized,
        "coverage_98": "98 %" in normalized or "98%" in normalized,
    }
    try:
        from tools.prospective_report import (
            POLICY_MIN_COVERAGE_PCT, POLICY_MIN_MATCH_DAYS, POLICY_MIN_RESULTS,
        )
        runtime = {
            "emission_days": int(getattr(config, "TRIAL_DAYS", 0)),
            "min_confirmed_results": int(POLICY_MIN_RESULTS),
            "min_match_days": int(POLICY_MIN_MATCH_DAYS),
            "min_coverage_pct": float(POLICY_MIN_COVERAGE_PCT),
        }
    except Exception:
        runtime = {"emission_days": None, "min_confirmed_results": None,
                   "min_match_days": None, "min_coverage_pct": None}
    config_ok = (
        int(getattr(config, "TRIAL_DAYS", 0)) == PROTOCOL_THRESHOLDS["emission_days"]
        and int(getattr(config, "PAPER_TARGET_CALIBRATION_TOTAL", 0)) == PROTOCOL_THRESHOLDS["min_confirmed_results"]
        and runtime == PROTOCOL_THRESHOLDS
    )
    ok = config_ok and all(checks.values())
    return {
        "passed": ok,
        "status": "passed" if ok else "blocked",
        "reason": None if ok else "protocol_thresholds_mismatch",
        "document": str(path.relative_to(_ROOT)),
        "document_markers": checks,
        "runtime_thresholds": runtime,
        "expected": dict(PROTOCOL_THRESHOLDS),
    }


def _check_lineage_contract(conn: sqlite3.Connection, schema_result: Mapping[str, Any]) -> Dict[str, Any]:
    tables = _tables(conn)
    triggers = _triggers(conn)
    server_text = ""
    predictions_text = ""
    try:
        server_text = (_ROOT / "api" / "server.py").read_text(encoding="utf-8")
        predictions_text = (_ROOT / "storage" / "predictions.py").read_text(encoding="utf-8")
    except OSError:
        pass
    required_server_tokens = (
        "colombia_input", "analysis_context", "lineage_snapshots=lineage_snapshots",
        "run_full_analysis", "prediction_lineage",
    )
    required_prediction_tokens = (
        "prediction_lineage", "_normalize_lineage_specs", "prediction_lineage_no_update",
        "prediction_lineage_no_delete",
    )
    missing = []
    for token in required_server_tokens:
        if token not in server_text:
            missing.append(f"server:{token}")
    for token in required_prediction_tokens:
        if token not in predictions_text:
            missing.append(f"predictions:{token}")
    if "prediction_lineage" not in tables:
        missing.append("table:prediction_lineage")
    for trigger in ("prediction_lineage_no_update", "prediction_lineage_no_delete",
                    "snapshots_protected_no_delete"):
        if trigger not in triggers:
            missing.append(f"trigger:{trigger}")
    missing = sorted(set(missing))
    ok = not missing and schema_result.get("passed") is True
    return {
        "passed": ok,
        "status": "passed" if ok else "blocked",
        "reason": None if ok else "lineage_contract_incomplete",
        "missing": missing,
        "required_roles": list(REQUIRED_LINEAGE_ROLES),
        "pre_inference_markers_present": (
            "analysis_context" in server_text and "colombia_input" in server_text
            and "lineage_snapshots=lineage_snapshots" in server_text
        ),
    }


def _check_clock_and_timezones(conn: Optional[sqlite3.Connection], now: datetime) -> Dict[str, Any]:
    try:
        tz_name = str(getattr(config, "TIMEZONE", ""))
        tz = ZoneInfo(tz_name)
        local_now = now.astimezone(tz)
        tz_ok = bool(local_now.tzinfo is not None)
    except Exception:
        tz_name = str(getattr(config, "TIMEZONE", ""))
        local_now = now
        tz_ok = False
    reasons = []
    if not tz_ok:
        reasons.append("timezone_invalid")
    window_seconds = (now + timedelta(days=config.TRIAL_DAYS) - now).total_seconds()
    if int(window_seconds) != PROTOCOL_THRESHOLDS["emission_days"] * 86400:
        reasons.append("proposed_window_not_14_days")
    if now.tzinfo is None or now.utcoffset() is None:
        reasons.append("utc_clock_naive")
    future_timestamps = 0
    invalid_timestamps = 0
    checked_timestamps = 0
    if conn is not None and "snapshots" in _tables(conn):
        try:
            rows = conn.execute(
                "SELECT created_at FROM snapshots ORDER BY id DESC LIMIT 100"
            ).fetchall()
            for row in rows:
                checked_timestamps += 1
                stamp = _parse_ts(row["created_at"])
                if stamp is None:
                    invalid_timestamps += 1
                elif (stamp - now).total_seconds() > 300:
                    future_timestamps += 1
        except sqlite3.Error:
            invalid_timestamps += 1
    if invalid_timestamps:
        reasons.append("snapshot_timestamps_invalid_or_naive")
    if future_timestamps:
        reasons.append("snapshot_timestamps_in_future")
    ok = not reasons
    return {
        "passed": ok,
        "status": "passed" if ok else "blocked",
        "reason": None if ok else ",".join(sorted(set(reasons))),
        "reasons": sorted(set(reasons)),
        "utc_now": now.isoformat(),
        "timezone": tz_name,
        "local_now": local_now.isoformat(),
        "window_seconds": int(window_seconds),
        "snapshot_timestamps_checked": checked_timestamps,
        "invalid_timestamp_count": invalid_timestamps,
        "future_timestamp_count": future_timestamps,
    }


def build_preflight_report(
    db_path: str | Path | None,
    *,
    db_selected_explicitly: bool = True,
    now: Optional[datetime] = None,
    provider_probe: Optional[Callable[[datetime], Mapping[str, Any]]] = None,
) -> Dict[str, Any]:
    now = _as_utc(now or datetime.now(timezone.utc))
    path = Path(db_path).resolve() if db_path not in (None, "") else None
    current_fp = model_fingerprint()
    protocol = _check_protocol_document()
    proposed_window = {
        "days": int(config.TRIAL_DAYS),
        "started_at_utc": now.isoformat(),
        "ends_at_utc": (now + timedelta(days=int(config.TRIAL_DAYS))).isoformat(),
        "timezone": "UTC",
        "version": config.VERSION,
        "policy": config.MODEL_POLICY,
        "fingerprint": current_fp,
        "experiment_id_preview": f"exp-{now.strftime('%Y%m%dT%H%M%SZ')}-{current_fp[:12]}",
        "emission_window_inclusive": True,
    }
    checks: List[Dict[str, Any]] = []
    db_exists = bool(path is not None and path.is_file())
    db_hash_before = _file_sha256(path) if db_exists else None
    conn: Optional[sqlite3.Connection] = None
    db_error = None
    schema_result: Dict[str, Any] = {
        "passed": False, "status": "blocked", "reason": "database_missing", "missing_tables": [],
        "missing_columns": {}, "missing_triggers": [],
    }
    trial_read: Dict[str, Any] = {"row": None, "state": "not_started", "reasons": [],
                                  "rebaseline_snapshot_id": None}
    baseline_result: Optional[Dict[str, Any]] = None
    provider_probe_result = None
    try:
        if not db_selected_explicitly:
            checks.append(_check(
                "local.database_exists", LOCAL_CATEGORY, "blocked",
                "database_not_explicitly_selected",
                {"db_path": str(path) if path else None, "selected_explicitly": False},
            ))
        elif not db_exists:
            checks.append(_check(
                "local.database_exists", LOCAL_CATEGORY, "blocked", "database_missing",
                {"db_path": str(path) if path else None, "selected_explicitly": True},
            ))
        else:
            checks.append(_check(
                "local.database_exists", LOCAL_CATEGORY, "passed", None,
                {"db_path": str(path), "selected_explicitly": True},
            ))

        if db_exists:
            try:
                conn = _open_readonly(path)
                conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            except sqlite3.Error as exc:
                db_error = type(exc).__name__
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
                conn = None
            if conn is None:
                schema_result = {
                    "passed": False, "status": "blocked",
                    "reason": "database_unreadable", "missing_tables": [],
                    "missing_columns": {}, "missing_triggers": [],
                }
                checks.append(_check(
                    "local.database_schema", LOCAL_CATEGORY, "blocked", "database_unreadable",
                    {"error_type": db_error},
                ))
            else:
                schema_result = _check_database_schema(conn)
                checks.append(_check(
                    "local.database_schema", LOCAL_CATEGORY, schema_result["status"],
                    schema_result["reason"], {
                        "missing_tables": schema_result["missing_tables"],
                        "missing_columns": schema_result["missing_columns"],
                        "missing_triggers": schema_result["missing_triggers"],
                    },
                ))
        else:
            checks.append(_check(
                "local.database_schema", LOCAL_CATEGORY, "blocked",
                "database_missing" if not db_selected_explicitly or db_path in (None, "") else "database_missing",
                {"missing_tables": list(REQUIRED_TABLES)},
            ))

        # Trial state check (read-only; never closes, reopens or extends).
        if conn is not None and "trial_run" in _tables(conn):
            row = conn.execute("SELECT * FROM trial_run WHERE id=1").fetchone()
            if row is None:
                baseline_result = validate_baseline_compatibility(
                    conn,
                    db_path=path,
                    current_fingerprint=current_fp,
                    current_version=str(config.VERSION),
                    current_policy=str(config.MODEL_POLICY),
                    trial_record=None,
                    verify_backup_sha256=True,
                )
                trial_read = {"row": None, "state": "not_started", "reasons": [],
                              "rebaseline_snapshot_id": baseline_result.get("selected_snapshot_id")
                              if baseline_result.get("selected_snapshot_kind") == "rebaseline_seed" else None,
                              "baseline_validation": baseline_result}
                checks.append(_check(
                    "local.trial_state", LOCAL_CATEGORY, "passed", None,
                    {"state": "not_started", "experiment_id": None,
                     "can_activate_new_experiment": bool(baseline_result.get("passed")),
                     "baseline_validation": baseline_result},
                ))
            else:
                record = dict(row)
                baseline_result = validate_baseline_compatibility(
                    conn,
                    db_path=path,
                    current_fingerprint=current_fp,
                    current_version=str(config.VERSION),
                    current_policy=str(config.MODEL_POLICY),
                    trial_record=record,
                    verify_backup_sha256=True,
                )
                seed_present = None
                seed_kind = None
                if record.get("data_snapshot_id") not in (None, ""):
                    seed = conn.execute(
                        "SELECT kind FROM snapshots WHERE id=?", (record["data_snapshot_id"],)
                    ).fetchone()
                    seed_present = seed is not None
                    seed_kind = seed["kind"] if seed else None
                state, state_reasons = classify_trial_state(
                    record, now=now, current_fingerprint=current_fp,
                    seed_present=seed_present, seed_kind=seed_kind,
                )
                raw_status = str(record.get("status") or "").strip()
                identity_status = trial_identity_status(record)
                legacy_unidentified = is_legacy_unidentified(record)
                close_kind = str(record.get("close_kind") or "").strip()
                rebaseline_id = None
                can_activate_new = False
                if "snapshots" in _tables(conn):
                    rb = conn.execute(
                        "SELECT MAX(id) FROM snapshots WHERE kind='rebaseline_seed'"
                    ).fetchone()
                    if rb is not None and rb[0] is not None:
                        rebaseline_id = int(rb[0])
                legacy_archive_snapshot_id = record.get("legacy_archive_snapshot_id")
                legacy_archive_ok = False
                legacy_archive_snapshot = None
                if legacy_archive_snapshot_id not in (None, "") and "snapshots" in _tables(conn):
                    snap = conn.execute(
                        "SELECT id, kind, created_at FROM snapshots WHERE id=?",
                        (legacy_archive_snapshot_id,),
                    ).fetchone()
                    if snap is not None and snap["kind"] == "legacy_trial_archive":
                        legacy_archive_snapshot = {
                            "id": int(snap["id"]), "kind": snap["kind"],
                            "created_at": snap["created_at"],
                        }
                        if "legacy_trial_archive" in _tables(conn):
                            archive_row = conn.execute(
                                "SELECT * FROM legacy_trial_archive WHERE source_table='trial_run' AND source_row_id=1"
                            ).fetchone()
                            legacy_archive_ok = bool(
                                archive_row is not None
                                and str(archive_row["closure_snapshot_id"]) == str(legacy_archive_snapshot_id)
                            )
                trial_read = {
                    "row": record, "state": state, "reasons": state_reasons,
                    "rebaseline_snapshot_id": rebaseline_id,
                    "can_activate_new": can_activate_new,
                    "identity_status": identity_status,
                    "legacy_unidentified": bool(legacy_unidentified),
                    "legacy_closed": bool(raw_status == "closed" and close_kind == "legacy_unidentified"),
                    "legacy_archive_ok": legacy_archive_ok,
                    "legacy_archive_snapshot": legacy_archive_snapshot,
                    "baseline_validation": baseline_result,
                }
                if raw_status == "open":
                    checks.append(_check(
                        "local.trial_state", LOCAL_CATEGORY, "blocked",
                        "experiment_already_open",
                        {
                            "state": state, "db_status": raw_status,
                            "experiment_id": record.get("experiment_id"),
                            "identity_status": identity_status,
                            "legacy_unidentified": bool(legacy_unidentified),
                            "started_at": record.get("started_at"),
                            "ends_at": record.get("ends_at"),
                            "fingerprint_changed": record.get("fingerprint") != current_fp,
                            "note": "Un experimento abierto no se reabre, extiende ni reemplaza automáticamente.",
                        },
                    ))
                elif raw_status == "closed":
                    seed_id = int(record.get("data_snapshot_id") or 0)
                    is_legacy_closed = close_kind == "legacy_unidentified" or legacy_unidentified
                    if is_legacy_closed and not (
                        close_kind == "legacy_unidentified" and legacy_unidentified and legacy_archive_ok
                    ):
                        checks.append(_check(
                            "local.trial_state", LOCAL_CATEGORY, "blocked",
                            "legacy_archive_incomplete",
                            {
                                "state": state, "db_status": "closed",
                                "experiment_id": record.get("experiment_id"),
                                "identity_status": identity_status,
                                "legacy_unidentified": bool(legacy_unidentified),
                                "close_kind": close_kind or None,
                                "legacy_archive_snapshot_id": legacy_archive_snapshot_id,
                                "legacy_archive_ok": legacy_archive_ok,
                                "rebaseline_snapshot_id": rebaseline_id,
                                "can_activate_new_experiment": False,
                            },
                        ))
                    elif (
                        rebaseline_id is not None
                        and rebaseline_id > seed_id
                        and baseline_result.get("passed")
                    ):
                        can_activate_new = True
                        trial_read["can_activate_new"] = True
                        details = {
                            "state": state, "db_status": "closed",
                            "experiment_id": record.get("experiment_id"),
                            "identity_status": identity_status,
                            "legacy_unidentified": bool(legacy_unidentified),
                            "legacy_closed": bool(is_legacy_closed),
                            "closed_experiment": True,
                            "rebaseline_snapshot_id": rebaseline_id,
                            "can_activate_new_experiment": True,
                            "note": (
                                "Trial legacy cerrado y archivado sin experiment_id ficticio; "
                                "se archivará aparte y el nuevo experimento tendrá identidad propia."
                                if is_legacy_closed else
                                "El experimento cerrado se archivará en trial_history antes de crear el nuevo."
                            ),
                        }
                        if is_legacy_closed:
                            details.update({
                                "close_kind": "legacy_unidentified",
                                "closed_at": record.get("closed_at"),
                                "close_reason": record.get("close_reason"),
                                "legacy_archive_snapshot": legacy_archive_snapshot,
                            })
                        checks.append(_check(
                            "local.trial_state", LOCAL_CATEGORY, "passed", None, details,
                        ))
                    elif rebaseline_id is not None and rebaseline_id > seed_id and not baseline_result.get("passed"):
                        checks.append(_check(
                            "local.trial_state", LOCAL_CATEGORY, "blocked",
                            baseline_result.get("condition") or "baseline_incompatible",
                            {
                                "state": state, "db_status": "closed",
                                "experiment_id": record.get("experiment_id"),
                                "identity_status": identity_status,
                                "legacy_unidentified": bool(legacy_unidentified),
                                "legacy_closed": bool(is_legacy_closed),
                                "data_snapshot_id": record.get("data_snapshot_id"),
                                "rebaseline_snapshot_id": rebaseline_id,
                                "can_activate_new_experiment": False,
                                "baseline_validation": baseline_result,
                            },
                        ))
                    else:
                        checks.append(_check(
                            "local.trial_state", LOCAL_CATEGORY, "blocked",
                            "closed_experiment_requires_rebaseline",
                            {
                                "state": state, "db_status": "closed",
                                "experiment_id": record.get("experiment_id"),
                                "identity_status": identity_status,
                                "legacy_unidentified": bool(legacy_unidentified),
                                "legacy_closed": bool(is_legacy_closed),
                                "data_snapshot_id": record.get("data_snapshot_id"),
                                "rebaseline_snapshot_id": rebaseline_id,
                                "can_activate_new_experiment": False,
                                "baseline_validation": baseline_result,
                            },
                        ))
                elif raw_status == "blocked":
                    checks.append(_check(
                        "local.trial_state", LOCAL_CATEGORY, "blocked",
                        "trial_state_blocked:" + ",".join(state_reasons),
                        {"state": state, "db_status": raw_status,
                         "blocked_reasons": state_reasons,
                         "close_reason": record.get("close_reason")},
                    ))
                else:
                    checks.append(_check(
                        "local.trial_state", LOCAL_CATEGORY, "blocked",
                        "trial_state_invalid:" + ",".join(state_reasons or ["unknown_status"]),
                        {"state": state, "db_status": raw_status,
                         "blocked_reasons": state_reasons},
                    ))
        else:
            reason = "database_missing" if conn is None else "schema_outdated_or_incompatible"
            baseline_result = {
                "passed": False, "status": "blocked", "condition": reason,
                "reasons": [reason], "policy": "baseline_compatibility_v1",
                "selected_snapshot_id": None, "current_fingerprint": current_fp,
            }
            checks.append(_check(
                "local.trial_state", LOCAL_CATEGORY, "blocked", reason,
                {"state": "blocked", "note": "No se puede verificar el estado del trial en solo lectura."},
            ))

        if baseline_result is None:
            baseline_result = {
                "passed": False, "status": "blocked",
                "condition": "baseline_validation_unavailable",
                "reasons": ["baseline_validation_unavailable"],
                "policy": "baseline_compatibility_v1",
                "selected_snapshot_id": None, "current_fingerprint": current_fp,
            }
        if not baseline_result.get("passed"):
            trial_read["can_activate_new"] = False
        baseline_ok = bool(baseline_result.get("passed"))
        baseline_reason = None if baseline_ok else (
            baseline_result.get("condition") or "baseline_incompatible"
        )
        checks.append(_check(
            "local.baseline_compatibility", LOCAL_CATEGORY,
            "passed" if baseline_ok else "blocked",
            baseline_reason,
            baseline_result,
        ))

        # Identity, policy and proposed window check.
        identity_reasons = []
        if not re.fullmatch(r"[0-9a-f]{64}", str(current_fp or "")):
            identity_reasons.append("fingerprint_invalid")
        if not str(getattr(config, "VERSION", "") or "").strip():
            identity_reasons.append("version_missing")
        if not str(getattr(config, "MODEL_POLICY", "") or "").strip():
            identity_reasons.append("policy_missing")
        if int(getattr(config, "TRIAL_DAYS", 0)) != PROTOCOL_THRESHOLDS["emission_days"]:
            identity_reasons.append("proposed_window_not_14_days")
        if protocol.get("passed") is not True:
            identity_reasons.append("protocol_thresholds_mismatch")
        checks.append(_check(
            "local.identity_policy_window", LOCAL_CATEGORY,
            "passed" if not identity_reasons else "blocked",
            None if not identity_reasons else ",".join(identity_reasons),
            {
                "fingerprint": current_fp,
                "version": config.VERSION,
                "policy": config.MODEL_POLICY,
                "proposed_window": proposed_window,
            },
        ))

        checks.append(_check(
            "local.protocol_preregistration", LOCAL_CATEGORY,
            "passed" if protocol.get("passed") else "blocked",
            protocol.get("reason"),
            {k: v for k, v in protocol.items() if k not in ("passed", "status", "reason")},
        ))

        clock_result = _check_clock_and_timezones(conn, now)
        checks.append(_check(
            "local.clock_timezones", LOCAL_CATEGORY,
            clock_result["status"], clock_result["reason"],
            {k: v for k, v in clock_result.items() if k not in ("passed", "status", "reason")},
        ))

        lineage_result = _check_lineage_contract(conn, schema_result) if conn is not None else {
            "passed": False, "status": "blocked", "reason": "database_missing",
            "missing": ["database_missing"], "required_roles": list(REQUIRED_LINEAGE_ROLES),
            "pre_inference_markers_present": False,
        }
        checks.append(_check(
            "local.lineage_contract", LOCAL_CATEGORY,
            lineage_result["status"], lineage_result["reason"],
            {k: v for k, v in lineage_result.items() if k not in ("passed", "status", "reason")},
        ))

        schema_ready = bool(schema_result.get("passed"))
        # Provider-dependent checks. They are never marked passed from a mock in
        # production: source/M0 read persisted snapshots; R8 uses the injected or
        # default live read-only provider probe and records its verification mode.
        if conn is not None and schema_ready:
            source_result = _source_checks(conn, now)
            checks.append(_check(
                "providers.inference_sources_fresh", PROVIDER_CATEGORY,
                source_result["status"], source_result["reason"],
                {"sources": source_result["sources"]},
            ))
            m0_result = _m0_check(conn, now)
            checks.append(_check(
                "providers.m0_two_sided_market_evidence", PROVIDER_CATEGORY,
                m0_result["status"], m0_result["reason"], m0_result["details"],
            ))
        else:
            reason = "database_missing" if conn is None else "schema_outdated_or_incompatible"
            empty_sources = {name: {"status": "missing", "reason": reason}
                             for name in ("colombia_raw", "player_stats", "team_metrics",
                                          "player_std", "injuries", "availability", "b2b")}
            checks.append(_check(
                "providers.inference_sources_fresh", PROVIDER_CATEGORY, "blocked",
                reason, {"sources": empty_sources},
            ))
            checks.append(_check(
                "providers.m0_two_sided_market_evidence", PROVIDER_CATEGORY, "blocked",
                reason, {"coverage_pct": 0.0, "valid_two_sided": 0, "total_contracts": 0},
            ))

        # R8 provider check: if local prerequisites are blocked/missing, do not
        # spend network calls; report explicitly unverified/skipped.
        if conn is None or not schema_ready:
            r8_check = _check(
                "providers.r8_nba_espn_comparable_final", PROVIDER_CATEGORY,
                "unverified", "skipped_local_prerequisites_blocked",
                {"verification_mode": "unverified", "recent_final": None},
            )
            checks.append(r8_check)
        else:
            if provider_probe is None:
                try:
                    raw_probe = probe_live_providers(now)
                except Exception as exc:
                    raw_probe = {
                        "verification_mode": "live", "verified": False,
                        "reason": "r8_live_probe_unverified:" + type(exc).__name__,
                    }
            else:
                try:
                    raw_probe = provider_probe(now)
                except Exception as exc:
                    raw_probe = {
                        "verification_mode": "fixture", "verified": False,
                        "reason": "provider_probe_exception:" + type(exc).__name__,
                    }
            provider_probe_result = _normalize_probe_result(raw_probe)
            checks.append(_check(
                "providers.r8_nba_espn_comparable_final", PROVIDER_CATEGORY,
                provider_probe_result["status"], provider_probe_result["reason"],
                {
                    "verification_mode": provider_probe_result["verification_mode"],
                    "sources": provider_probe_result["sources"],
                    "comparison": provider_probe_result["comparison"],
                    "recent_final": provider_probe_result["recent_final"],
                    "read_only": provider_probe_result["read_only"],
                },
            ))
    finally:
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    db_hash_after = _file_sha256(path) if db_exists else None
    database_unchanged = (db_hash_before == db_hash_after)
    if not database_unchanged:
        checks.append(_check(
            "local.database_read_only_unchanged", LOCAL_CATEGORY, "blocked",
            "database_changed_during_preflight",
            {"sha256_before": db_hash_before, "sha256_after": db_hash_after},
        ))
    else:
        checks.append(_check(
            "local.database_read_only_unchanged", LOCAL_CATEGORY, "passed", None,
            {"sha256": db_hash_after, "read_only": True},
        ))

    local_checks = [c for c in checks if c["category"] == LOCAL_CATEGORY and c["required"]]
    provider_checks = [c for c in checks if c["category"] == PROVIDER_CATEGORY and c["required"]]
    local_ready = all(c["status"] == "passed" for c in local_checks)
    providers_ready = all(c["status"] == "passed" for c in provider_checks)
    failed_local = [c for c in local_checks if c["status"] != "passed"]
    failed_provider = [c for c in provider_checks if c["status"] != "passed"]
    blocking_reasons = [
        f"{c['id']}:{c['status']}:{c['reason'] or 'failed'}"
        for c in failed_local + failed_provider
    ]
    unverified_reasons = [
        f"{c['id']}:{c['reason'] or 'unverified'}"
        for c in failed_local + failed_provider if c["status"] == "unverified"
    ]
    verdict = "READY" if (local_ready and providers_ready and not blocking_reasons) else "BLOCKED"
    decisive_check = next(
        (c for c in checks if c.get("id") == "providers.r8_nba_espn_comparable_final"),
        {"id": "providers.r8_nba_espn_comparable_final", "status": "unverified",
         "reason": "decisive_provider_check_missing", "details": {}},
    )
    decisive_mode = (
        (decisive_check.get("details") or {}).get("verification_mode")
        or (provider_probe_result.get("verification_mode") if provider_probe_result else "unverified")
    )
    decisive_block = {
        "id": "providers.r8_nba_espn_comparable_final",
        "status": decisive_check.get("status"),
        "verification_mode": decisive_mode,
        "live_verified": bool(decisive_check.get("status") == "passed" and decisive_mode == "live"),
        "generated_at": now.isoformat(),
        "read_only": True,
        "reason": decisive_check.get("reason"),
    }
    return {
        "report_version": REPORT_VERSION,
        "tool": "tools/trial_preflight.py",
        "generated_at": now.isoformat(),
        "verdict": verdict,
        "read_only": True,
        "db_path": str(path) if path else None,
        "db_selected_explicitly": bool(db_selected_explicitly),
        "database_exists": db_exists,
        "database_unchanged": database_unchanged,
        "database_sha256": db_hash_after,
        "fingerprint": current_fp,
        "model_version": config.VERSION,
        "policy": config.MODEL_POLICY,
        "trial": {
            "state": trial_read.get("state", "blocked"),
            "db_status": (trial_read.get("row") or {}).get("status") if trial_read.get("row") else None,
            "experiment_id": (trial_read.get("row") or {}).get("experiment_id") if trial_read.get("row") else None,
            "compatible": (
                ((trial_read.get("row") or {}).get("fingerprint") == current_fp)
                if trial_read.get("row") else True
            ),
            "can_activate_new_experiment": bool(
                trial_read.get("can_activate_new") and baseline_result.get("passed")
            ),
            "rebaseline_snapshot_id": trial_read.get("rebaseline_snapshot_id"),
            "baseline_validation": baseline_result,
            "reasons": list(trial_read.get("reasons") or []),
        },
        "proposed_window": proposed_window,
        "protocol": dict(PROTOCOL_THRESHOLDS),
        "decisive_provider_check": decisive_block,
        "checks": checks,
        "summary": {
            "local_infrastructure": {
                "ready": local_ready,
                "passed": sum(1 for c in local_checks if c["status"] == "passed"),
                "blocked": sum(1 for c in local_checks if c["status"] == "blocked"),
                "unverified": sum(1 for c in local_checks if c["status"] == "unverified"),
            },
            "real_providers": {
                "ready": providers_ready,
                "passed": sum(1 for c in provider_checks if c["status"] == "passed"),
                "blocked": sum(1 for c in provider_checks if c["status"] == "blocked"),
                "unverified": sum(1 for c in provider_checks if c["status"] == "unverified"),
                "verification_mode": decisive_mode,
                "decisive_check_id": decisive_block["id"],
                "decisive_check_status": decisive_block["status"],
                "decisive_verification_mode": decisive_mode,
                "live_verified": decisive_block["live_verified"],
            },
            "local_ready": local_ready,
            "providers_ready": providers_ready,
            "blocking_reasons": blocking_reasons,
            "unverified_reasons": unverified_reasons,
        },
        "blocking_reasons": blocking_reasons,
        "unverified_reasons": unverified_reasons,
        "secrets_included": False,
    }


def render_markdown(report: Mapping[str, Any]) -> str:
    summary = report["summary"]
    lines = [
        "# Preflight de experimento prospectivo",
        "",
        f"- Generado (UTC): `{report['generated_at']}`",
        f"- Veredicto: **`{report['verdict']}`**",
        f"- DB examinada: `{report.get('db_path')}` (selección explícita: `{report.get('db_selected_explicitly')}`, solo lectura: `{report.get('read_only')}`)",
        f"- Fingerprint actual: `{report['fingerprint']}`",
        f"- Versión / política: `{report['model_version']}` / `{report['policy']}`",
        f"- Estado del trial: `{report['trial']['state']}` (DB: `{report['trial']['db_status']}`, puede activar nuevo: `{report['trial']['can_activate_new_experiment']}`)",
        f"- Ventana propuesta: `{report['proposed_window']['started_at_utc']}` → `{report['proposed_window']['ends_at_utc']}` ({report['proposed_window']['days']} días)",
        f"- Identidad prevista: `{report['proposed_window']['experiment_id_preview']}`",
        f"- Base local: `{'READY' if summary['local_infrastructure']['ready'] else 'BLOCKED'}` "
        f"(passed={summary['local_infrastructure']['passed']}, blocked={summary['local_infrastructure']['blocked']}, unverified={summary['local_infrastructure']['unverified']})",
        f"- Proveedores reales: `{'READY' if summary['real_providers']['ready'] else 'BLOCKED'}` "
        f"(passed={summary['real_providers']['passed']}, blocked={summary['real_providers']['blocked']}, unverified={summary['real_providers']['unverified']}, modo=`{summary['real_providers'].get('verification_mode')}`)",
        f"- Razones de bloqueo: {', '.join(report.get('blocking_reasons') or []) or 'ninguna'}",
        f"- Motivos no verificados: {', '.join(report.get('unverified_reasons') or []) or 'ninguno'}",
        "",
        "## Checks de infraestructura local",
        "",
        "| Check | Estado | Motivo |",
        "|---|---|---|",
    ]
    for check in report["checks"]:
        if check["category"] != LOCAL_CATEGORY:
            continue
        lines.append(f"| `{check['id']}` | `{check['status']}` | {check.get('reason') or ''} |")
    lines += [
        "",
        "## Checks de proveedores reales",
        "",
        "| Check | Estado | Motivo |",
        "|---|---|---|",
    ]
    for check in report["checks"]:
        if check["category"] != PROVIDER_CATEGORY:
            continue
        lines.append(f"| `{check['id']}` | `{check['status']}` | {check.get('reason') or ''} |")
    lines += [
        "",
        "## Umbrales preregistrados",
        "",
        f"- Ventana de emisión: `{report['protocol']['emission_days']}` días",
        f"- Resultados confirmados mínimos: `{report['protocol']['min_confirmed_results']}`",
        f"- Jornadas independientes mínimas: `{report['protocol']['min_match_days']}`",
        f"- Cobertura mínima: `{report['protocol']['min_coverage_pct']}`",
        "",
        "> Informe de solo lectura. No inicia el experimento, no modifica la DB, no incluye secretos y no declara superioridad predictiva.",
        "",
    ]
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Preflight read-only de trial prospectivo")
    parser.add_argument("--db", default=None, help="Ruta SQLite operativa seleccionada explícitamente")
    parser.add_argument("--format", choices=("json", "markdown"), default="json")
    parser.add_argument("--output", default=None, help="Archivo de salida (no puede ser la DB)")
    parser.add_argument("--now", default=None, help="Timestamp UTC ISO para pruebas reproducibles")
    args = parser.parse_args(argv)
    now = _as_utc(args.now) if args.now else datetime.now(timezone.utc)
    explicit = args.db is not None
    db_path = args.db if explicit else getattr(config, "DB_PATH", None)
    report = build_preflight_report(
        db_path, db_selected_explicitly=explicit, now=now,
    )
    text = render_markdown(report) if args.format == "markdown" else json.dumps(
        report, indent=2, ensure_ascii=False
    )
    if args.output:
        out = Path(args.output).resolve()
        if db_path and out == Path(db_path).resolve():
            raise SystemExit("--output no puede ser la base de datos")
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
