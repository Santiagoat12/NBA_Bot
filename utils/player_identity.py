"""Temporal player-team-match identity guards for pregame props.

The guard is intentionally conservative: a prop can only be used if the player
maps by *exact* canonical/normalized name (no fuzzy matching) to a unique roster
entry whose team is one of the two teams of the same event and whose affiliation
evidence is valid for the sports date (and roster snapshot time when required).
Absence from an injury report is never used as evidence of team affiliation.
"""
from __future__ import annotations

import copy
import re
from collections import Counter
from datetime import date, datetime, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from utils.player_aliases import canonical_player
from utils.teams import normalize_name, team_to_abbr

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
VERIFIED = "verified"
CONTRADICTORY = "contradictory"
UNKNOWN = "unknown"
_MATCH_DATE_RE = re.compile(r"_(\d{4}-\d{2}-\d{2})$")


def _parse_dt(value: Any) -> Optional[datetime]:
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
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _parse_date(value: Any) -> Optional[date]:
    if value in (None, ""):
        return None
    if isinstance(value, date) and not isinstance(value, datetime):
        return value
    dt = _parse_dt(value)
    if dt is not None:
        return dt.astimezone(ET).date()
    try:
        return date.fromisoformat(str(value).strip()[:10])
    except ValueError:
        return None


def _team_abbr(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    return (team_to_abbr(text) or text.upper()).strip().upper()


def _player_key(name: Any) -> str:
    return normalize_name(canonical_player(str(name or "").strip()))


def _event_teams(event: Mapping[str, Any], match_key: str = "") -> Tuple[str, str]:
    home = _team_abbr(event.get("home_abbr"))
    away = _team_abbr(event.get("away_abbr"))
    if (not home or not away) and match_key:
        parts = str(match_key).split("_")
        if len(parts) >= 4 and parts[1].lower() == "vs":
            home = home or _team_abbr(parts[2])
            away = away or _team_abbr(parts[0])
    return home, away


def _event_date(match_key: str, event: Mapping[str, Any]) -> Tuple[Optional[date], Optional[str]]:
    match_date = None
    found = _MATCH_DATE_RE.search(str(match_key or ""))
    if found:
        try:
            match_date = date.fromisoformat(found.group(1))
        except ValueError:
            match_date = None
    start_dt = _parse_dt(event.get("start_time"))
    start_date = start_dt.astimezone(ET).date() if start_dt else None
    if match_date and start_date and match_date != start_date:
        return match_date, "event_date_mismatch"
    return match_date or start_date, None


def _roster_entry_key(entry: Mapping[str, Any], fallback_key: str = "") -> str:
    raw = entry.get("player") or fallback_key
    return _player_key(raw)


def build_roster_index(player_stats: Any) -> Dict[str, List[Dict[str, Any]]]:
    """Exact-name index. Multiple entries under the same key are preserved."""
    index: Dict[str, List[Dict[str, Any]]] = {}
    if not isinstance(player_stats, Mapping):
        return index
    for raw_key, entry in player_stats.items():
        if not isinstance(entry, Mapping):
            continue
        display = str(entry.get("player") or raw_key or "").strip()
        key = _roster_entry_key(entry, str(raw_key or ""))
        if not key:
            continue
        record = dict(entry)
        record["_roster_key"] = key
        record["_roster_display"] = display
        index.setdefault(key, []).append(record)
        # Also allow exact normalized display key when aliases differ.
        display_key = normalize_name(display)
        if display_key and display_key != key:
            bucket = index.setdefault(display_key, [])
            if record not in bucket:
                bucket.append(record)
    return index


def _affiliation_from_history(
    entry: Mapping[str, Any],
    event_date: Optional[date],
) -> Tuple[Optional[str], Optional[str], Optional[str], Optional[str], Dict[str, Any]]:
    history = entry.get("team_history") or entry.get("affiliations")
    if not isinstance(history, list) or not history:
        return None, None, "roster_snapshot", None, {}
    if event_date is None:
        return None, None, "team_history", "event_date_unknown", {}
    active: List[Dict[str, Any]] = []
    for item in history:
        if not isinstance(item, Mapping):
            continue
        start = _parse_date(item.get("valid_from") or item.get("from") or item.get("start_date"))
        end = _parse_date(item.get("valid_to") or item.get("to") or item.get("end_date"))
        if start is not None and event_date < start:
            continue
        if end is not None and event_date > end:
            continue
        active.append(dict(item))
    if not active:
        return None, None, "team_history", "affiliation_not_valid_on_event_date", {"history_entries": len(history)}
    teams = {_team_abbr(item.get("team")) for item in active if _team_abbr(item.get("team"))}
    if len(teams) != 1:
        return None, None, "team_history", "affiliation_history_ambiguous", {"active_teams": sorted(teams)}
    chosen = active[0]
    team = next(iter(teams))
    player_id = chosen.get("player_id") or entry.get("player_id")
    return team, str(player_id) if player_id not in (None, "") else None, "team_history", None, {
        "valid_from": chosen.get("valid_from") or chosen.get("from") or chosen.get("start_date"),
        "valid_to": chosen.get("valid_to") or chosen.get("to") or chosen.get("end_date"),
    }


def verify_prop_identity(
    prop: Mapping[str, Any],
    event: Optional[Mapping[str, Any]],
    roster_index: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    roster_meta: Optional[Mapping[str, Any]] = None,
    require_capture: bool = True,
    now: Any = None,
) -> Dict[str, Any]:
    """Return verified/contradictory/unknown identity status and precise reason."""
    prop = prop if isinstance(prop, Mapping) else {}
    event = event if isinstance(event, Mapping) else None
    raw_name = str(prop.get("player") or "").strip()
    canonical_name = canonical_player(raw_name) if raw_name else ""
    player_key = _player_key(canonical_name)
    prop_match = str(prop.get("match_key") or "").strip()
    base: Dict[str, Any] = {
        "status": UNKNOWN,
        "reason": None,
        "player_key": player_key or None,
        "raw_name": raw_name or None,
        "canonical_name": canonical_name or None,
        "player_id": None,
        "player_team": None,
        "event_teams": [],
        "event_date_et": None,
        "evidence": {"source": "player_stats_snapshot"},
    }
    if event is None:
        base["reason"] = "event_missing"
        return base
    event_match = str(event.get("match_key") or prop_match).strip()
    if not prop_match or (event.get("match_key") and prop_match != event_match):
        base["status"] = CONTRADICTORY
        base["reason"] = "match_key_mismatch"
        return base
    home, away = _event_teams(event, event_match)
    if not home or not away or home == away:
        base["reason"] = "event_teams_incomplete"
        return base
    event_teams = sorted([home, away])
    base["event_teams"] = event_teams
    prop_home = _team_abbr(prop.get("home_abbr"))
    prop_away = _team_abbr(prop.get("away_abbr"))
    if (prop_home or prop_away) and sorted([prop_home, prop_away]) != event_teams:
        base["status"] = CONTRADICTORY
        base["reason"] = "prop_event_teams_mismatch"
        return base
    event_date, date_reason = _event_date(event_match, event)
    base["event_date_et"] = event_date.isoformat() if event_date else None
    if date_reason:
        base["status"] = CONTRADICTORY
        base["reason"] = date_reason
        return base
    if not raw_name or not player_key:
        base["reason"] = "player_name_missing"
        return base
    declared_canonical = str(prop.get("canonical_player") or "").strip()
    if declared_canonical and _player_key(declared_canonical) != player_key:
        base["status"] = CONTRADICTORY
        base["reason"] = "player_canonical_name_mismatch"
        return base
    if not isinstance(roster_index, Mapping) or not roster_index:
        base["reason"] = "roster_evidence_missing"
        return base
    entries = list(roster_index.get(player_key) or [])
    if not entries:
        base["reason"] = "player_identity_unknown"
        return base
    unique_entries = {}
    for entry in entries:
        team_token = _team_abbr(entry.get("team"))
        pid_token = str(entry.get("player_id") or "").strip()
        display_token = normalize_name(str(entry.get("player") or entry.get("_roster_display") or ""))
        token = (pid_token, team_token) if pid_token else (display_token, team_token)
        unique_entries[token] = dict(entry)
    if len(unique_entries) != 1:
        teams = sorted({_team_abbr(e.get("team")) for e in unique_entries.values() if _team_abbr(e.get("team"))})
        base["reason"] = "player_identity_ambiguous"
        base["evidence"]["ambiguous_teams"] = teams
        base["evidence"]["candidate_entries"] = len(unique_entries)
        return base
    entry = next(iter(unique_entries.values()))
    meta = dict(roster_meta) if isinstance(roster_meta, Mapping) else {}
    if meta.get("snapshot_id") is None and meta.get("id") is not None:
        meta["snapshot_id"] = meta.get("id")
    captured_dt = _parse_dt(
        meta.get("captured_at") or meta.get("created_at") or meta.get("snapshot_created_at")
    )
    captured_et_date = captured_dt.astimezone(ET).date() if captured_dt else None
    event_start = _parse_dt(event.get("start_time"))
    if require_capture:
        if captured_dt is None:
            base["reason"] = "roster_capture_timestamp_missing"
            return base
        if now is not None:
            current = _parse_dt(now)
            if current is not None and captured_dt > current:
                base["reason"] = "roster_capture_in_future"
                return base
        if event_date and captured_et_date and captured_et_date > event_date:
            base["reason"] = "roster_snapshot_after_event_date"
            return base
        if event_start is not None and captured_dt > event_start:
            base["reason"] = "roster_snapshot_after_event_start"
            return base
    team, player_id, temporal_basis, temporal_reason, history_evidence = _affiliation_from_history(entry, event_date)
    if temporal_reason:
        base["reason"] = temporal_reason
        base["evidence"].update(history_evidence)
        return base
    if temporal_basis == "roster_snapshot":
        team = _team_abbr(entry.get("team"))
        player_id = entry.get("player_id")
        player_id = str(player_id) if player_id not in (None, "") else None
    if not team:
        base["reason"] = "player_team_unknown"
        return base
    declared_team = _team_abbr(prop.get("player_team") or prop.get("team"))
    if declared_team and declared_team != team:
        base["status"] = CONTRADICTORY
        base["reason"] = "prop_player_team_mismatch"
        base["player_team"] = team
        base["player_id"] = player_id
        base["evidence"].update({
            "declared_player_team": declared_team,
            "resolved_player_team": team,
        })
        return base
    declared_player_id = str(prop.get("player_id") or "").strip()
    if declared_player_id and player_id and declared_player_id != str(player_id):
        base["status"] = CONTRADICTORY
        base["reason"] = "prop_player_id_mismatch"
        base["player_team"] = team
        base["player_id"] = player_id
        base["evidence"].update({
            "declared_player_id": declared_player_id,
            "resolved_player_id": str(player_id),
        })
        return base
    if team not in event_teams:
        base["status"] = CONTRADICTORY
        base["reason"] = "player_team_mismatch"
        base["player_team"] = team
        base["player_id"] = player_id
        base["evidence"]["resolved_player_team"] = team
        return base
    evidence = {
        "source": "player_stats_snapshot",
        "roster_snapshot_id": meta.get("snapshot_id"),
        "roster_captured_at": captured_dt.isoformat() if captured_dt else None,
        "roster_key": entry.get("_roster_key"),
        "roster_display": entry.get("_roster_display"),
        "player_id": player_id,
        "player_team": team,
        "event_teams": event_teams,
        "event_date_et": event_date.isoformat() if event_date else None,
        "event_start_time": event_start.isoformat() if event_start else None,
        "temporal_basis": temporal_basis,
        "valid_at": event_date.isoformat() if event_date else (captured_dt.isoformat() if captured_dt else None),
        "match_basis": "exact_canonical_name_unique_roster_entry",
        "fuzzy_matching_used": False,
    }
    if history_evidence:
        evidence["history"] = history_evidence
    base.update(
        status=VERIFIED,
        reason=None,
        player_key=player_key,
        player_id=player_id,
        player_team=team,
        evidence=evidence,
    )
    return base


def annotate_market_identity(
    market_data: Any,
    player_stats: Any,
    roster_meta: Optional[Mapping[str, Any]] = None,
    *,
    now: Any = None,
    require_capture: bool = True,
) -> Tuple[Any, Dict[str, Any]]:
    """Return annotated deep copy of market_data and identity summary."""
    annotated = copy.deepcopy(market_data) if isinstance(market_data, (dict, list)) else market_data
    summary: Dict[str, Any] = {
        "policy": "player_team_identity_exact_v1",
        "roster_snapshot": {
            "snapshot_id": (
                (roster_meta or {}).get("snapshot_id") or (roster_meta or {}).get("id")
            ) if isinstance(roster_meta, Mapping) else None,
            "captured_at": (
                (roster_meta or {}).get("captured_at") or (roster_meta or {}).get("created_at")
            ) if isinstance(roster_meta, Mapping) else None,
            "entries": len(player_stats) if isinstance(player_stats, Mapping) else 0,
        },
        "rows_total": 0,
        "rows_verified": 0,
        "rows_contradictory": 0,
        "rows_unknown": 0,
        "reasons": {},
        "unique_player_keys": 0,
        "verified_unique_player_keys": 0,
        "contradictory_unique_player_keys": 0,
        "unknown_unique_player_keys": 0,
    }
    if not isinstance(annotated, dict):
        return annotated, summary
    events = annotated.get("events") if isinstance(annotated.get("events"), Mapping) else {}
    props = annotated.get("props") if isinstance(annotated.get("props"), list) else []
    roster_index = build_roster_index(player_stats)
    reason_counts: Counter = Counter()
    player_status: Dict[str, set] = {}
    for prop in props:
        if not isinstance(prop, dict):
            summary["rows_total"] += 1
            summary["rows_unknown"] += 1
            reason_counts["invalid_prop_row"] += 1
            continue
        event = events.get(str(prop.get("match_key") or ""))
        result = verify_prop_identity(
            prop, event, roster_index,
            roster_meta=roster_meta,
            require_capture=require_capture,
            now=now,
        )
        prop["identity_status"] = result["status"]
        prop["identity_reason"] = result["reason"]
        prop["identity_eligible"] = result["status"] == VERIFIED
        prop["identity_player_team"] = result["player_team"]
        prop["identity_player_id"] = result["player_id"]
        prop["identity_evidence"] = result["evidence"]
        if prop.get("player") is not None:
            prop["player_identity_key"] = result["player_key"]
        summary["rows_total"] += 1
        summary[f"rows_{result['status']}"] += 1
        if result["reason"]:
            reason_counts[result["reason"]] += 1
        key = result["player_key"] or normalize_name(str(prop.get("player") or ""))
        if key:
            player_status.setdefault(key, set()).add(result["status"])
    summary["reasons"] = dict(sorted(reason_counts.items()))
    summary["unique_player_keys"] = len(player_status)
    for status_set in player_status.values():
        if status_set == {VERIFIED}:
            summary["verified_unique_player_keys"] += 1
        elif VERIFIED in status_set:
            summary["contradictory_unique_player_keys"] += 1
        elif CONTRADICTORY in status_set:
            summary["contradictory_unique_player_keys"] += 1
        else:
            summary["unknown_unique_player_keys"] += 1
    return annotated, summary
