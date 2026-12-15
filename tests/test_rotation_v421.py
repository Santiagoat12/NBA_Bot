from copy import deepcopy
from datetime import datetime,timezone,timedelta
import json
import pytest
from collectors import availability
from models.rotation import build_rotation_context,scoped_injuries,recent_form,dated_logs
from models.funnel import Funnel
from models.slate_audit import build_slate_coverage
from models import hybrid_engine
from storage.db import Database
import api.server as server
import config
from fastapi.testclient import TestClient

MARKET="player_points";MATCH="DEN_vs_PHI_2099-01-10"
def player(name,minutes=30,value=20,dates=None):
    dates=dates or [f"2099-01-{d:02}" for d in range(1,7)]
    return dict(player=name,team="PHI",min_season=minutes,min_l5=minutes,position="G",gp=20,gp_l5=5,gp_l10=10,
        season={MARKET:value},l5={MARKET:value},l10={MARKET:value},
        game_dates=dates,minutes_logs=[minutes]*len(dates),game_logs={MARKET:[value]*len(dates)})
def setup(chronic=False):
    own=player("Target");star=player("Absent Star",32,25,["2098-12-01","2098-12-03"] if chronic else None)
    stats={"target":own,"absent star":star,**{f"bench {i}":player(f"Bench {i}",15,5) for i in range(5)}}
    injuries={"by_team":{"PHI":[dict(player="Absent Star",status="OUT",minutes=32,updated_at="2099-01-09")]}}
    return own,stats,injuries

def test_new_confirmed_out_changes_minutes_and_usage():
    own,stats,inj=setup();r=build_rotation_context(own,MARKET,stats,inj,MATCH,30)
    assert r["missing_minutes"]==32 and r["added_minutes"]>0 and r["rate_multiplier"]>1
    assert r["major_change"] and r["needs_review"]
    assert 30<r["expected_minutes"]<=38

def test_chronic_absence_is_not_counted_twice():
    own,stats,inj=setup(True);r=build_rotation_context(own,MARKET,stats,inj,MATCH,30)
    assert r["missing_minutes"]==0 and r["multiplier"]==1
    assert r["absences"][0]["already_in_baseline"]

def test_new_role_minutes_respect_team_budget():
    own,stats,inj=setup();total=0
    for ident,s in stats.items():
        if ident=="absent star":continue
        r=build_rotation_context(s,MARKET,stats,inj,MATCH,s["min_l5"])
        total+=r["added_minutes"]
    assert total<=32+1e-6

def test_future_results_do_not_influence_role_or_streak():
    own,stats,inj=setup();first=build_rotation_context(own,MARKET,stats,inj,MATCH,30)
    for s in stats.values():
        s["game_dates"].append("2099-01-11");s["minutes_logs"].append(48);s["game_logs"][MARKET].append(300)
    assert build_rotation_context(own,MARKET,stats,inj,MATCH,30)==first
    form=recent_form(own,MARKET,19.5,"2099-01-10")
    assert form["l5"]==20 and form["over_streak"]==6 and form["n"]==6

def test_malformed_alignment_has_no_fabricated_streak():
    p=player("A");p["game_dates"].pop()
    assert recent_form(p,MARKET,19.5,"2099-01-10")=={"n":0}

def test_available_official_overrides_old_generic_out():
    old=dict(player="A",team="PHI",status="OUT",updated_at="2099-01-08T12:00:00+00:00")
    official=dict(player="A",team="PHI",status="AVAILABLE")
    injuries=dict(by_team={"PHI":[old]},by_player={"a":old},by_event={MATCH:dict(report_at="2099-01-09T12:00:00+00:00",teams={"PHI":"submitted"},by_team={"PHI":[official]})})
    assert scoped_injuries(injuries,MATCH)["by_player"]["a"]["status"]=="AVAILABLE"
    old["updated_at"]="2099-01-09T13:00:00+00:00"
    assert scoped_injuries(injuries,MATCH)["by_player"]["a"]["status"]=="OUT"

def test_not_submitted_is_not_treated_as_healthy():
    own,stats,inj=setup(True);inj["fetched_at"]="2099-01-10T12:00:00+00:00"
    inj["event_availability"]={"teams":{"PHI":"not_submitted"}}
    r=build_rotation_context(own,MARKET,stats,inj,MATCH,30)
    assert not r["availability_verified"] and r["needs_review"]

def test_funnel_is_scoped_by_game():
    f=Funnel();a=(MATCH,"A",MARKET,20.5);b=("BOS_vs_LAL_2099-01-10","B",MARKET,20.5)
    f.capture(a,"BetPlay");f.capture(b,"Rushbet");f.reject(a,"player_out");f.mark("projection",b)
    d=f.as_dict()["by_match"]
    assert d[MATCH]["reasons"]=={"player_out":1}
    assert d[b[0]]["stages"]["projection"]==1

def test_empty_market_remains_visible_in_slate():
    data=dict(events={MATCH:dict(match_name="DEN @ PHI",start_time="2099-01-10T23:00:00Z")},props=[])
    rows=build_slate_coverage(data,{},[],{})
    assert len(rows)==1 and rows[0]["state"]=="no_props"

def test_tier_selection_has_no_global_fifteen_limit(monkeypatch):
    picks=[dict(kind="prop",tier="A",match_key=f"GAME{i}",player=f"P{i}",market_code=MARKET,
        est_prob_pct=70,ev_pct=5,alpha_score=80,needs_review=False,signal_status="PAPER_SIGNAL") for i in range(23)]
    monkeypatch.setattr(hybrid_engine,"evaluate_player_props",lambda *a,**k:picks)
    monkeypatch.setattr(hybrid_engine,"evaluate_game_markets",lambda *a,**k:[])
    monkeypatch.setattr(hybrid_engine,"build_safe_parlays",lambda *a,**k:[])
    result=hybrid_engine.run_full_analysis({}, {}, {}, {}, {},30000)
    assert len(result["tier_a"])==23
    assert len({p["match_key"] for p in result["tier_a"]})==23

def test_official_pdf_preserves_team_and_game_across_pages(monkeypatch):
    header=[(23,115,"Game"),(53,115,"Date"),(119,115,"Game"),(149,115,"Time"),(200,115,"Matchup"),(264,115,"Team"),(425,115,"Player"),(585,115,"Current"),(666,115,"Reason")]
    first=header+[(24,136,"12/02/2026"),(201,136,"DEN@PHI"),(265,136,"Philadelphia 76ers"),(426,136,"Brown, Jaylen"),(586,136,"Out"),(667,136,"Hamstring")]
    second=[(426,136,"James, LeBron"),(586,136,"Out"),(667,136,"Back")]
    class Page:
        def __init__(self,words):self.words=words
        def extract_text(self,visitor_text):
            for x,y,t in self.words:visitor_text(t,None,[1,0,0,1,x,y],None,10)
            return "Injury Report: 12/02/26 06:00 PM"
    class Reader:
        def __init__(self,*a):self.pages=[Page(first),Page(second)]
    monkeypatch.setattr(availability,"PdfReader",Reader)
    result=availability.parse_official_pdf(b"fixture","NBA")
    rows=result["by_event"]["DEN_vs_PHI_2026-12-02"]["by_team"]["PHI"]
    assert [r["player"] for r in rows]==["Jaylen Brown","LeBron James"]
    assert result["report_at"]=="2026-12-02T23:00:00+00:00"

def test_official_failure_retains_fallback_and_marks_error(monkeypatch):
    monkeypatch.setattr(availability,"fetch_official_availability",lambda:(_ for _ in ()).throw(ValueError("no report")))
    original={"by_player":{"a":{"status":"OUT"}},"by_team":{}}
    result=availability.enrich_availability(original,{}, {})
    assert result["by_player"]==original["by_player"] and result["availability_error"]=="no report"

def test_candidate_audit_rejects_incompatible_model(tmp_path,monkeypatch):
    db=Database(str(tmp_path/"audit.sqlite"));monkeypatch.setattr(server,"db",db)
    db.save_snapshot("picks",dict(summary={"model_fingerprint":"old"},candidate_audit=[{"player":"A"}],slate_coverage=[{}]))
    with TestClient(server.app,base_url="http://localhost") as client:
        data=client.get("/api/nba/slate-audit").json()
    assert data["compatible"] is False and data["candidates"]==[]


def test_changed_rotation_blocks_confident_under_execution():
    own,stats,inj=setup()
    props=[dict(match_key=MATCH,match_name="DEN @ PHI",home_abbr="PHI",away_abbr="DEN",
        player="Target",market=MARKET,line=35.5,over_odds=1.9,under_odds=1.9,bookmaker="BetPlay",
        start_time="2099-01-10T23:00:00Z",is_live=False)]
    picks=hybrid_engine.evaluate_player_props(props,stats,{},inj,{},1000000)
    unders=[p for p in picks if p["side"]=="under"]
    assert unders
    assert all(p["needs_review"] and not p["bettable"] and p["payout"]["stake_cop"]==0 for p in unders)
    assert all(p["rotation_context"]["major_change"] for p in unders)


def test_schedule_uses_same_canonical_key_as_bookmakers(monkeypatch):
    # Resolve the original function because the autouse fixture disables live schedules.
    import importlib
    from utils import rate_limiter
    payload={"events":[{"id":"1","date":"2099-01-10T23:00:00Z","name":"MIN @ LAC",
        "status":{"type":{"state":"pre"}},"competitions":[{"competitors":[
        {"homeAway":"home","team":{"displayName":"Los Angeles Clippers"}},
        {"homeAway":"away","team":{"displayName":"Minnesota Timberwolves"}}]}]}]}
    class Response:data=payload
    monkeypatch.setattr(rate_limiter,"http_get_json",lambda *a,**k:Response())
    module=importlib.reload(availability)
    # Reload affects only this module, not any live process.
    raw={"events":{"LAC_vs_MIN_2099-01-10":{"home_abbr":"LAC"}},"props":[]}
    result=module.enrich_schedule(raw,datetime(2099,1,10,tzinfo=timezone.utc))
    assert list(result["events"])==["LAC_vs_MIN_2099-01-10"]
    assert result["events"]["LAC_vs_MIN_2099-01-10"]["schedule_source"]=="ESPN"


def test_refresh_shortens_before_late_game(tmp_path,monkeypatch):
    db=Database(str(tmp_path/"cadence.sqlite"));monkeypatch.setattr(server,"db",db)
    monkeypatch.setattr(config,"REFRESH_INTERVAL_MIN",15)
    now=datetime.now(timezone.utc)
    db.save_snapshot("colombia_raw",{"events":{"late":{"start_time":(now+timedelta(minutes=60)).isoformat()}}})
    assert server._next_refresh_delay_seconds(now)==300
    assert server._next_refresh_delay_seconds(now+timedelta(minutes=61))==900
