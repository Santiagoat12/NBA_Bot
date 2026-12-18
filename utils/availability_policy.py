"""Official availability policy (R7) with event-scoped exclusions.

Policy ``availability_both_teams_submitted_v1``:
- The official NBA injury/availability report must be present, parseable and
  fresh (<= 180 minutes old). Provider errors, stale reports or reports arriving
  after an emission never make a team healthy.
- An event is availability-eligible only when BOTH teams have an explicit
  ``submitted`` cell in the official report.
- A team with ``not_submitted`` or absent from the report is ``unknown`` (never
  healthy); any event containing such a team is excluded with an explicit
  reason, and its props/picks are not eligible.
- Unaffected events with both teams submitted remain independently eligible.
- This event coverage is NOT the 98 % confirmed-results coverage threshold of
  the prospective experiment protocol.

The functions here are pure and side-effect free so preflight, refresh and UI
can share the exact same policy.
"""
from __future__ import annotations

import copy
from collections import Counter
from datetime import datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Tuple

POLICY_ID = "availability_both_teams_submitted_v1"
MAX_REPORT_AGE_MINUTES = 180.0
SUBMITTED = "submitted"
NOT_SUBMITTED = "not_submitted"
MISSING = "missing"
UNKNOWN = "unknown"


def _parse_ts(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _as_utc(now: Any = None) -> datetime:
    parsed = _parse_ts(now) if now is not None else None
    return parsed or datetime.now(timezone.utc)


def normalize_team_status(value: Any) -> str:
    low = str(value or "").strip().lower().replace("-", "_").replace(" ", "_")
    if low in ("submitted", "submitted_report", "ok"):
        return SUBMITTED
    if low in ("not_submitted", "not_yet_submitted", "missing_report", "not_sent"):
        return NOT_SUBMITTED
    if low in ("", "missing", "absent", "none", "unknown"):
        return MISSING
    return UNKNOWN


def report_state(injuries_data: Any, now: Any = None) -> Dict[str, Any]:
    """Validate the official availability report as a whole."""
    current = _as_utc(now)
    if not isinstance(injuries_data, Mapping) or not injuries_data:
        return {
            "status": "missing", "reason": "availability_report_missing",
            "official_report_at": None, "age_minutes": None, "fresh": False,
        }
    error_text = str(injuries_data.get("availability_error") or "").strip()
    report_raw = injuries_data.get("official_report_at")
    report_at = _parse_ts(report_raw)
    base = {
        "official_report_at": report_at.isoformat() if report_at else None,
        "age_minutes": None,
        "fresh": False,
    }
    if error_text:
        low = error_text.lower()
        status = "not_submitted" if ("not" in low and "submit" in low) else "error"
        return {**base, "status": status, "reason": "availability_not_submitted" if status == "not_submitted" else "availability_error"}
    if injuries_data.get("availability_status") == "not_submitted":
        return {**base, "status": "not_submitted", "reason": "availability_not_submitted"}
    if report_at is None:
        return {**base, "status": "not_submitted", "reason": "official_report_not_submitted_or_absent"}
    age_minutes = (current - report_at).total_seconds() / 60.0
    base["age_minutes"] = round(age_minutes, 2)
    if age_minutes < -5:
        return {**base, "status": "error", "reason": "official_report_timestamp_in_future"}
    if age_minutes > MAX_REPORT_AGE_MINUTES:
        return {**base, "status": "stale", "reason": "official_report_older_than_180m"}
    return {**base, "status": "ok", "reason": None, "fresh": True}


def _event_teams(event: Mapping[str, Any], match_key: str = "") -> List[str]:
    event = event if isinstance(event, Mapping) else {}
    teams: List[str] = []
    for key in ("home_abbr", "away_abbr"):
        value = str(event.get(key) or "").strip().upper()
        if value and value not in teams:
            teams.append(value)
    if len(teams) < 2 and match_key:
        parts = str(match_key).split("_")
        if len(parts) >= 4 and parts[1].lower() == "vs":
            for candidate in (parts[0].upper(), parts[2].upper()):
                if candidate and candidate not in teams:
                    teams.append(candidate)
    return teams


def assess_event_availability(
    match_key: str,
    event: Optional[Mapping[str, Any]],
    injuries_data: Any,
    now: Any = None,
) -> Dict[str, Any]:
    """Return event-level availability decision without ever treating missing as healthy."""
    current = _as_utc(now)
    state = report_state(injuries_data, current)
    teams = _event_teams(event or {}, match_key)
    result: Dict[str, Any] = {
        "match_key": match_key,
        "policy": POLICY_ID,
        "eligible": False,
        "status": "unknown",
        "reason": None,
        "official_report_status": state["status"],
        "official_report_at": state["official_report_at"],
        "report_age_minutes": state["age_minutes"],
        "teams": {},
    }
    if state["status"] != "ok":
        result["reason"] = state["reason"] or "availability_report_unavailable"
        return result
    if len(teams) < 2:
        result["reason"] = "event_teams_incomplete"
        return result
    by_event = injuries_data.get("by_event") if isinstance(injuries_data, Mapping) else None
    game = by_event.get(match_key) if isinstance(by_event, Mapping) else None
    if not isinstance(game, Mapping):
        for team in teams:
            result["teams"][team] = {"status": MISSING, "reason": "event_missing_in_official_report"}
        result["reason"] = "event_missing_in_official_report"
        return result
    team_map = game.get("teams") if isinstance(game.get("teams"), Mapping) else {}
    bad: List[str] = []
    for team in teams:
        raw = team_map.get(team)
        status = normalize_team_status(raw) if raw not in (None, "") else MISSING
        result["teams"][team] = {
            "status": status,
            "reason": None if status == SUBMITTED else (
                "team_not_submitted" if status == NOT_SUBMITTED else "team_report_missing"
            ),
        }
        if status != SUBMITTED:
            bad.append(f"{team}:{status}")
            if not result["reason"]:
                result["reason"] = "availability_team_not_submitted" if status == NOT_SUBMITTED else "availability_team_report_missing"
    if bad:
        result["status"] = "unknown"
        result["reason"] = result["reason"] + ":" + ",".join(bad)
        return result
    result["eligible"] = True
    result["status"] = SUBMITTED
    result["reason"] = None
    return result


def assess_pick_availability(
    match_key: str,
    issued_at: Any,
    event: Optional[Mapping[str, Any]],
    injuries_data: Any,
    now: Any = None,
) -> Dict[str, Any]:
    """Availability eligibility for a prediction emitted at ``issued_at``.

    A report timestamped after emission cannot retroactively make the pick
    eligible; the team status remains unknown at emission time.
    """
    current = _as_utc(now)
    assessment = assess_event_availability(match_key, event, injuries_data, current)
    out = {**assessment, "issued_at": str(issued_at) if issued_at is not None else None}
    if not assessment.get("eligible"):
        return out
    issued = _parse_ts(issued_at)
    report_at = _parse_ts(assessment.get("official_report_at"))
    if issued is None:
        out.update(eligible=False, reason="issued_at_invalid")
        return out
    if report_at is None:
        out.update(eligible=False, reason="availability_report_timestamp_missing")
        return out
    if report_at > issued:
        out.update(eligible=False, reason="availability_report_after_issued_at")
        return out
    age_min = (issued - report_at).total_seconds() / 60.0
    if age_min > MAX_REPORT_AGE_MINUTES:
        out.update(eligible=False, reason="availability_report_stale_at_emission")
    return out


def _report_event_summary(injuries_data: Any, state: Mapping[str, Any]) -> Dict[str, Any]:
    by_event = injuries_data.get("by_event") if isinstance(injuries_data, Mapping) else None
    by_event = by_event if isinstance(by_event, Mapping) else {}
    eligible_events: List[str] = []
    excluded_events: Dict[str, str] = {}
    excluded_event_details: Dict[str, Dict[str, str]] = {}
    cells = {"submitted": 0, "not_submitted": 0, "missing": 0, "unknown": 0}
    team_statuses: Dict[str, str] = {}
    team_issues: Dict[str, str] = {}
    if state.get("status") == "ok":
        for match_key, game in sorted(by_event.items()):
            teams = game.get("teams") if isinstance(game, Mapping) and isinstance(game.get("teams"), Mapping) else {}
            if len(teams) < 2:
                excluded_events[str(match_key)] = "event_teams_incomplete"
                excluded_event_details[str(match_key)] = {
                    str(team).upper(): normalize_team_status(raw) for team, raw in teams.items()
                }
                for team in teams:
                    status = normalize_team_status(teams[team])
                    cells[status if status in cells else "unknown"] += 1
                    if status != SUBMITTED:
                        team_issues[str(team).upper()] = status
                continue
            bad = []
            detail = {}
            for team, raw in sorted(teams.items()):
                status = normalize_team_status(raw)
                cells[status if status in cells else "unknown"] += 1
                team_statuses[str(team).upper()] = status
                detail[str(team).upper()] = status
                if status != SUBMITTED:
                    bad.append(f"{team}:{status}")
                    team_issues[str(team).upper()] = status
            if bad:
                reason = "availability_team_not_submitted" if any(
                    normalize_team_status(raw) == NOT_SUBMITTED for raw in teams.values()
                ) else "availability_team_report_missing"
                excluded_events[str(match_key)] = reason + ":" + ",".join(bad)
                excluded_event_details[str(match_key)] = detail
            else:
                eligible_events.append(str(match_key))
    return {
        "eligible_event_keys": eligible_events,
        "excluded_event_keys": excluded_events,
        "excluded_event_details": excluded_event_details,
        "team_cells": cells,
        "team_statuses": team_statuses,
        "team_issues": team_issues,
    }


def assess_availability_coverage(
    market_data: Any,
    injuries_data: Any,
    now: Any = None,
) -> Dict[str, Any]:
    """Event and opportunity coverage under the R7 event-level policy."""
    current = _as_utc(now)
    state = report_state(injuries_data, current)
    report_summary = _report_event_summary(injuries_data, state)
    events = market_data.get("events") if isinstance(market_data, Mapping) and isinstance(market_data.get("events"), Mapping) else {}
    props = market_data.get("props") if isinstance(market_data, Mapping) and isinstance(market_data.get("props"), list) else []
    assessments: Dict[str, Dict[str, Any]] = {}
    for match_key, event in sorted(events.items()):
        assessments[str(match_key)] = assess_event_availability(str(match_key), event, injuries_data, current)
    eligible_market_keys = sorted(k for k, a in assessments.items() if a.get("eligible"))
    excluded_market: Dict[str, str] = {
        k: str(a.get("reason") or a.get("status"))
        for k, a in assessments.items() if not a.get("eligible")
    }
    excluded_by_reason: Dict[str, int] = {}
    for reason in excluded_market.values():
        key = reason.split(":", 1)[0]
        excluded_by_reason[key] = excluded_by_reason.get(key, 0) + 1
    props_eligible = 0
    props_excluded = 0
    prop_reasons: Dict[str, int] = {}
    for prop in props:
        if not isinstance(prop, Mapping):
            props_excluded += 1
            prop_reasons["invalid_prop"] = prop_reasons.get("invalid_prop", 0) + 1
            continue
        key = str(prop.get("match_key") or "")
        assessment = assessments.get(key)
        if assessment and assessment.get("eligible"):
            props_eligible += 1
        else:
            props_excluded += 1
            reason = (
                str(assessment.get("reason") or "event_not_in_market_events")
                if assessment else "event_not_in_market_events"
            ).split(":", 1)[0]
            prop_reasons[reason] = prop_reasons.get(reason, 0) + 1
    eligible_teams = sorted({
        team
        for key in report_summary["eligible_event_keys"]
        for team in _event_teams({}, key)
    })
    excluded_teams: Dict[str, str] = {
        team: ("availability_team_not_submitted" if status == NOT_SUBMITTED else "availability_team_report_missing")
        for team, status in sorted(report_summary["team_issues"].items())
    }
    # ------------------------------------------------------------------
    # Explicit units for availability diagnostics (Fase 15):
    # events, team-event records and unique teams are different units.
    # ------------------------------------------------------------------
    try:
        import config as _config
        from zoneinfo import ZoneInfo
        tz_name = getattr(_config, "TIMEZONE", "America/Bogota")
        try:
            local_tz = ZoneInfo(tz_name)
        except Exception:
            local_tz = ZoneInfo("UTC")
    except Exception:
        tz_name = "UTC"
        from zoneinfo import ZoneInfo
        local_tz = ZoneInfo("UTC")

    by_event_map = injuries_data.get("by_event") if isinstance(injuries_data, Mapping) and isinstance(injuries_data.get("by_event"), Mapping) else {}
    report_error = state["status"] == "error"
    report_missing = state["status"] == "missing"
    report_stale = state["status"] == "stale"
    record_counts = Counter({"submitted": 0, "not_submitted": 0, "no_record": 0, "unknown": 0, "error": 0})
    records_by_event: Dict[str, List[Tuple[str, str]]] = {}
    all_teams: set = set()
    for match_key, event in sorted(events.items()):
        event_obj = event if isinstance(event, Mapping) else {}
        teams = _event_teams(event_obj, str(match_key))
        game = by_event_map.get(match_key) if isinstance(by_event_map.get(match_key), Mapping) else None
        teams_status = game.get("teams") if isinstance(game, Mapping) and isinstance(game.get("teams"), Mapping) else {}
        rows: List[Tuple[str, str]] = []
        if not teams:
            if teams_status:
                teams = [str(k).upper() for k in teams_status.keys()]
            else:
                teams = [""]
        for team in teams:
            team_upper = str(team or "").upper()
            if team_upper:
                all_teams.add(team_upper)
            if report_error:
                status_key = "error"
            elif report_missing:
                status_key = "no_record"
            elif game is None:
                status_key = "no_record"
            else:
                raw = teams_status.get(team_upper) if team_upper else None
                raw_text = str(raw or "").strip().lower()
                normalized = normalize_team_status(raw)
                if normalized == SUBMITTED:
                    status_key = "submitted"
                elif normalized == NOT_SUBMITTED:
                    status_key = "not_submitted"
                elif raw_text in ("", "missing", "absent", "none") or not raw_text:
                    status_key = "no_record"
                elif normalized == UNKNOWN:
                    status_key = "unknown"
                else:
                    status_key = "unknown"
            rows.append((team_upper, status_key))
            record_counts[status_key] += 1
        records_by_event[str(match_key)] = rows
    team_records_total = sum(record_counts.values())
    event_statuses: Dict[str, str] = {}
    for match_key, rows in records_by_event.items():
        if state["status"] not in ("ok",):
            event_statuses[match_key] = "error" if report_error else ("stale" if report_stale else "no_record")
            continue
        statuses = [status_key for _, status_key in rows]
        if statuses and all(s == "submitted" for s in statuses):
            event_statuses[match_key] = "submitted"
        elif any(s == "not_submitted" for s in statuses):
            event_statuses[match_key] = "not_submitted"
        elif any(s == "error" for s in statuses):
            event_statuses[match_key] = "error"
        elif any(s == "unknown" for s in statuses):
            event_statuses[match_key] = "unknown"
        else:
            event_statuses[match_key] = "no_record"
    events_total_units = len(events)
    events_in_report = sum(1 for key in events if key in by_event_map)
    events_eligible_units = sum(1 for key in events if event_statuses.get(key) == "submitted")
    events_with_not_submitted = sum(1 for key, rows in records_by_event.items() if any(s == "not_submitted" for _, s in rows))
    events_with_no_record = sum(1 for key, rows in records_by_event.items() if any(s == "no_record" for _, s in rows))
    events_with_error_or_stale = sum(1 for key in events if event_statuses.get(key) in ("error", "stale"))

    # Unique teams: distinct franchises (not two slots per game).
    team_status_sets: Dict[str, set] = {}
    for rows in records_by_event.values():
        for team, status_key in rows:
            if team:
                team_status_sets.setdefault(team, set()).add(status_key)
    unique_teams_total = len(team_status_sets)
    unique_teams_all_submitted = sum(1 for st in team_status_sets.values() if st == {"submitted"})
    unique_teams_any_not_submitted = sum(1 for st in team_status_sets.values() if "not_submitted" in st)
    unique_teams_any_no_record = sum(1 for st in team_status_sets.values() if "no_record" in st)
    unique_teams_any_error = sum(1 for st in team_status_sets.values() if "error" in st)
    unique_teams_any_unknown = sum(1 for st in team_status_sets.values() if "unknown" in st)
    teams_by_worst: Dict[str, int] = {}
    severity = {"error": 0, "not_submitted": 1, "unknown": 2, "no_record": 3, "submitted": 4}
    for st in team_status_sets.values():
        worst = min(st, key=lambda x: severity.get(x, 9))
        teams_by_worst[worst] = teams_by_worst.get(worst, 0) + 1

    # Current opportunities: event keys that actually have props in this snapshot.
    props_count_by_event: Dict[str, int] = {}
    for prop in props:
        if isinstance(prop, Mapping) and prop.get("match_key"):
            key = str(prop.get("match_key"))
            props_count_by_event[key] = props_count_by_event.get(key, 0) + 1
    opportunity_event_keys = sorted(k for k in props_count_by_event if props_count_by_event[k] > 0)
    opportunity_event_keys_present = [k for k in opportunity_event_keys if k in events]
    opp_records = [status_key for k in opportunity_event_keys_present for _, status_key in records_by_event.get(k, [])]
    opp_counts = Counter(opp_records)
    opp_events_eligible = sum(1 for k in opportunity_event_keys_present if event_statuses.get(k) == "submitted")
    opp_events_excluded = len(opportunity_event_keys_present) - opp_events_eligible

    # Event date range in local timezone and UTC.
    local_dates: List[str] = []
    start_values: List[datetime] = []
    for match_key, event in events.items():
        if not isinstance(event, Mapping):
            continue
        dt = _parse_ts(event.get("start_time"))
        if dt is None:
            continue
        start_values.append(dt)
        local_dates.append(dt.astimezone(local_tz).date().isoformat())
    date_range_units = {
        "start": min(local_dates) if local_dates else None,
        "end": max(local_dates) if local_dates else None,
        "distinct_dates": sorted(set(local_dates)),
        "timezone": tz_name,
        "start_utc": min(start_values).isoformat() if start_values else None,
        "end_utc": max(start_values).isoformat() if start_values else None,
    }

    report_eligible = len(report_summary["eligible_event_keys"])
    report_excluded = len(report_summary["excluded_event_keys"])
    if state["status"] != "ok":
        overall_status = "not_submitted" if state["status"] == "not_submitted" else (
            "stale" if state["status"] == "stale" else "error" if state["status"] == "error" else "missing"
        )
        overall_reason = state["reason"]
    elif report_eligible <= 0:
        overall_status = "not_submitted"
        overall_reason = "availability_no_fully_submitted_events"
    else:
        overall_status = "ok"
        overall_reason = None
    return {
        "policy": POLICY_ID,
        "status": overall_status,
        "reason": overall_reason,
        "official_report_status": state["status"],
        "official_report_reason": state["reason"],
        "official_report_at": state["official_report_at"],
        "report_age_minutes": state["age_minutes"],
        "fresh": bool(state["fresh"]),
        "reported_events": len((injuries_data or {}).get("by_event") or {}) if isinstance(injuries_data, Mapping) else 0,
        "report_events_total": report_eligible + report_excluded,
        "report_events_eligible": report_eligible,
        "report_events_excluded": report_excluded,
        "report_eligible_event_keys": report_summary["eligible_event_keys"],
        "report_excluded_event_keys": report_summary["excluded_event_keys"],
        "report_excluded_event_details": report_summary["excluded_event_details"],
        "team_cells": report_summary["team_cells"],
        "eligible_teams": eligible_teams,
        "excluded_teams": excluded_teams,
        "market_events_total": len(events),
        "market_events_eligible": len(eligible_market_keys),
        "market_events_excluded": len(excluded_market),
        "eligible_market_event_keys": eligible_market_keys,
        "excluded_market_event_keys": excluded_market,
        "excluded_market_by_reason": excluded_by_reason,
        "opportunities_total": len(props),
        "opportunities_eligible": props_eligible,
        "opportunities_excluded": props_excluded,
        "opportunity_exclusion_reasons": prop_reasons,
        "event_assessments": assessments,
        "events_total": events_total_units,
        "events_in_official_report": events_in_report,
        "events_eligible": events_eligible_units,
        "events_with_not_submitted": events_with_not_submitted,
        "events_with_no_record": events_with_no_record,
        "events_with_error_or_stale": events_with_error_or_stale,
        "events_missing_from_report": max(0, events_total_units - events_in_report),
        "team_event_records_total": team_records_total,
        "team_event_records_by_status": dict(sorted(record_counts.items())),
        "team_event_records_submitted": int(record_counts.get("submitted", 0)),
        "team_event_records_not_submitted": int(record_counts.get("not_submitted", 0)),
        "team_event_records_no_record": int(record_counts.get("no_record", 0)),
        "team_event_records_unknown": int(record_counts.get("unknown", 0)),
        "team_event_records_error": int(record_counts.get("error", 0)),
        "team_event_records_stale": team_records_total if report_stale else 0,
        "teams_unique_total": unique_teams_total,
        "teams_unique_all_records_submitted": unique_teams_all_submitted,
        "teams_unique_with_any_not_submitted": unique_teams_any_not_submitted,
        "teams_unique_with_any_no_record": unique_teams_any_no_record,
        "teams_unique_with_any_error": unique_teams_any_error,
        "teams_unique_with_any_unknown": unique_teams_any_unknown,
        "teams_by_worst_status": dict(sorted(teams_by_worst.items())),
        "current_opportunity_scope_available": props is not None,
        "current_opportunity_events_total": len(opportunity_event_keys_present),
        "current_opportunity_events_eligible": opp_events_eligible,
        "current_opportunity_events_excluded": opp_events_excluded,
        "current_opportunity_team_event_records_total": len(opp_records),
        "current_opportunity_team_event_records_submitted": int(opp_counts.get("submitted", 0)),
        "current_opportunity_team_event_records_not_submitted": int(opp_counts.get("not_submitted", 0)),
        "current_opportunity_team_event_records_no_record": int(opp_counts.get("no_record", 0)),
        "current_opportunity_team_event_records_error": int(opp_counts.get("error", 0)),
        "date_range": date_range_units,
        "units": {
            "event": "Partido del calendario de mercado en el snapshot.",
            "team_event_record": "Posición de un equipo en un partido (registro equipo-partido; hasta 2 por partido).",
            "unique_team": "Franquicia única en el calendario; no equivale a una posición equipo-partido.",
            "opportunity": "Fila de props del snapshot de mercado (no es oferta deduplicada).",
            "coverage_note": "La cobertura de availability es R7; no es el umbral 98 % de resultados confirmados del protocolo.",
        },
        "coverage_note": "Cobertura de disponibilidad por evento (R7); no es el umbral 98 % de resultados confirmados del experimento.",
    }


def annotate_market_availability(
    market_data: Any,
    injuries_data: Any,
    now: Any = None,
) -> Tuple[Any, Dict[str, Any]]:
    """Return an annotated deep copy of market data plus coverage summary."""
    annotated = copy.deepcopy(market_data) if isinstance(market_data, (dict, list)) else market_data
    coverage = assess_availability_coverage(annotated, injuries_data, now)
    if isinstance(annotated, dict):
        events = annotated.get("events") if isinstance(annotated.get("events"), dict) else {}
        for match_key, event in events.items():
            if isinstance(event, dict):
                assessment = coverage["event_assessments"].get(str(match_key), {})
                event["availability"] = assessment
                event["availability_status"] = assessment.get("status")
                event["availability_eligible"] = bool(assessment.get("eligible"))
                event["availability_reason"] = assessment.get("reason")
        props = annotated.get("props") if isinstance(annotated.get("props"), list) else []
        for prop in props:
            if not isinstance(prop, dict):
                continue
            assessment = coverage["event_assessments"].get(str(prop.get("match_key") or ""))
            if assessment:
                eligible = bool(assessment.get("eligible"))
                status = assessment.get("status") if eligible else "unknown"
                reason = assessment.get("reason")
            else:
                eligible = False
                status = "unknown"
                reason = "event_not_in_market_events"
            prop["availability_eligible"] = eligible
            prop["availability_status"] = status
            prop["availability_reason"] = reason
    return annotated, coverage
