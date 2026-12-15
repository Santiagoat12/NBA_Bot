"""v4.2 quote verification, model research and private manual ledger regressions."""
import copy
from datetime import datetime,timedelta,timezone
import json
import threading

import numpy as np
import pytest
from fastapi.testclient import TestClient

import api.server as server
import config
from collectors.odds_reference import OddsReferenceClient,normalize_events
from collectors.team_history import normalize_team_history
from models.quote_board import build_quote_board,coverage_report
from models.model_lab import train_registry,ensemble_distribution
from models.team_models import fit_team_state,forecast_match,train_team_models,game_projections
from storage.db import Database
from utils.model_identity import model_fingerprint,current_model_fingerprint


def quote_data():
    now=datetime.now(timezone.utc)
    start=(now+timedelta(hours=3)).isoformat()
    base=dict(match_key="BOS_vs_LAL_2099-01-01",match_name="LAL @ BOS",home_abbr="BOS",
              away_abbr="LAL",start_time=start,captured_at=now.isoformat(),is_live=False)
    props=[dict(base,bookmaker=book,player="Test Player",market="player_points",line=line,
                over_odds=ov,under_odds=1.91) for book,line,ov in [
                    ("BetPlay",20.5,1.901),("Rushbet",20.5,1.95),("Betano",21.5,2.1)]]
    return dict(props=props,markets=[],events={base["match_key"]:base},captured_at=now.isoformat())


@pytest.fixture
def private(tmp_path,monkeypatch):
    db=Database(str(tmp_path/"420.sqlite"));monkeypatch.setattr(server,"db",db)
    monkeypatch.setattr(config,"AUTO_REFRESH",False)
    monkeypatch.setattr(config,"ENABLE_CLOSING_SCHEDULER",False)
    monkeypatch.setattr(config,"API_TOKEN","test-token")
    monkeypatch.setattr(config,"ODDS_API_KEY","test-odds-key")
    with TestClient(server.app,base_url="http://localhost") as c:
        yield c,db,{"X-API-Token":"test-token"}


def test_quote_board_exact_contract_and_three_decimals():
    rows=build_quote_board(quote_data())
    over=next(r for r in rows if r["line"]==20.5 and r["side"]=="over")
    assert over["books"]["BetPlay"]["odds"]==1.901
    assert over["best_book"]=="Rushbet"
    assert over["books"]["Betano"] is None
    assert over["books"]["Stake"] is None


def test_quote_board_uses_latest_not_stale_high_price():
    data=quote_data()
    old={**data["props"][0],"over_odds":8.0,"captured_at":(datetime.now(timezone.utc)-timedelta(minutes=15)).isoformat()}
    data["props"].append(old)
    row=next(r for r in build_quote_board(data) if r["line"]==20.5 and r["side"]=="over")
    assert row["books"]["BetPlay"]["odds"]==1.901


def test_quote_board_excludes_expired_and_live():
    data=quote_data()
    for p in data["props"]:p["captured_at"]=(datetime.now(timezone.utc)-timedelta(hours=2)).isoformat()
    assert build_quote_board(data)==[]
    data=quote_data()
    for p in data["props"]:p["is_live"]=True
    assert build_quote_board(data)==[]


def test_coverage_never_claims_stake_props():
    report=coverage_report(quote_data())
    stake=next(x for x in report["books"] if x["bookmaker"]=="Stake")
    assert stake["player_props"]==0
    assert report["independent_pricing_families"]==2  # Kambi + Betano, not three independent prices.


def international_event():
    now=datetime.now(timezone.utc)
    return dict(id="abc123",home_team="Boston Celtics",away_team="Los Angeles Lakers",
       commence_time=(now+timedelta(hours=3)).isoformat(),
       bookmakers=[dict(key="betano_uk",title="Betano UK",last_update=now.isoformat(),markets=[
           dict(key="player_points",outcomes=[
               dict(name="Over",description="Test Player",point=20.5,price=1.8),
               dict(name="Under",description="Test Player",point=20.5,price=2.1)]),
           dict(key="spreads",outcomes=[
               dict(name="Boston Celtics",point=-3.5,price=1.9),
               dict(name="Los Angeles Lakers",point=3.5,price=1.9)])])])


def test_international_pairing_and_scope():
    rows=normalize_events([international_event()])
    assert len(rows)==4
    assert all(r["source_scope"]=="Internacional" for r in rows)
    over,under=[r for r in rows if r["market"]=="player_points"]
    assert over["fair_prob"]+under["fair_prob"]==pytest.approx(1)
    assert all(r["provider_bookmaker"]=="betano_uk" for r in rows)


def test_cached_get_contrast_never_calls_provider(private,monkeypatch):
    c,db,h=private
    db.save_snapshot("colombia_raw",quote_data())
    def fail(*a,**k):raise AssertionError("GET must never spend credits")
    monkeypatch.setattr("collectors.odds_reference.requests.get",fail)
    assert c.get("/api/nba/contrast",headers=h).status_code==200
    assert c.get("/api/nba/books",headers=h).status_code==200


def test_paid_reference_requires_auth(private,monkeypatch):
    c,_,_=private
    def fail(*a,**k):raise AssertionError("Unauthorized network call")
    monkeypatch.setattr("collectors.odds_reference.requests.get",fail)
    assert c.post("/api/nba/contrast/refresh",json={}).status_code==401


def test_reference_cache_and_budget(private,monkeypatch):
    _,db,_=private
    calls=[]
    class Response:
        ok=True;status_code=200
        headers={"x-requests-last":"3","x-requests-remaining":"450","x-requests-used":"50"}
        def json(self):return [international_event()]
    monkeypatch.setattr("collectors.odds_reference.requests.get",lambda *a,**k:calls.append(1) or Response())
    client=OddsReferenceClient(db)
    assert client.refresh()["ok"]
    assert client.refresh()["cached"]
    assert len(calls)==1
    assert client.usage()["daily_used"]==3
    monkeypatch.setattr(config,"ODDS_API_DAILY_CREDITS",3)
    result=client.refresh("anotherEvent")
    assert not result["ok"]
    assert len(calls)==1


def test_credit_reservations_are_atomic(private,monkeypatch):
    _,db,_=private
    monkeypatch.setattr(config,"ODDS_API_DAILY_CREDITS",3)
    outcomes=[]
    def reserve():
        try:OddsReferenceClient(db)._reserve(3);outcomes.append(True)
        except ValueError:outcomes.append(False)
    threads=[threading.Thread(target=reserve) for _ in range(2)]
    for t in threads:t.start()
    for t in threads:t.join()
    assert sorted(outcomes)==[False,True]


def test_manual_override_is_explicit_and_audited(private):
    c,db,h=private
    body=dict(match_name="NBA",bookmaker="Rushbet",market="Puntos",market_code="player_points",
              selection="Test Player over",player="Test Player",side="over",line=20.5,
              odds=1.901,stake_cop=1000,tier="B",operation_id="manual-420-001")
    assert c.post("/api/bets",json=body,headers=h).status_code==409
    result=c.post("/api/bets",json={**body,"risk_override":True},headers=h)
    assert result.status_code==200
    bet=db.list_bets()[0]
    assert bet["risk_override"]==1 and bet["odds"]==1.901
    assert json.loads(bet["execution_context"])["manual_override"] is True
    again=c.post("/api/bets",json={**body,"risk_override":True},headers=h)
    assert again.json()["bet_id"]==result.json()["bet_id"]
    assert db.get_bankroll()["current_cop"]==29000


def test_override_never_overdraws_bank(private):
    c,_,h=private
    body=dict(match_name="NBA",bookmaker="Stake",market="ML",selection="BOS",odds=2,stake_cop=40000,risk_override=True)
    assert c.post("/api/bets",json=body,headers=h).status_code==409


def test_private_bet_history_and_profit(private):
    c,db,h=private
    bet=db.add_bet("NBA","BetPlay","Puntos","X",1.9,500)
    assert c.get("/api/bets").status_code==401
    assert c.post(f"/api/bets/{bet}/settle",json={"result":"WON"},headers=h).status_code==200
    bank=c.get("/api/bankroll",headers=h).json()
    assert bank["won"]==1 and bank["lost"]==0
    assert bank["current_cop"]==30450 and bank["total_profit"]==450


def test_ensemble_mass_stays_normalized():
    d=ensemble_distribution("player_pra",30,6,30,
      [25,28,30,30,34,36],{"ensemble_weights":{"current":.6,"negative_binomial":.4},"stabilize_combined":True})
    assert d["p_over_uncond"]+d["p_under_uncond"]+d["p_push"]==pytest.approx(1)
    assert d["p_push"]>0
    d=ensemble_distribution("player_pra",30,6,30.5,[25,28,30,34],
      {"ensemble_weights":{"normal":.5,"empirical":.5}})
    assert d["p_push"]==0


def test_retrospective_ensemble_cannot_change_frozen_prediction_identity(private):
    _,db,_=private
    first=current_model_fingerprint(db)
    registry=dict(fingerprint=model_fingerprint(),markets={"player_points":{
        "ensemble_promoted":True,"active_weights":{"current":.6,"normal":.4}}})
    db.save_snapshot("model_registry",registry)
    assert current_model_fingerprint(db)==first


def sample_players():
    return {str(i):dict(player="Player "+str(i),min_season=30,minutes_logs=[30]*16,
        game_dates=[f"2026-11-{j+1:02d}" for j in range(16)],
        game_logs={"player_points":[18,21,20,17,22,24,21,20,19,23,24,20,18,22,19,21]})
        for i in range(3)}


def test_model_weights_use_training_dates_only():
    p=sample_players()
    first=train_registry(p)["markets"]["player_points"]
    changed=copy.deepcopy(p)
    cutoff=int(first["train_through"][-2:])
    for e in changed.values():
        for j in range(cutoff,16):e["game_logs"]["player_points"][j]=60
    second=train_registry(changed)["markets"]["player_points"]
    assert first["training_metrics"]==second["training_metrics"]
    assert first["proposed_weights"]==second["proposed_weights"]
    assert first["train_through"]<first["test_from"]
    assert not first["ensemble_promoted"]


def synthetic_team_games():
    teams=["BOS","LAL","NYK","MIA"]
    games=[]
    for d in range(1,29):
        for j in range(2):
            h=teams[(d+j)%4];a=teams[(d+j+2)%4]
            margin=3+((d*3+j)%17)-8
            if margin==0:margin=1
            games.append(dict(game_id=f"{d}-{j}",date=f"2026-11-{d:02}",home=h,away=a,
                home_points=115+margin,away_points=115,margin=margin,total=230+margin))
    return games


def test_team_probabilities_and_paper_only():
    games=synthetic_team_games()
    state=fit_team_state(games)
    f=forecast_match(state,"BOS","LAL")
    assert all(0<p<1 for p in f["win_probabilities"].values())
    trained=train_team_models(games)
    assert trained["paper_only"] is True
    assert trained["history_games"]==56


def test_official_team_history_pairs_home_and_away():
    rows=[dict(GAME_ID="1",TEAM_ABBREVIATION="BOS",GAME_DATE="2026-11-01",MATCHUP="BOS vs. LAL",PTS=110),
          dict(GAME_ID="1",TEAM_ABBREVIATION="LAL",GAME_DATE="2026-11-01",MATCHUP="LAL @ BOS",PTS=105)]
    game=normalize_team_history(rows)[0]
    assert game["home"]=="BOS" and game["margin"]==5 and game["total"]==215


def test_model_training_endpoint_requires_token(private):
    c,_,_=private
    assert c.post("/api/analytics/model-lab/train",json={}).status_code==401


def test_operating_settings_do_not_change_model_identity(monkeypatch):
    original=model_fingerprint()
    monkeypatch.setattr(config,"AUTO_REFRESH",not config.AUTO_REFRESH)
    monkeypatch.setattr(config,"ODDS_API_DAILY_CREDITS",100)
    monkeypatch.setattr(config,"ODDS_API_KEY","another-private-key")
    assert model_fingerprint()==original
    monkeypatch.setattr(config,"EWMA_HALFLIFE_MINUTES",config.EWMA_HALFLIFE_MINUTES+1)
    assert model_fingerprint()!=original


def test_three_point_probabilities_follow_adjusted_projection():
    from models.distributions import over_under_probability
    extra=dict(expected_3pa=6.,made_3p=50.,att_3p=150.,var_3pa=8.)
    low=over_under_probability("player_threes",1.,2.,2.5,extra=extra)
    high=over_under_probability("player_threes",4.,2.,2.5,extra=extra)
    assert high["p_over"]>low["p_over"]+.25


def test_override_cannot_relabel_a_forecast_line(private):
    c,db,h=private
    p=dict(kind="prop",player="Test Player",match_key="BOS_vs_LAL_2099-01-01",
        market_code="player_points",side="over",line=20.5,bookmaker="BetPlay",odds=1.9,
        start_time=(datetime.now(timezone.utc)+timedelta(hours=3)).isoformat(),
        est_prob_pct=65.,market_prob_pct=52.,needs_review=False)
    analysis=dict(tier_a=[p],tier_b=[],tier_c=[])
    db.record_predictions(analysis)
    payload=dict(match_name="NBA",bookmaker="Rushbet",market="Puntos",market_code="player_points",
        selection="Test Player",player="Test Player",side="over",line=21.5,odds=1.901,
        stake_cop=500,risk_override=True,prediction_id=p["prediction_id"],match_key=p["match_key"])
    assert c.post("/api/bets",json=payload,headers=h).status_code==400
    payload["line"]=20.5
    response=c.post("/api/bets",json=payload,headers=h)
    assert response.status_code==200,response.json()
    assert db.list_bets()[0]["bookmaker"]=="Rushbet"
