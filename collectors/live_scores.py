"""Provisional ESPN live scoreboard/boxscore adapter (never final R8 evidence).

Reuses the ESPN event identity contract from ``collectors.results``. Live
snapshots always carry ``final=False`` and ``provisional=True``; final settlement
still requires independent NBA+ESPN evidence in the existing R8 flow.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import config
from collectors.results import ESPN_BASE, _espn_identity
from utils.player_aliases import canonical_player
from utils.rate_limiter import http_get_json
from utils.teams import normalize_name

LIVE_PROVIDER = "ESPN_live"
LIVE_PROVIDER_LABEL = "ESPN (provisional)"
LIVE_CACHE_PREFIX = "live"


def _utc(value: Any = None) -> datetime:
    if value is None:
        return datetime.now(timezone.utc)
    if isinstance(value, datetime):
        return value.astimezone(timezone.utc) if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return datetime.now(timezone.utc)
    return parsed.astimezone(timezone.utc) if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not num.is_integer() or num < 0:
        return None
    return int(num)


def _stat_count(value: Any) -> Optional[int]:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return _int_or_none(value)
    text = str(value).split("-")[0].strip()
    try:
        num = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or not num.is_integer() or num < 0:
        return None
    return int(num)


def fetch_espn_scoreboard(
    date_et: str, db=None, *, now: Optional[datetime] = None, force: bool = False
) -> Dict[str, Any]:
    now_dt = _utc(now)
    cache_key = f"{LIVE_CACHE_PREFIX}:scoreboard:{date_et}"
    if db is not None and not force:
        cached = db.get_live_provider_cache(cache_key, now_dt)
        if cached:
            return {
                "payload": cached.get("payload") or {},
                "captured_at": _utc(cached.get("captured_at")),
                "cache_key": cache_key,
                "cache_hit": True,
                "provider": "ESPN_scoreboard",
            }
    data = http_get_json(
        f"{ESPN_BASE}scoreboard?dates={str(date_et).replace('-', '')}",
        timeout=config.LIVE_PROVIDER_TIMEOUT_SECONDS,
        retries=1,
    ).data
    if db is not None:
        db.save_live_provider_cache(
            cache_key, "ESPN_scoreboard", data,
            captured_at=now_dt, ttl_seconds=config.LIVE_SCOREBOARD_CACHE_SECONDS,
        )
    return {
        "payload": data if isinstance(data, dict) else {},
        "captured_at": now_dt,
        "cache_key": cache_key,
        "cache_hit": False,
        "provider": "ESPN_scoreboard",
    }


def fetch_espn_summary(
    event_id: str, db=None, *, now: Optional[datetime] = None, force: bool = False
) -> Dict[str, Any]:
    now_dt = _utc(now)
    cache_key = f"{LIVE_CACHE_PREFIX}:summary:{event_id}"
    if db is not None and not force:
        cached = db.get_live_provider_cache(cache_key, now_dt)
        if cached:
            return {
                "payload": cached.get("payload") or {},
                "captured_at": _utc(cached.get("captured_at")),
                "cache_key": cache_key,
                "cache_hit": True,
                "provider": "ESPN_summary",
            }
    data = http_get_json(
        f"{ESPN_BASE}summary?event={event_id}",
        timeout=config.LIVE_PROVIDER_TIMEOUT_SECONDS,
        retries=1,
    ).data
    if db is not None:
        db.save_live_provider_cache(
            cache_key, "ESPN_summary", data,
            captured_at=now_dt, ttl_seconds=config.LIVE_CACHE_SECONDS,
        )
    return {
        "payload": data if isinstance(data, dict) else {},
        "captured_at": now_dt,
        "cache_key": cache_key,
        "cache_hit": False,
        "provider": "ESPN_summary",
    }


def find_espn_event(scoreboard_payload: Any, match_key: str) -> Optional[Dict[str, Any]]:
    payload = scoreboard_payload if isinstance(scoreboard_payload, dict) else {}
    for event in payload.get("events") or []:
        if not isinstance(event, dict):
            continue
        for competition in event.get("competitions") or []:
            if not isinstance(competition, dict):
                continue
            try:
                found_key, home, away, home_abbr, away_abbr, start = _espn_identity(
                    competition, expected_key=match_key
                )
            except Exception:
                continue
            if found_key == match_key:
                return {
                    "event": event,
                    "competition": competition,
                    "event_id": str(event.get("id") or (event.get("header") or {}).get("id") or ""),
                    "match_key": found_key,
                    "home": home_abbr,
                    "away": away_abbr,
                    "start_time": start.astimezone(timezone.utc).isoformat(),
                }
    return None


def _score_from_competition(competition: Dict[str, Any]) -> Tuple[Optional[int], Optional[int], Optional[str], Optional[str]]:
    competitors = competition.get("competitors") or []
    home = next((c for c in competitors if c.get("homeAway") == "home"), None)
    away = next((c for c in competitors if c.get("homeAway") == "away"), None)
    home_score = _int_or_none((home or {}).get("score"))
    away_score = _int_or_none((away or {}).get("score"))
    home_abbr = None
    away_abbr = None
    try:
        if home and away:
            h = home.get("team", {}) or {}
            a = away.get("team", {}) or {}
            home_abbr = h.get("abbreviation")
            away_abbr = a.get("abbreviation")
    except Exception:
        pass
    return home_score, away_score, home_abbr, away_abbr


def _parse_players(payload: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    players: Dict[str, Dict[str, Any]] = {}
    box = payload.get("boxscore") if isinstance(payload.get("boxscore"), dict) else {}
    for team in box.get("players") or []:
        if not isinstance(team, dict):
            continue
        team_id = str((team.get("team") or {}).get("id") or "")
        groups = team.get("statistics") or []
        for group in groups:
            if not isinstance(group, dict):
                continue
            labels = [str(x) for x in (group.get("labels") or [])]
            for entry in group.get("athletes") or []:
                if not isinstance(entry, dict):
                    continue
                athlete = entry.get("athlete") or {}
                name = str(athlete.get("displayName") or "").strip()
                if not name:
                    continue
                ident = normalize_name(canonical_player(name))
                if ident in players:
                    raise ValueError("Jugador ambiguo en boxscore live")
                dnp_raw = entry.get("didNotPlay")
                did_not_play = bool(dnp_raw) if isinstance(dnp_raw, bool) else False
                stats: Dict[str, Optional[int]] = {}
                if not did_not_play:
                    raw = dict(zip(labels, entry.get("stats") or []))
                    base = {
                        "player_points": _stat_count(raw.get("PTS")),
                        "player_rebounds": _stat_count(raw.get("REB")),
                        "player_assists": _stat_count(raw.get("AST")),
                        "player_threes": _stat_count(raw.get("3PT")),
                    }
                    stats.update({k: v for k, v in base.items() if v is not None})
                    p = base.get("player_points")
                    r = base.get("player_rebounds")
                    a = base.get("player_assists")
                    if p is not None and r is not None and a is not None:
                        stats.update(
                            player_pra=p + r + a,
                            player_pr=p + r,
                            player_pa=p + a,
                            player_ra=r + a,
                        )
                players[ident] = {
                    "name": name,
                    "player_id": str(athlete.get("id") or athlete.get("personId") or ""),
                    "team_id": team_id,
                    "played": not did_not_play,
                    "did_not_play": did_not_play,
                    "stats": stats,
                }
    return players


def normalize_live_summary(
    match_key: str,
    event_id: str,
    summary_payload: Any,
    *,
    scoreboard_event: Optional[Dict[str, Any]] = None,
    captured_at: Optional[datetime] = None,
    observed_at: Optional[datetime] = None,
) -> Dict[str, Any]:
    payload = summary_payload if isinstance(summary_payload, dict) else {}
    header = payload.get("header") or {}
    if str(header.get("id")) != str(event_id):
        raise ValueError("Evento ESPN live incorrecto")
    competitions = header.get("competitions") or []
    if len(competitions) != 1:
        raise ValueError("Evento ESPN live ambiguo")
    competition = competitions[0]
    key, home_team, away_team, home_abbr, away_abbr, start = _espn_identity(
        competition, expected_key=match_key
    )
    if key != match_key:
        raise ValueError("Fecha o equipos ESPN live no coinciden")
    status = competition.get("status") or (scoreboard_event or {}).get("status") or {}
    kind = status.get("type") or {}
    state = str(kind.get("state") or "").lower()
    if state not in ("pre", "in", "post"):
        raise ValueError("Estado live ESPN no reconocido")
    period = _int_or_none(status.get("period"))
    clock_raw = status.get("displayClock")
    if clock_raw in (None, ""):
        clock_raw = status.get("clock")
    clock = None if clock_raw in (None, "") else str(clock_raw)
    description = str(
        kind.get("shortDetail") or kind.get("detail") or kind.get("description") or kind.get("name") or ""
    ).strip()
    home_score, away_score, sb_home, sb_away = _score_from_competition(competition)
    # Scoreboard event carries a separate status/score; disagreement is a visible conflict.
    conflict_reason = None
    if isinstance(scoreboard_event, dict):
        sb_competition = (scoreboard_event.get("competitions") or [{}])[0]
        s_home, s_away, _, _ = _score_from_competition(sb_competition)
        sb_status = (scoreboard_event.get("status") or {}).get("type") or {}
        sb_state = str(sb_status.get("state") or "").lower()
        if sb_state in ("pre", "in", "post") and sb_state != state:
            conflict_reason = "scoreboard_summary_state_mismatch"
        elif (
            s_home is not None and s_away is not None
            and home_score is not None and away_score is not None
            and (s_home != home_score or s_away != away_score)
        ):
            conflict_reason = "scoreboard_summary_score_mismatch"
    try:
        players = _parse_players(payload)
    except Exception:
        raise
    if state == "in":
        combined = f"{kind.get('name', '')} {description}".lower()
        phase = "halftime" if ("halftime" in combined or "half" in combined and "end" in combined) else "live"
    elif state == "post":
        # Even a completed ESPN final is provisional until independent NBA+ESPN R8 agreement.
        phase = "final_pending_r8"
    else:
        phase = "scheduled"
    captured = _utc(captured_at)
    observed = _utc(observed_at)
    payload_view = {
        "match_key": str(match_key),
        "provider": LIVE_PROVIDER,
        "provider_label": LIVE_PROVIDER_LABEL,
        "event_id": str(event_id),
        "source": LIVE_PROVIDER,
        "source_url": f"{ESPN_BASE}summary?event={event_id}",
        "captured_at": captured.isoformat(),
        "observed_at": observed.isoformat(),
        "state": state,
        "phase": phase,
        "period": period,
        "clock": clock,
        "status_detail": description,
        "home": home_abbr,
        "away": away_abbr,
        "home_team": home_team,
        "away_team": away_team,
        "home_score": home_score,
        "away_score": away_score,
        "start_time": start.astimezone(timezone.utc).isoformat(),
        "players": players,
        "final": False,
        "provisional": True,
        "r8_confirmed": False,
        "conflict": bool(conflict_reason),
        "conflict_reason": conflict_reason,
        "policy": "live_provisional_espn_v1",
    }
    identity = {
        "match_key": str(match_key),
        "event_id": str(event_id),
        "home": home_abbr,
        "away": away_abbr,
        "start_time": start.astimezone(timezone.utc).isoformat(),
        "provider": LIVE_PROVIDER,
    }
    return {"payload": payload_view, "identity": identity, "phase": phase, "state": state,
            "final_pending": phase == "final_pending_r8", "conflict_reason": conflict_reason}
