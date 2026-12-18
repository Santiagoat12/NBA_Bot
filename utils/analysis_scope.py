"""America/Bogota analysis-day scope shared by refresh, APIs and replay.

The selected analysis day controls acquisition of player-prop details and all
inference inputs. Wide calendars (NBA schedule, prior days for rest/B2B) remain
auxiliary caches and never authorize emitting picks for another day.
"""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Dict, Iterable, Mapping, Optional
from zoneinfo import ZoneInfo

import config

SCOPE_POLICY = "analysis_scope_bogota_day_v1"
VALID_SCOPE_DAYS = ("today", "tomorrow")


def _tz(name: Optional[str] = None) -> ZoneInfo:
    try:
        return ZoneInfo(name or config.TIMEZONE)
    except Exception:
        return ZoneInfo("America/Bogota")


def parse_utc(value: Any) -> Optional[datetime]:
    if value in (None, ""):
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if ts > 10_000_000_000:
            ts /= 1000.0
        try:
            dt = datetime.fromtimestamp(ts, tz=timezone.utc)
        except (OverflowError, OSError, ValueError):
            return None
    else:
        try:
            dt = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
        except (TypeError, ValueError):
            return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def normalize_scope_day(value: Any = "today") -> str:
    raw = str(value or "today").strip().lower()
    aliases = {"hoy": "today", "manana": "tomorrow", "mañana": "tomorrow"}
    raw = aliases.get(raw, raw)
    if raw not in VALID_SCOPE_DAYS:
        raise ValueError("scope_day debe ser 'today' o 'tomorrow'")
    return raw


def resolve_analysis_scope(
    scope_day: Any = "today",
    *,
    now: Optional[datetime] = None,
    timezone_name: Optional[str] = None,
) -> Dict[str, Any]:
    """Resolve the requested local Bogota day to an explicit UTC half-open window."""
    day = normalize_scope_day(scope_day)
    tz = _tz(timezone_name)
    now_utc = parse_utc(now) if now is not None else datetime.now(timezone.utc)
    if now_utc is None:
        now_utc = datetime.now(timezone.utc)
    local_now = now_utc.astimezone(tz)
    offset = 1 if day == "tomorrow" else 0
    target = local_now.date() + timedelta(days=offset)
    start_local = datetime.combine(target, time.min, tzinfo=tz)
    end_local = datetime.combine(target + timedelta(days=1), time.min, tzinfo=tz)
    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)
    return {
        "policy": SCOPE_POLICY,
        "scope_day": day,
        "day": day,
        "label": "Hoy" if day == "today" else "Mañana",
        "target_date": target.isoformat(),
        "local_today": local_now.date().isoformat(),
        "timezone": getattr(tz, "key", None) or "America/Bogota",
        "start_utc": start_utc.isoformat(),
        "end_utc": end_utc.isoformat(),
        "start_local": start_local.isoformat(),
        "end_local": end_local.isoformat(),
        "resolved_at_utc": now_utc.isoformat(),
        "clock": {
            "now_utc": now_utc.isoformat(),
            "local_now": local_now.isoformat(),
            "timezone": getattr(tz, "key", None) or "America/Bogota",
        },
    }


def scope_from_dict(value: Any) -> Optional[Dict[str, Any]]:
    """Return a validated copy of a persisted scope (or None for legacy snapshots)."""
    if not isinstance(value, Mapping):
        return None
    start = parse_utc(value.get("start_utc"))
    end = parse_utc(value.get("end_utc"))
    target = value.get("target_date")
    if start is None or end is None or not target:
        return None
    if end <= start:
        return None
    out = dict(value)
    out["start_utc"] = start.isoformat()
    out["end_utc"] = end.isoformat()
    out["target_date"] = str(target)[:10]
    return out


def start_in_scope(start_value: Any, scope: Mapping[str, Any]) -> bool:
    start = parse_utc(start_value)
    if start is None:
        return False
    try:
        start_utc = parse_utc(scope.get("start_utc"))
        end_utc = parse_utc(scope.get("end_utc"))
    except AttributeError:
        return False
    if start_utc is None or end_utc is None:
        return False
    return start_utc <= start < end_utc


def scope_match_keys_from_schedule(
    games: Iterable[Mapping[str, Any]], scope: Mapping[str, Any]
) -> set[str]:
    keys: set[str] = set()
    for game in games or []:
        if not isinstance(game, Mapping):
            continue
        if game.get("postponed"):
            continue
        key = game.get("match_key")
        if key and start_in_scope(game.get("start_time"), scope):
            keys.add(str(key))
    return keys


def filter_colombia_to_scope(
    colombia: Mapping[str, Any], scope: Mapping[str, Any]
) -> Dict[str, Any]:
    """Additive copy containing only events/markets/props of the analysis scope."""
    result = dict(colombia or {})
    events = dict(result.get("events") or {})
    props = list(result.get("props") or [])
    markets = list(result.get("markets") or [])

    allowed: set[str] = set()
    for key, event in events.items():
        if isinstance(event, Mapping) and start_in_scope(
            event.get("start_time") or event.get("start"), scope
        ):
            allowed.add(str(key))
    # If an event lacks start_time but its rows carry a verifiable start time,
    # include the event only when those rows are inside the scope window.
    if events:
        for rows in (props, markets):
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                key = row.get("match_key")
                if key and str(key) in events and str(key) not in allowed:
                    if start_in_scope(row.get("start_time"), scope):
                        allowed.add(str(key))
    filtered_events = {
        key: value for key, value in events.items() if str(key) in allowed
    }

    def _keep(row: Any) -> bool:
        if not isinstance(row, Mapping):
            return False
        key = row.get("match_key")
        if key and str(key) in events:
            return str(key) in allowed
        # Rows without a listed event need their own timestamp inside the window.
        return start_in_scope(row.get("start_time"), scope)

    result["events"] = filtered_events
    result["props"] = [row for row in props if _keep(row)]
    result["markets"] = [row for row in markets if _keep(row)]
    # Preserve book_counts/errors/scraper_stats for lineage; optionally attach
    # counts of discarded out-of-scope rows without mutating original inputs.
    scope_summary = {
        "policy": SCOPE_POLICY,
        "target_date": scope.get("target_date"),
        "timezone": scope.get("timezone"),
        "events_before": len(events),
        "events_in_scope": len(filtered_events),
        "props_before": len(props),
        "props_in_scope": len(result["props"]),
        "markets_before": len(markets),
        "markets_in_scope": len(result["markets"]),
    }
    result["scope_filter"] = scope_summary
    return result


def filter_by_match_keys(
    colombia: Mapping[str, Any], match_keys: Optional[set[str]]
) -> Dict[str, Any]:
    if match_keys is None:
        return dict(colombia or {})
    keys = {str(k) for k in match_keys}
    result = dict(colombia or {})
    result["events"] = {
        k: v for k, v in (result.get("events") or {}).items() if str(k) in keys
    }
    result["props"] = [
        x for x in (result.get("props") or [])
        if not isinstance(x, Mapping) or str(x.get("match_key")) in keys
    ]
    result["markets"] = [
        x for x in (result.get("markets") or [])
        if not isinstance(x, Mapping) or str(x.get("match_key")) in keys
    ]
    return result


def scope_matches_date(scope: Any, target_date: str) -> bool:
    saved = scope_from_dict(scope)
    if saved is None:
        return False
    return str(saved.get("target_date")) == str(target_date)[:10]


def scope_is_today_or_tomorrow(scope: Mapping[str, Any], now: Optional[datetime] = None) -> bool:
    saved = scope_from_dict(scope)
    if saved is None:
        return False
    today = resolve_analysis_scope("today", now=now)
    tomorrow = resolve_analysis_scope("tomorrow", now=now)
    return saved["target_date"] in (today["target_date"], tomorrow["target_date"])
