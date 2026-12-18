from datetime import datetime,timedelta,timezone
from copy import deepcopy
import pytest
from collectors.schedule_consensus import normalize_schedule,reconcile_schedule,rest_context,main_market_lines
from models.opportunities import varied_candidates,opportunity_board
from models import hybrid_engine
from models.funnel import Funnel
import config

NOW=datetime(2099,1,10,12,tzinfo=timezone.utc)
def game(home="PHI",away="DEN",hours=5,state="pre",city="Philadelphia"):
    return dict(match_key="DEN_vs_PHI_2099-01-10",start_time=(NOW+timedelta(hours=hours)).isoformat(),
        home_abbr=home,away_abbr=away,home_team=home,away_team=away,nba_game_id="123",
        game_state=state,postponed=False,neutral_site=False,arena="Test",city=city,source="NBA")
def test_nba_schedule_date_uses_eastern_not_utc_day():
    data={"leagueSchedule":{"gameDates":[{"games":[dict(gameId="1",gameDateTimeUTC="2099-01-11T02:00:00Z",gameStatus=1,
        homeTeam={"teamTricode":"PHI"},awayTeam={"teamTricode":"DEN"})]}]}}
    rows=normalize_schedule(data)
    assert rows[0]["match_key"]=="DEN_vs_PHI_2099-01-10"
    assert rows[0]["game_state"]=="pre"

def test_terminal_nba_status_blocks_future_provider_price():
    g=game(state="post");raw={"events":{g["match_key"]:{"start_time":g["start_time"]}},"props":[dict(match_key=g["match_key"],over_odds=2)]}
    data=reconcile_schedule(raw,{"games":[g]},NOW)
    assert data["props"][0]["is_live"] is True
    assert data["events"][g["match_key"]]["game_state"]=="post"

def test_time_conflict_is_propagated_to_all_prices():
    g=game();raw={"events":{g["match_key"]:{"start_time":(NOW+timedelta(hours=6)).isoformat()}},"props":[dict(match_key=g["match_key"])],"markets":[dict(match_key=g["match_key"])]}
    data=reconcile_schedule(raw,{"games":[g]},NOW)
    assert data["events"][g["match_key"]]["schedule_verification"]["status"]=="conflict"
    assert data["props"][0]["schedule_conflict"] and data["markets"][0]["schedule_conflict"]

def test_missing_coverage_does_not_fabricate_a_confirmation():
    raw={"events":{"X":{"start_time":(NOW+timedelta(hours=1)).isoformat()}}}
    result=reconcile_schedule(raw,{"games":[],"error":"Timeout"},NOW)
    assert result["events"]["X"]["schedule_verification"]["status"]=="unconfirmed"

def test_rest_and_city_change_are_facts_not_multipliers():
    prior=game(home="BOS",away="PHI",hours=-20,state="post",city="Boston");prior["match_key"]="BOS_vs_PHI_2099-01-09"
    current=game(hours=4)
    r=rest_context(current,"PHI",[prior,current],NOW)
    assert r["tipoff_gap_hours"]==24 and r["back_to_back"] and r["venue_changed"]
    assert "multiplier" not in r

def test_scheduled_rest_includes_games_before_a_later_future_game():
    first=game(hours=5);later=game(hours=29);later["match_key"]="DEN_vs_PHI_2099-01-11"
    r=rest_context(later,"PHI",[first,later],NOW)
    assert r["basis"]=="scheduled" and r["tipoff_gap_hours"]==24

def test_balanced_main_spread_does_not_take_last_alternative():
    rows=[]
    for line,price,opposite in [(-5.5,1.9,1.9),(-1.5,1.3,3.7)]:
        for selection,amount,odds in [("PHI",line,price),("DEN",-line,opposite)]:rows.append(dict(match_key="M",bookmaker="BetPlay",market="spread",home_abbr="PHI",away_abbr="DEN",selection=selection,line=amount,odds=odds))
    chosen=main_market_lines(rows)[("M","spread")]
    assert chosen["line"]==-5.5 and chosen["bookmaker"]=="BetPlay"

def test_spread_without_opposing_price_remains_unknown():
    assert main_market_lines([dict(match_key="M",bookmaker="BetPlay",market="spread",home_abbr="PHI",selection="PHI",line=-5.5,odds=1.9)])=={}

def test_variety_includes_different_players_and_markets():
    rows=[dict(player="A",market=m,line=20+i,reason="qualified",ev_pct=20-i) for i,m in enumerate(["points","points","rebounds","assists"])]
    rows += [dict(player=p,market="points",line=20,reason="rotation_uncertain",ev_pct=5) for p in ("B","C","D")]
    chosen=varied_candidates(rows,4)
    assert len({r["player"] for r in chosen})==4
    assert all(r["observation_only"] for r in chosen if r["player"]!="A")

def test_empty_game_is_visible_without_invented_pick():
    board=opportunity_board([dict(match_key="M")],[])
    assert board[0]["candidate_count"]==0 and board[0]["observations"]==[]

def test_schedule_conflict_is_rejected_before_any_model_price():
    p=dict(match_key="M",player="A",market="player_points",line=20.5,schedule_conflict=True,bookmaker="BetPlay")
    f=Funnel()
    assert hybrid_engine.evaluate_player_props([p],{}, {},{}, {},30000,diagnostics=f)==[]
    assert f.as_dict()["top_reason"]["reason"]=="schedule_conflict"

def test_under_only_market_is_evaluated_but_review_only(monkeypatch):
    monkeypatch.setattr(config,"ALLOW_ONE_SIDED_PROPS",True)
    stat=dict(player="A",team="PHI",gp=20,gp_l5=5,gp_l10=10,min_season=30,min_l5=30,min_l10=30,
        season={"player_points":20},l5={"player_points":20},l10={"player_points":20},
        game_logs={"player_points":[18,20,22,19,21,20]},minutes_logs=[30]*6)
    prop=dict(match_key="DEN_vs_PHI_2099-01-10",match_name="DEN @ PHI",player="A",home_abbr="PHI",away_abbr="DEN",market="player_points",line=35.5,under_odds=1.9,over_odds=None,bookmaker="BetPlay",start_time="2099-01-10T23:00:00Z")
    f=Funnel();picks=hybrid_engine.evaluate_player_props([prop],{"a":stat},{},{},{},1000000,diagnostics=f)
    assert f.candidates and all(r["side"]=="under" for r in f.candidates)
    assert picks and all(p["needs_review"] and not p["bettable"] and p["payout"]["stake_cop"]==0 for p in picks)


def test_refresh_applies_schedule_consensus_before_analysis(tmp_path,monkeypatch):
    from datetime import datetime,timedelta,timezone
    from zoneinfo import ZoneInfo
    from storage.db import Database
    from api import server
    from collectors import schedule_consensus
    db=Database(str(tmp_path/"integration.sqlite"));monkeypatch.setattr(server,"db",db)
    for kind,data in [("player_stats",{"a":{"game_logs":{"player_points":[1,2,3,4,5]}}}),("team_metrics",{"PHI":{}}),("player_std",{"a":{}})]:db.save_snapshot(kind,data)
    now=datetime.now(timezone.utc)
    start_dt=now+timedelta(hours=2)
    raw={"events":{"M":{"start_time":start_dt.isoformat()}},"props":[],"markets":[]}
    scope_day="today" if start_dt.astimezone(ZoneInfo("America/Bogota")).date()==now.astimezone(ZoneInfo("America/Bogota")).date() else "tomorrow"
    monkeypatch.setattr(server,"fetch_all_colombia",lambda **kwargs:raw)
    monkeypatch.setattr(server,"fetch_nba_injuries",lambda **kwargs:{})
    monkeypatch.setattr(server,"fetch_back_to_back_teams",lambda *a,**k:{})
    called=[]
    def reconcile(data,official):
        called.append(True);data["events"]["M"]["external_context"]={"source":"NBA"};return data
    monkeypatch.setattr(schedule_consensus,"reconcile_schedule",reconcile)
    def analyze(**kwargs):
        assert kwargs["colombia_data"]["events"]["M"]["external_context"]["source"]=="NBA"
        return dict(summary={"version":config.VERSION},tier_a=[],tier_b=[],tier_c=[],parlays=[])
    monkeypatch.setattr(server,"run_full_analysis",analyze)
    result=server.perform_refresh(False,scope_day=scope_day)
    assert result["ok"] and called==[True]
