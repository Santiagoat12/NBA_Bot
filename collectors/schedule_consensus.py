"""NBA schedule confirmation and factual rest/travel context, with bounded caching."""
from datetime import datetime,timedelta,timezone
from zoneinfo import ZoneInfo
from collections import defaultdict
import math
from models.quote_board import parse_time
from utils.teams import make_match_key,team_to_abbr

SOURCE="NBA ScheduleLeagueV2"
# Provider (ESPN) vs NBA tip-off may differ by a few minutes (broadcast window).
SCHEDULE_CONFLICT_TOLERANCE_SECONDS=1200
# A stale ScheduleLeagueV2 cache is a warning, not a slate blocker, while fresh.
STALE_SCHEDULE_MAX_HOURS=24

def normalize_schedule(payload):
    rows=[]
    for day in payload.get("leagueSchedule",{}).get("gameDates",[]):
        for game in day.get("games",[]):
            start=parse_time(game.get("gameDateTimeUTC"))
            home=team_to_abbr(game.get("homeTeam",{}).get("teamTricode",""))
            away=team_to_abbr(game.get("awayTeam",{}).get("teamTricode",""))
            if not start or not home or not away:continue
            status=int(game.get("gameStatus") or 0)
            rows.append(dict(match_key=make_match_key(home,away,start.astimezone(ZoneInfo("America/New_York")).date().isoformat()),
                start_time=start.isoformat(),home_abbr=home,away_abbr=away,nba_game_id=game.get("gameId"),
                home_team=" ".join(str(game.get("homeTeam",{}).get(k) or "") for k in ("teamCity","teamName")).strip(),
                away_team=" ".join(str(game.get("awayTeam",{}).get(k) or "") for k in ("teamCity","teamName")).strip(),
                game_state={1:"pre",2:"in",3:"post"}.get(status,"unknown"),
                postponed=str(game.get("postponedStatus") or "N").upper()!="N",
                neutral_site=bool(game.get("isNeutral")),arena=game.get("arenaName"),city=game.get("arenaCity"),
                source=SOURCE))
    return rows

def fetch_schedule(db,now=None):
    now=now or datetime.now(timezone.utc);saved=db.get_latest_snapshot("nba_schedule")
    if saved:
        stamp=parse_time(saved["created_at"])
        if stamp and (now-stamp).total_seconds()<600:return saved["data"]
    try:
        from nba_api.stats.endpoints.scheduleleaguev2 import ScheduleLeagueV2
        data=dict(games=normalize_schedule(ScheduleLeagueV2(timeout=18).get_dict()),source=SOURCE,fetched_at=now.isoformat())
        if not data["games"]:raise ValueError("NBA returned an empty schedule")
        db.save_snapshot("nba_schedule",data);return data
    except Exception as exc:
        fallback=dict((saved or {}).get("data") or {})
        fallback.update(error=type(exc).__name__,stale=True)
        return fallback

def rest_context(game,team,games,now):
    start=parse_time(game["start_time"])
    def _prior(g):
        prior_start=parse_time(g["start_time"])
        if not prior_start or prior_start>=start:return False
        if prior_start>=now or g.get("game_state")=="post":return True
        # A game that started more than 4h ago is already played even if the
        # provider has not flipped its state to "post" yet.
        return (now-prior_start)>timedelta(hours=4)
    past=[g for g in games if team in (g["home_abbr"],g["away_abbr"]) and _prior(g)]
    past.sort(key=lambda g:g["start_time"])
    if not past:return dict(known=False)
    previous=past[-1];prior=parse_time(previous["start_time"])
    gap=(start-prior).total_seconds()/3600
    recent=sum(start-timedelta(days=4)<parse_time(g["start_time"])<start for g in past)
    prior_day=prior.astimezone(ZoneInfo("America/New_York")).date()
    game_day=start.astimezone(ZoneInfo("America/New_York")).date()
    return dict(known=True,basis="scheduled" if prior>=now else "completed",previous_game=previous["match_key"],previous_city=previous.get("city"),
        tipoff_gap_hours=round(gap,1),days_off=max(0,(game_day-prior_day).days-1),
        games_in_four_days=recent+1,back_to_back=(game_day-prior_day).days==1,
        venue_changed=bool(previous.get("city") and game.get("city") and previous["city"]!=game["city"]),
        note="Gap between tipoffs; not exact hours of recovery or a confirmed travel itinerary")

def reconcile_schedule(data,official,now=None):
    now=now or datetime.now(timezone.utc);games=official.get("games") or [];lookup={g["match_key"]:g for g in games}
    result=data;events=result.setdefault("events",{})
    for game in games:
        start=parse_time(game["start_time"])
        if now<=start<=now+timedelta(days=5):
            events.setdefault(game["match_key"],{**game,"match_name":game["away_team"]+" @ "+game["home_team"],"is_live":game["game_state"]=="in"})
    for key,event in events.items():
        game=lookup.get(key)
        if not game:
            event["schedule_verification"]={"status":"unconfirmed","source":SOURCE,"error":official.get("error")};continue
        observed=parse_time(event.get("start_time"));actual=parse_time(game["start_time"])
        delta=abs((observed-actual).total_seconds()) if observed else None
        stale=bool(official.get("stale"))
        conflict=bool(delta is not None and delta>SCHEDULE_CONFLICT_TOLERANCE_SECONDS)
        # A stale cache younger than 24h that still agrees with the provider is a
        # warning only: it must not invalidate the whole slate. Older or
        # disagreeing caches keep blocking execution.
        stale_conflict=stale
        if stale:
            fetched=parse_time(official.get("fetched_at"))
            fresh=fetched is not None and (now-fetched)<=timedelta(hours=STALE_SCHEDULE_MAX_HOURS)
            if fresh and not conflict and delta is not None:
                stale_conflict=False
        event["schedule_verification"]=dict(status="stale" if stale else "conflict" if conflict else "confirmed",source=SOURCE,
            fetched_at=official.get("fetched_at"),nba_game_id=game["nba_game_id"],nba_start_time=game["start_time"],
            provider_start_time=event.get("start_time"),difference_minutes=round(delta/60,1) if delta is not None else None,
            tolerance_minutes=round(SCHEDULE_CONFLICT_TOLERANCE_SECONDS/60,1))
        event["external_context"]=dict(home=rest_context(game,game["home_abbr"],games,now),away=rest_context(game,game["away_abbr"],games,now),
            neutral_site=game["neutral_site"],arena=game.get("arena"),city=game.get("city"),source=SOURCE,
            note="Rest and rotation adjustments use existing model factors; no unvalidated travel multiplier is added")
        event["schedule_conflict"]=conflict or stale_conflict or game["postponed"]
        # A terminal state wins over a future or stale provider timestamp.
        if game["game_state"] in ("in","post"):
            event.update(game_state=game["game_state"],is_live=game["game_state"]=="in")
        if not conflict and not stale:event["start_time"]=game["start_time"]
    for collection in ("props","markets"):
        for row in result.get(collection,[]):
            event=events.get(row.get("match_key"),{})
            row["external_context"]=event.get("external_context",{})
            row["schedule_verification"]=event.get("schedule_verification",{})
            row["schedule_conflict"]=event.get("schedule_conflict",False)
            if event.get("game_state") in ("in","post"):row["is_live"]=True
            if not row["schedule_conflict"] and event.get("start_time"):row["start_time"]=event["start_time"]
    return result

def main_market_lines(markets):
    # Alternative lines are not interchangeable with the balanced main market.
    selected={}
    for row in markets:
        market=row.get("market");line=row.get("line");odds=float(row.get("odds") or 0)
        if market not in ("spread","total") or line is None or odds<=1:continue
        if market=="spread" and row.get("selection")!=row.get("home_abbr"):continue
        if market=="total" and str(row.get("selection")).lower()!="over":continue
        other_line=-float(line) if market=="spread" else float(line)
        other_selection=row.get("away_abbr") if market=="spread" else "Under"
        peers=[p for p in markets if p.get("match_key")==row.get("match_key") and p.get("bookmaker")==row.get("bookmaker") and p.get("market")==market and p.get("line")==other_line and str(p.get("selection","")).lower()==str(other_selection).lower() and float(p.get("odds") or 0)>1]
        for peer in peers:
            opposite=float(peer["odds"]);score=abs(math.log(odds/opposite))
            key=(row["match_key"],market)
            if key not in selected or score<selected[key]["balance_score"]:
                selected[key]=dict(line=float(line),bookmaker=row.get("bookmaker"),odds=odds,opposite_odds=opposite,balance_score=score)
    return selected
