"""Public NBA final boxscores. Never infer a result from elapsed time alone.

Primary NBA official evidence source (Fase 10): stats.nba.com V3 through the
``nba_api`` client (``ScheduleLeagueV2`` + ``BoxScoreSummaryV3`` +
``BoxScoreTraditionalV3``). ``BoxScoreSummaryV3.gameStatus == 3`` and
``period >= 4`` explicitly establish final status; ``gameTimeUTC`` supplies the
UTC start timestamp. The legacy ``cdn.nba.com`` endpoints remain below only for
explicit diagnostics/backward compatibility (they returned HTTP 403 in WSL).
Raw provider payloads are persisted append-only in ``result_raw_evidence``
before normalization whenever a Database instance supports it.
"""
import hashlib
import json
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from utils.rate_limiter import http_get_json
from utils.teams import make_match_key, normalize_name, team_to_abbr
from utils.player_aliases import canonical_player
from collectors.schedule_consensus import normalize_schedule

SCHEDULE_URL = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2_1.json"
BOX_URL = "https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{}.json"
NBA_STATS_PROVIDER = "stats.nba.com BoxScoreTraditionalV3+BoxScoreSummaryV3"
NBA_STATS_ENDPOINT = "stats.nba.com/stats/boxscoretraditionalv3+boxscoresummaryv3"
NBA_STATS_SOURCE_URL = "https://stats.nba.com/stats/boxscoretraditionalv3"
NBA_STATS_SUMMARY_URL = "https://stats.nba.com/stats/boxscoresummaryv3"
ESPN_RESULT_PROVIDER = "site.api.espn.com scoreboard+summary"


def _canonical_sha256(payload):
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def fetch_nba_schedule_games(timeout=20):
    """Fetch the official NBA schedule via stats.nba.com ScheduleLeagueV2."""
    from nba_api.stats.endpoints.scheduleleaguev2 import ScheduleLeagueV2

    payload = ScheduleLeagueV2(timeout=timeout).get_dict()
    games = normalize_schedule(payload)
    if not games:
        raise ValueError("Calendario NBA API vacío")
    return games


def _stats_count(value):
    if isinstance(value, bool):
        raise ValueError("Conteo NBA inválido")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError("Conteo NBA inválido")
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise ValueError("Conteo NBA inválido")
    return int(number)


def _stats_played(player):
    stats = player.get("statistics") if isinstance(player, dict) else {}
    stats = stats if isinstance(stats, dict) else {}
    minutes = str(stats.get("minutes") or "").strip()
    comment = str(player.get("comment") or "").strip().upper()
    if not minutes or minutes in ("0", "0:00", "00:00"):
        return False
    if "DNP" in comment or "DID NOT PLAY" in comment or "INACTIVE" in comment:
        return False
    return True


def _parse_aware_utc(value, *, label="Hora"):
    if value in (None, ""):
        raise ValueError(f"{label} ausente")
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):
        raise ValueError(f"{label} inválida")
    if parsed.tzinfo is None:
        raise ValueError(f"{label} sin zona")
    return parsed.astimezone(timezone.utc)


def _first_play_actual_start(espn_payload):
    """Return earliest ESPN play wallclock (actual tip evidence), if available."""
    if not isinstance(espn_payload, dict):
        return None
    candidates = []
    for play in espn_payload.get("plays") or []:
        if not isinstance(play, dict):
            continue
        raw = play.get("wallclock")
        if not raw:
            continue
        try:
            parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
        except (TypeError, ValueError):
            continue
        if parsed.tzinfo is None:
            continue
        candidates.append(parsed.astimezone(timezone.utc))
    return min(candidates) if candidates else None


def _temporal_fields(*, provider_start, scheduled_start, actual_start, captured_at, reschedule_evidence):
    """Explicit temporal semantics, keeping original provider timestamps intact."""
    def _iso(dt):
        if dt is None:
            return None
        if isinstance(dt, str):
            try:
                return _parse_aware_utc(dt, label="Captura").isoformat()
            except ValueError:
                return None
        return dt.astimezone(timezone.utc).isoformat()

    return {
        "provider_start_time": _iso(provider_start),
        "scheduled_start_time": _iso(scheduled_start),
        "actual_start_time": _iso(actual_start),
        "captured_at": _iso(captured_at),
        "reschedule_evidence": dict(reschedule_evidence or {}),
    }


def normalize_nba_stats_final(
    summary_payload,
    boxscore_payload,
    expected_key,
    expected_id,
    *,
    expected_start_time=None,
    captured_at=None,
):
    """Normalize official NBA Stats V3 summary+boxscore to the internal final contract.

    Returns ``None`` when the NBA summary explicitly says the game is not final
    (``gameStatus != 3``). Raises ``ValueError`` for identity, score, boxscore
    or timestamp inconsistencies.

    Temporal contract (Fase 13): ``gameTimeUTC`` is the scheduled provider start
    (matches official ``gameDateTimeUTC`` semantics), never presumed to be the
    measured actual tip-off. Original ``start_time`` is preserved for backwards
    compatibility and explicit semantic fields are added alongside it.
    """
    summary_root = summary_payload.get("boxScoreSummary") if isinstance(summary_payload, dict) else None
    if not isinstance(summary_root, dict):
        raise ValueError("Resumen NBA V3 ausente")
    if str(summary_root.get("gameId")) != str(expected_id):
        raise ValueError("Identificador NBA no coincide")
    status = int(summary_root.get("gameStatus") or 0)
    if status != 3:
        return None
    if int(summary_root.get("period") or 0) < 4:
        raise ValueError("Partido incompleto")
    start_raw = summary_root.get("gameTimeUTC")
    if not start_raw:
        raise ValueError("Hora NBA sin zona")
    start_utc = _parse_aware_utc(start_raw, label="Hora NBA")
    expected_scheduled_utc = None
    schedule_mismatch = None
    if expected_start_time:
        expected_scheduled_utc = _parse_aware_utc(expected_start_time, label="Hora de inicio esperada")
        schedule_mismatch = expected_scheduled_utc != start_utc
    box_root = boxscore_payload.get("boxScoreTraditional") if isinstance(boxscore_payload, dict) else None
    if not isinstance(box_root, dict):
        raise ValueError("Boxscore NBA V3 ausente")
    if str(box_root.get("gameId")) != str(expected_id):
        raise ValueError("Identificador NBA no coincide")
    home_box = box_root.get("homeTeam") or {}
    away_box = box_root.get("awayTeam") or {}
    if str(summary_root.get("homeTeamId")) != str(home_box.get("teamId")) or str(
        summary_root.get("awayTeamId")
    ) != str(away_box.get("teamId")):
        raise ValueError("Equipos NBA no coinciden con resumen")
    home = team_to_abbr(str(home_box.get("teamTricode") or ""))
    away = team_to_abbr(str(away_box.get("teamTricode") or ""))
    if not home or not away or home == away:
        raise ValueError("Equipos o fecha no coinciden")
    key = make_match_key(home, away, start_utc.astimezone(ZoneInfo("America/New_York")).date().isoformat())
    if key != expected_key:
        raise ValueError("Equipos o fecha no coinciden")
    if not isinstance(home_box.get("players"), list) or not home_box.get("players"):
        raise ValueError("Boxscore parcial: equipo local sin jugadores")
    if not isinstance(away_box.get("players"), list) or not away_box.get("players"):
        raise ValueError("Boxscore parcial: equipo visitante sin jugadores")
    home_score = _stats_count((home_box.get("statistics") or {}).get("points"))
    away_score = _stats_count((away_box.get("statistics") or {}).get("points"))
    if home_score == away_score:
        raise ValueError("Marcador final empatado")
    players = {}
    for team_box, team_abbr, score in ((home_box, home, home_score), (away_box, away, away_score)):
        points_total = 0
        for player in team_box.get("players") or []:
            if not isinstance(player, dict):
                raise ValueError("Jugador NBA inválido")
            name = " ".join(
                part for part in (str(player.get("firstName") or "").strip(),
                                  str(player.get("familyName") or "").strip()) if part
            ).strip()
            ident = normalize_name(canonical_player(name))
            if not ident or ident in players:
                raise ValueError("Identidad de jugador ambigua")
            played = _stats_played(player)
            stats = player.get("statistics") if isinstance(player.get("statistics"), dict) else {}
            values = {}
            if played:
                def count(key):
                    if key not in stats:
                        raise ValueError("Estadística de jugador ausente")
                    return _stats_count(stats.get(key))
                p = count("points")
                r = count("reboundsTotal")
                a = count("assists")
                t = count("threePointersMade")
                values = {
                    "player_points": p, "player_rebounds": r, "player_assists": a,
                    "player_threes": t, "player_pra": p + r + a, "player_pr": p + r,
                    "player_pa": p + a, "player_ra": r + a,
                }
                points_total += p
            players[ident] = {
                "player_id": str(player.get("personId") or ""),
                "name": name,
                "played": bool(played),
                "stats": values,
            }
        if points_total != score:
            raise ValueError("Boxscore parcial: puntos individuales no suman el marcador")
    meta = summary_payload.get("meta") if isinstance(summary_payload.get("meta"), dict) else {}
    reschedule_evidence = {
        "provider": "NBA",
        "provider_field": "BoxScoreSummaryV3.gameTimeUTC (scheduled)",
        "provider_game_time_utc_raw": start_raw,
        "official_schedule_start_time": (
            expected_scheduled_utc.isoformat() if expected_scheduled_utc else None
        ),
        "scheduled_start_time_mismatch": schedule_mismatch,
        "provider_game_code": summary_root.get("gameCode"),
        "provider_game_et_raw": summary_root.get("gameEt"),
        "provider_status_text": str(summary_root.get("gameStatusText") or ""),
        "explicit_reschedule_detected": bool(schedule_mismatch) if schedule_mismatch is not None else None,
    }
    temporal = _temporal_fields(
        provider_start=start_utc,
        scheduled_start=start_utc,
        actual_start=None,
        captured_at=captured_at,
        reschedule_evidence=reschedule_evidence,
    )
    return {
        "match_key": key,
        "game_id": str(expected_id),
        "source": "NBA",
        "final": True,
        "start_time": start_utc.isoformat(),
        **temporal,
        "scheduled_start_time_source": "stats.nba.com BoxScoreSummaryV3.gameTimeUTC",
        "provider_start_time_semantics": "scheduled",
        "home": home,
        "away": away,
        "home_score": home_score,
        "away_score": away_score,
        "players": players,
        "source_url": NBA_STATS_SOURCE_URL,
        "provider": NBA_STATS_PROVIDER,
        "provider_endpoint": NBA_STATS_ENDPOINT,
        "provider_game_status": status,
        "provider_period": int(summary_root.get("period") or 0),
        "provider_status_text": str(summary_root.get("gameStatusText") or ""),
        "provider_meta_time_raw": meta.get("time"),
        "provider_meta_time_note": "stats.nba.com meta.time is provider-local/not trusted as UTC; start_time uses summary.gameTimeUTC",
    }


def fetch_nba_stats_raw(game_id, timeout=20):
    """Fetch raw official NBA Stats V3 summary and, only if final, boxscore."""
    from nba_api.stats.endpoints import boxscoresummaryv3, boxscoretraditionalv3

    summary_payload = boxscoresummaryv3.BoxScoreSummaryV3(
        game_id=str(game_id), timeout=timeout
    ).get_dict()
    summary_root = summary_payload.get("boxScoreSummary") if isinstance(summary_payload, dict) else None
    if not isinstance(summary_root, dict) or str(summary_root.get("gameId")) != str(game_id):
        raise ValueError("Identificador NBA no coincide")
    status = int(summary_root.get("gameStatus") or 0)
    box_payload = None
    if status == 3:
        box_payload = boxscoretraditionalv3.BoxScoreTraditionalV3(
            game_id=str(game_id), timeout=timeout
        ).get_dict()
    return summary_payload, box_payload, status


def fetch_nba_final_candidate(
    match_key, nba_game_id, *, expected_start_time=None, captured_at=None, timeout=20,
):
    """Fetch raw + normalized NBA official final candidate without writing DB."""
    summary_payload, box_payload, status = fetch_nba_stats_raw(nba_game_id, timeout=timeout)
    raw_payload = {"summary": summary_payload, "boxscore": box_payload}
    raw_sha = _canonical_sha256(raw_payload)
    result = {
        "match_key": match_key,
        "game_id": str(nba_game_id),
        "provider_status": status,
        "raw_payload": raw_payload,
        "raw_payload_sha256": raw_sha,
        "captured_at": captured_at,
        "normalized": None,
        "error": None,
    }
    if status != 3:
        result["error"] = "not_final"
        return result
    try:
        normalized = normalize_nba_stats_final(
            summary_payload, box_payload, match_key, str(nba_game_id),
            expected_start_time=expected_start_time,
            captured_at=captured_at,
        )
    except Exception as exc:
        result["error"] = exc
        return result
    if normalized is not None:
        normalized["raw_payload_sha256"] = raw_sha
    result["normalized"] = normalized
    return result
FIELDS = {"player_points": "points", "player_rebounds": "reboundsTotal",
          "player_assists": "assists", "player_threes": "threePointersMade"}


def _count(value):
    number = float(value)
    if not math.isfinite(number) or number < 0 or not number.is_integer():
        raise ValueError("Conteo NBA inválido")
    return int(number)


def normalize_boxscore(payload, expected_key, expected_id):
    game = payload.get("game") or {}
    if str(game.get("gameId")) != str(expected_id):
        raise ValueError("Identificador NBA no coincide")
    if game.get("gameStatus") != 3:
        return None
    if int(game.get("period") or 0) < 4:
        raise ValueError("Partido incompleto")
    start = datetime.fromisoformat(game["gameTimeUTC"].replace("Z", "+00:00"))
    if start.tzinfo is None:
        raise ValueError("Hora NBA sin zona")
    home, away = game["homeTeam"], game["awayTeam"]
    h, a = team_to_abbr(home["teamTricode"]), team_to_abbr(away["teamTricode"])
    key = make_match_key(h, a, start.astimezone(ZoneInfo("America/New_York")).date().isoformat())
    if not h or not a or h == a or key != expected_key:
        raise ValueError("Equipos o fecha no coinciden")
    players = {}
    for team in (home, away):
        score = _count(team["score"])
        points = 0
        for player in team.get("players") or []:
            name = player.get("name") or " ".join([player.get("firstName", ""), player.get("familyName", "")])
            ident = normalize_name(canonical_player(name))
            if not ident or ident in players:
                raise ValueError("Identidad de jugador ambigua")
            played = str(player.get("played", "")).lower() in ("1", "true")
            stats = player.get("statistics") or {}
            values = {k: _count(stats[v]) for k, v in FIELDS.items()} if played else {}
            if played:
                points += values["player_points"]
                p, r, ast = (values[k] for k in ("player_points", "player_rebounds", "player_assists"))
                values.update(player_pra=p+r+ast, player_pr=p+r, player_pa=p+ast, player_ra=r+ast)
            players[ident] = dict(player_id=str(player.get("personId") or ""), name=name,
                                  played=played, stats=values)
        if not team.get("players") or points != score:
            raise ValueError("Boxscore parcial: puntos individuales no suman el marcador")
    hs, aws = _count(home["score"]), _count(away["score"])
    if hs == aws:
        raise ValueError("Marcador final empatado")
    start_utc = start.astimezone(timezone.utc)
    temporal = _temporal_fields(
        provider_start=start_utc,
        scheduled_start=start_utc,
        actual_start=None,
        captured_at=None,
        reschedule_evidence={"provider": "NBA_legacy_cdn", "explicit_reschedule_detected": None},
    )
    return dict(match_key=key, game_id=str(expected_id), source="NBA", final=True,
                start_time=start_utc.isoformat(), **temporal,
                scheduled_start_time_source="cdn.nba.com gameTimeUTC",
                provider_start_time_semantics="scheduled",
                home=h, away=a,
                home_score=hs, away_score=aws, players=players, source_url=BOX_URL.format(expected_id))


def _fetch_nba_result(db, match_key):
    """Fetch official NBA final evidence from stats.nba.com V3 (nba_api).

    The raw summary+boxscore payload is stored append-only in
    ``result_raw_evidence`` before normalization. ``gameStatus == 3`` in
    BoxScoreSummaryV3 is required; elapsed time is never sufficient.
    """
    snap = db.get_latest_snapshot("settlement_schedule")
    now = datetime.now(timezone.utc)
    if not snap or (now - datetime.fromisoformat(snap["created_at"])).total_seconds() > 3600:
        games = fetch_nba_schedule_games(timeout=20)
        db.save_snapshot("settlement_schedule", {"games": games})
    else:
        games = snap["data"]["games"]
    matches = [g for g in games if g["match_key"] == match_key and not g.get("postponed")]
    if len(matches) != 1:
        raise ValueError("Partido aplazado o sin identidad NBA única")
    ident = str(matches[0]["nba_game_id"])
    if not ident.isdigit():
        raise ValueError("Identificador NBA inválido")
    fetch_capture = datetime.now(timezone.utc)
    candidate = fetch_nba_final_candidate(
        match_key, ident, expected_start_time=matches[0].get("start_time"),
        captured_at=fetch_capture.isoformat(), timeout=20,
    )
    saved = None
    save_raw = getattr(db, "save_result_raw", None)
    if callable(save_raw):
        saved = save_raw(
            match_key, "NBA", ident, NBA_STATS_ENDPOINT,
            candidate.get("raw_payload") or {},
            captured_at=fetch_capture,
        )
    if isinstance(candidate.get("normalized"), dict) and saved:
        candidate["normalized"]["raw_payload_sha256"] = saved.get("payload_sha256") or candidate["raw_payload_sha256"]
    error = candidate.get("error")
    if error is not None and not isinstance(error, str):
        raise error
    if isinstance(error, str):
        if error != "not_final":
            raise ValueError(error)
        return None
    return candidate.get("normalized")


ESPN_BASE = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'


def _espn_identity(competition, expected_key=None):
    competitors=competition.get('competitors') or []
    home=next(c for c in competitors if c['homeAway']=='home')
    away=next(c for c in competitors if c['homeAway']=='away')
    h=team_to_abbr(home['team'].get('displayName') or home['team']['abbreviation'])
    a=team_to_abbr(away['team'].get('displayName') or away['team']['abbreviation'])
    start=datetime.fromisoformat(competition['date'].replace('Z','+00:00'))
    if not h or not a or h==a or start.tzinfo is None:
        raise ValueError('Identidad ESPN inválida')
    key=make_match_key(h,a,start.astimezone(ZoneInfo('America/New_York')).date().isoformat())
    if expected_key and key != expected_key:
        # A late tip can cross ET midnight; if the caller already holds the
        # official scheduled match_key and the teams match, keep the scheduled
        # sports date as identity basis (actual time remains explicit in
        # ``actual_start_time``). No time tolerance is applied here.
        parts = str(expected_key).split('_')
        if len(parts) >= 4 and parts[1].lower() == 'vs':
            exp_home, exp_away = team_to_abbr(parts[2]), team_to_abbr(parts[0])
            if {h, a} == {exp_home, exp_away} and h == exp_home and a == exp_away:
                key = str(expected_key)
    return key,home,away,h,a,start


def normalize_espn_summary(payload, expected_key, expected_id, *, expected_scheduled_start_time=None, captured_at=None):
    header=payload.get('header') or {}
    if str(header.get('id'))!=str(expected_id):raise ValueError('Evento ESPN incorrecto')
    competitions=header.get('competitions') or []
    if len(competitions)!=1:raise ValueError('Evento ESPN ambiguo')
    competition=competitions[0];status=competition.get('status') or {};kind=status.get('type') or {}
    if not kind.get('completed') or kind.get('state')!='post':return None
    if kind.get('name')!='STATUS_FINAL' or (status.get('period') is not None and int(status['period'])<4):
        raise ValueError('Final especial o incompleto: revisar reglas')
    key,home,away,h,a,start=_espn_identity(competition, expected_key=expected_key)
    if key!=expected_key:raise ValueError('Fecha o equipos ESPN no coinciden')
    provider_start_utc = start.astimezone(timezone.utc)
    actual_start = _first_play_actual_start(payload)
    scheduled_utc = None
    if expected_scheduled_start_time:
        scheduled_utc = _parse_aware_utc(expected_scheduled_start_time, label="Hora programada esperada")
    # ESPN's competition.date is the provider timestamp; only when the first
    # play wallclock falls in the same minute is it demonstrated to be an
    # actual-start (minute precision) timestamp rather than scheduled time.
    provider_is_actual_minute = None
    if actual_start is not None:
        provider_is_actual_minute = (
            provider_start_utc.replace(second=0, microsecond=0)
            == actual_start.replace(second=0, microsecond=0)
        )
    provider_semantics = "actual_start_minute" if provider_is_actual_minute is True else "unresolved"
    scores={str(c['team']['id']):_count(c['score']) for c in (home,away)}
    players={};seen_teams=set()
    for team in (payload.get('boxscore') or {}).get('players') or []:
        teamid=str(team['team']['id'])
        if teamid not in scores or teamid in seen_teams:raise ValueError('Equipo repetido o incorrecto')
        seen_teams.add(teamid);points=0
        groups=team.get('statistics') or []
        if len(groups)!=1:raise ValueError('Boxscore por períodos no compatible')
        group=groups[0];labels=group.get('labels') or []
        for entry in group.get('athletes') or []:
            athlete=entry.get('athlete') or {};name=athlete.get('displayName') or ''
            ident=normalize_name(canonical_player(name))
            if not ident or ident in players:raise ValueError('Jugador ambiguo')
            if not isinstance(entry.get('didNotPlay'),bool):raise ValueError('Participación no confirmada')
            played=not entry['didNotPlay'];values={}
            if played:
                stat=dict(zip(labels,entry.get('stats') or []))
                values={k:_count(stat[label].split('-')[0]) for k,label in
                        (('player_points','PTS'),('player_rebounds','REB'),('player_assists','AST'),('player_threes','3PT'))}
                p,r,ast=(values[k] for k in ('player_points','player_rebounds','player_assists'))
                points+=p;values.update(player_pra=p+r+ast,player_pr=p+r,player_pa=p+ast,player_ra=r+ast)
            players[ident]=dict(player_id=str(athlete.get('id') or ''),name=name,played=played,stats=values)
        if points!=scores[teamid]:raise ValueError('Boxscore ESPN parcial')
    if seen_teams!=set(scores) or scores[str(home['team']['id'])]==scores[str(away['team']['id'])]:
        raise ValueError('Marcador final incompleto')
    reschedule_evidence = {
        "provider": "ESPN",
        "provider_field": "header.competitions[0].date",
        "provider_date_raw": competition.get("date"),
        "first_play_wallclock": actual_start.isoformat() if actual_start else None,
        "provider_start_matches_actual_minute": provider_is_actual_minute,
        "official_schedule_start_time": scheduled_utc.isoformat() if scheduled_utc else None,
        "header_time_valid": header.get("timeValid"),
        "competition_time_valid": competition.get("timeValid"),
        "status_name": kind.get("name"),
        "explicit_reschedule_detected": None,
    }
    temporal = _temporal_fields(
        provider_start=provider_start_utc,
        scheduled_start=scheduled_utc,
        actual_start=actual_start,
        captured_at=captured_at,
        reschedule_evidence=reschedule_evidence,
    )
    return dict(match_key=key,game_id=str(expected_id),source='ESPN',final=True,
                start_time=provider_start_utc.isoformat(),**temporal,
                scheduled_start_time_source=(
                    "official_schedule_context" if scheduled_utc else None
                ),
                provider_start_time_semantics=provider_semantics,
                home=h,away=a,
                home_score=scores[str(home['team']['id'])],away_score=scores[str(away['team']['id'])],
                players=players,source_url=ESPN_BASE+'summary?event='+str(expected_id))


def _fetch_espn_result(db,match_key):
    date=match_key.rsplit('_',1)[-1]
    datetime.strptime(date,'%Y-%m-%d')
    kind='results_espn_'+date;snap=db.get_latest_snapshot(kind)
    if not snap or (datetime.now(timezone.utc)-datetime.fromisoformat(snap['created_at'])).total_seconds()>3600:
        payload=http_get_json(ESPN_BASE+'scoreboard?dates='+date.replace('-',''),timeout=15,retries=1).data
        events=payload.get('events') or [];db.save_snapshot(kind,{'events':events})
    else:events=snap['data']['events']
    matches=[]
    for event in events:
        for competition in event.get('competitions') or []:
            if _espn_identity(competition, expected_key=match_key)[0]==match_key:matches.append(str(event['id']))
    if len(matches)!=1 or not matches[0].isdigit():raise ValueError('Sin evento ESPN único para la fecha y equipos')
    ident=matches[0]
    payload=http_get_json(ESPN_BASE+'summary?event='+ident,timeout=15,retries=1).data
    fetch_capture = datetime.now(timezone.utc)
    raw_payload={"date":date,"events":events,"summary":payload}
    saved=None
    save_raw=getattr(db,"save_result_raw",None)
    if callable(save_raw):
        saved=save_raw(match_key,"ESPN",ident,ESPN_RESULT_PROVIDER,raw_payload,captured_at=fetch_capture)
    expected_scheduled = None
    try:
        sched = db.get_latest_snapshot("settlement_schedule")
        games = (sched or {}).get("data", {}).get("games") if isinstance((sched or {}).get("data"), dict) else None
        for g in games or []:
            if isinstance(g, dict) and g.get("match_key") == match_key and not g.get("postponed"):
                expected_scheduled = g.get("start_time")
                break
    except Exception:
        expected_scheduled = None
    normalized=normalize_espn_summary(
        payload,match_key,ident,
        expected_scheduled_start_time=expected_scheduled,
        captured_at=fetch_capture.isoformat(),
    )
    if normalized is not None:
        normalized["provider"]=ESPN_RESULT_PROVIDER
        normalized["raw_payload_sha256"]=(saved or {}).get("payload_sha256") or _canonical_sha256(raw_payload)
    return normalized


def fetch_result_evidence(db, match_key):
    """Query NBA and ESPN independently; never use one as a silent fallback.

    Returns ``{"evidence": [normalized finals...], "errors": {source: reason}}``.
    The store requires independent agreeing finals before confirming a result;
    missing/failed providers remain pending with a clear reason.
    """
    evidence = []
    errors = {}
    unavailable = db.get_latest_snapshot('results_nba_unavailable')
    recent = False
    if unavailable and unavailable.get('created_at'):
        try:
            recent = (
                datetime.now(timezone.utc)
                - datetime.fromisoformat(str(unavailable['created_at']).replace('Z', '+00:00'))
            ).total_seconds() < 3600
        except (TypeError, ValueError):
            recent = False
    if recent:
        errors['NBA'] = 'nba_unavailable_recent'
    else:
        try:
            nba_game = _fetch_nba_result(db, match_key)
            if nba_game is not None:
                evidence.append(nba_game)
            else:
                errors['NBA'] = 'not_final'
        except Exception as exc:
            errors['NBA'] = type(exc).__name__
            db.save_snapshot('results_nba_unavailable', {'error': type(exc).__name__})
    try:
        espn_game = _fetch_espn_result(db, match_key)
        if espn_game is not None:
            evidence.append(espn_game)
        else:
            errors['ESPN'] = 'not_final'
    except Exception as exc:
        errors['ESPN'] = type(exc).__name__
    return {'evidence': evidence, 'errors': errors}


def fetch_result(db, match_key):
    # Backwards-compatible single-result helper for callers outside settlement.
    result = fetch_result_evidence(db, match_key)
    if not result['evidence']:
        raise ValueError('Sin evidencia final disponible de NBA ni ESPN')
    return result['evidence'][0]
