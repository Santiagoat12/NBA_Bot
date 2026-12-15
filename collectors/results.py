"""Public NBA final boxscores. Never infer a result from elapsed time alone."""
import math
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

from utils.rate_limiter import http_get_json
from utils.teams import make_match_key, normalize_name, team_to_abbr
from utils.player_aliases import canonical_player
from collectors.schedule_consensus import normalize_schedule

SCHEDULE_URL = "https://cdn.nba.com/static/json/staticData/scheduleLeagueV2_1.json"
BOX_URL = "https://cdn.nba.com/static/json/liveData/boxscore/boxscore_{}.json"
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
    return dict(match_key=key, game_id=str(expected_id), source="NBA", final=True,
                start_time=start.astimezone(timezone.utc).isoformat(), home=h, away=a,
                home_score=hs, away_score=aws, players=players, source_url=BOX_URL.format(expected_id))


def _fetch_nba_result(db, match_key):
    snap = db.get_latest_snapshot("settlement_schedule")
    now = datetime.now(timezone.utc)
    if not snap or (now-datetime.fromisoformat(snap["created_at"])).total_seconds() > 3600:
        data = http_get_json(SCHEDULE_URL, timeout=15, retries=1).data
        games = normalize_schedule(data)
        if not games:
            raise ValueError("Calendario NBA vacío")
        db.save_snapshot("settlement_schedule", {"games": games})
    else:
        games = snap["data"]["games"]
    matches = [g for g in games if g["match_key"] == match_key and not g.get("postponed")]
    if len(matches) != 1:
        raise ValueError("Partido aplazado o sin identidad NBA única")
    ident = str(matches[0]["nba_game_id"])
    if not ident.isdigit():
        raise ValueError("Identificador NBA inválido")
    payload = http_get_json(BOX_URL.format(ident), timeout=15, retries=1).data
    return normalize_boxscore(payload, match_key, ident)


ESPN_BASE = 'https://site.api.espn.com/apis/site/v2/sports/basketball/nba/'


def _espn_identity(competition):
    competitors=competition.get('competitors') or []
    home=next(c for c in competitors if c['homeAway']=='home')
    away=next(c for c in competitors if c['homeAway']=='away')
    h=team_to_abbr(home['team'].get('displayName') or home['team']['abbreviation'])
    a=team_to_abbr(away['team'].get('displayName') or away['team']['abbreviation'])
    start=datetime.fromisoformat(competition['date'].replace('Z','+00:00'))
    if not h or not a or h==a or start.tzinfo is None:
        raise ValueError('Identidad ESPN inválida')
    key=make_match_key(h,a,start.astimezone(ZoneInfo('America/New_York')).date().isoformat())
    return key,home,away,h,a,start


def normalize_espn_summary(payload, expected_key, expected_id):
    header=payload.get('header') or {}
    if str(header.get('id'))!=str(expected_id):raise ValueError('Evento ESPN incorrecto')
    competitions=header.get('competitions') or []
    if len(competitions)!=1:raise ValueError('Evento ESPN ambiguo')
    competition=competitions[0];status=competition.get('status') or {};kind=status.get('type') or {}
    if not kind.get('completed') or kind.get('state')!='post':return None
    if kind.get('name')!='STATUS_FINAL' or (status.get('period') is not None and int(status['period'])<4):
        raise ValueError('Final especial o incompleto: revisar reglas')
    key,home,away,h,a,start=_espn_identity(competition)
    if key!=expected_key:raise ValueError('Fecha o equipos ESPN no coinciden')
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
    return dict(match_key=key,game_id=str(expected_id),source='ESPN',final=True,
                start_time=start.astimezone(timezone.utc).isoformat(),home=h,away=a,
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
            if _espn_identity(competition)[0]==match_key:matches.append(str(event['id']))
    if len(matches)!=1 or not matches[0].isdigit():raise ValueError('Sin evento ESPN único para la fecha y equipos')
    ident=matches[0]
    payload=http_get_json(ESPN_BASE+'summary?event='+ident,timeout=15,retries=1).data
    return normalize_espn_summary(payload,match_key,ident)


def fetch_result(db,match_key):
    # Avoid retrying a blocked NBA endpoint for every game in a batch.
    unavailable=db.get_latest_snapshot('results_nba_unavailable')
    recent=unavailable and (datetime.now(timezone.utc)-datetime.fromisoformat(unavailable['created_at'])).total_seconds()<3600
    if not recent:
        try:return _fetch_nba_result(db,match_key)
        except Exception as exc:
            db.save_snapshot('results_nba_unavailable',{'error':type(exc).__name__})
    return _fetch_espn_result(db,match_key)
