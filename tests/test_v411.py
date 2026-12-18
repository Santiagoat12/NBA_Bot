"""Regression tests for the observed v4.1 audit failures."""
import copy
import json
import math
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

import api.server as server
import config
from collectors.colombia_scraper import build_closing_line_rows
from models import distributions, hybrid_engine
from models.validation import evaluate_predictions
from storage.db import Database
from utils.model_identity import model_fingerprint


def forecast(**changes):
    now = datetime.now(timezone.utc)
    p = dict(kind="prop", tier="A", player="Test Player", match_key="BOS_vs_LAL_2099-01-01",
             match_name="Boston @ Lakers", market_code="player_points", market="Puntos",
             side="over", line=20.5, bookmaker="BetPlay", odds=1.9,
             start_time=(now + timedelta(hours=2)).isoformat(), est_prob_pct=65,
             market_prob_pct=52, model_probability=0.65, market_probability=0.52,
             push_probability=0, bettable=True, needs_review=False, signal_status="BETTABLE",
             payout={"stake_cop":500, "return_cop":950})
    p.update(changes)
    return p


def analysis(p):
    return dict(summary=dict(version=config.VERSION, model_fingerprint=model_fingerprint(),
                             bankroll_cop=30000, risk_context={"current_cop":30000}),
                tier_a=[p], tier_b=[], tier_c=[], parlays=[])


@pytest.fixture
def local(tmp_path, monkeypatch):
    db = Database(str(tmp_path / "411.sqlite"))
    monkeypatch.setattr(server, "db", db)
    monkeypatch.setattr(config, "AUTO_REFRESH", False)
    monkeypatch.setattr(config, "ENABLE_CLOSING_SCHEDULER", False)
    monkeypatch.setattr(config, "API_TOKEN", "test-token")
    with TestClient(server.app, base_url="http://localhost") as client:
        yield client, db


@pytest.mark.parametrize("line", [0.5, 10.5, 30.5, 40.5])
@pytest.mark.parametrize("mean", [30, 30.5, 30.50001, 33.2])
def test_combined_never_pushes_on_half_lines(line, mean):
    d = distributions.over_under_probability("player_pra", mean, 5, line,
        samples=[25,27,28,30,30,32,35,36], extra={"stabilize_combined":True})
    assert d["p_push"] == 0
    assert d["p_over_uncond"] + d["p_under_uncond"] + d["p_push"] == pytest.approx(1)


def test_combined_integer_push_and_continuity():
    kwargs = dict(samples=[28,29,30,31,32], extra={"stabilize_combined":True})
    a = distributions.over_under_probability("player_pra",30.5,2,30,**kwargs)
    b = distributions.over_under_probability("player_pra",30.50001,2,30,**kwargs)
    assert a["p_push"] > 0
    assert abs(a["p_push"] - b["p_push"]) < 0.001
    assert a["p_over_uncond"] + a["p_under_uncond"] + a["p_push"] == pytest.approx(1)


def test_mixture_weights_unconditional_mass(monkeypatch):
    monkeypatch.setattr(distributions,"_projected_empirical",
        lambda *a: distributions._finish(0.1,0.1,0.8,"empirical"))
    monkeypatch.setattr(distributions,"truncated_normal_over_under",
        lambda *a: distributions._finish(0.8,0.2,0,"truncated_normal"))
    d = distributions.over_under_probability("player_pra",30,3,30,
        samples=[29,30,31]*5, extra={"stabilize_combined":True})
    assert d["p_push"] == pytest.approx(0.4)
    assert d["p_over_uncond"] == pytest.approx(0.45)


def install_views(db, p):
    db.save_snapshot("picks", analysis(p))
    db.save_snapshot("colombia_raw", {"events":{p["match_key"]:{
        "start_time":p["start_time"], "home_abbr":"LAL","away_abbr":"BOS"}},
        "props":[{"match_key":p["match_key"],"player":p["player"],"market":"player_points",
                  "line":20.5,"over_odds":1.9,"under_odds":1.9,"bookmaker":"BetPlay",
                  "home_abbr":"LAL","away_abbr":"BOS","start_time":p["start_time"]}],
        "markets":[]})
    db.save_snapshot("player_stats",{"test player":{"player":"Test Player","team":"LAL",
        "game_logs":{"player_points":[30]*15}}})


@pytest.mark.parametrize("bad", ["old", "version", "fingerprint", "started"])
def test_all_views_block_invalid_forecasts(local, monkeypatch, bad):
    c,db=local
    p=forecast()
    if bad=="started":
        p["start_time"]="2000-01-01T00:00:00+00:00"
    install_views(db,p)
    if bad=="old":
        monkeypatch.setattr(server,"_snapshot_age_hours",lambda _:1)
    elif bad in ("version","fingerprint"):
        data=analysis(p)
        data["summary"]["version" if bad=="version" else "model_fingerprint"]="old"
        db.save_snapshot("picks",data)
    assert c.get("/api/nba/picks").json()["tier_a"]==[]
    assert not any(x["has_pick"] for x in c.get("/api/nba/insights").json()["insights"])
    games=c.get("/api/nba/slate").json()["games"]
    if bad=="started":assert games==[]
    else:assert games[0]["bettable_count"]==0


def test_public_views_hide_money_at_every_depth(local, monkeypatch):
    c,db=local
    install_views(db,forecast())
    monkeypatch.setitem(server._refresh_state,"last_summary",analysis(forecast())["summary"])
    for url in ("/api/nba/picks","/api/nba/insights","/api/nba/slate","/health","/api/nba/refresh/status"):
        data=c.get(url).json()
        def check(x):
            if isinstance(x,dict):
                assert not any(k.endswith("_cop") or k=="risk_context" for k in x)
                for v in x.values():check(v)
            elif isinstance(x,list):
                for v in x:check(v)
        check(data)
    private=c.get("/api/nba/picks",headers={"X-API-Token":"test-token"}).json()
    assert private["summary"]["bankroll_cop"]==30000


def test_portfolio_reserves_daily_and_leg_exposure(monkeypatch):
    monkeypatch.setattr(config, 'ENABLE_PARLAYS', True)
    monkeypatch.setattr(config, 'MAX_DAILY_EXPOSURE_PCT', .15)
    risk=dict(current_cop=1000000,pending_cop=0,daily_exposure_cop=140000,
              player_exposure={},market_exposure={})
    ps=[forecast(player=f"Player {i}",match_key=f"Game{i}",odds=1.5,
                 est_prob_pct=90,ev_pct=35) for i in range(4)]
    pars=hybrid_engine.build_safe_parlays(ps,1000000,risk_context=risk)
    total=sum(p["payout"]["stake_cop"] for p in pars)
    assert 0 < total <= 10000
    assert risk["daily_exposure_cop"]==140000+total
    assert sum(risk["player_exposure"].values())==2*total
    assert risk["market_exposure"]["player_points"]==2*total
    frozen=copy.deepcopy(risk)
    paper=hybrid_engine.build_safe_parlays(ps,1000000,risk_context=risk,allow_paper_signals=True)
    assert risk==frozen
    assert all(not p["bettable"] and p["payout"]["stake_cop"]==0 for p in paper)


def test_cross_book_close_cannot_overwrite_same_book(tmp_path):
    db=Database(str(tmp_path/"clv.sqlite"))
    bid=db.add_bet("Game","BetPlay","Puntos","Test Player",1.9,500,
        match_key="M",market_code="player_points",player="Test Player",side="over",line=20.5)
    row=dict(match_key="M",market="player_points",selection="Test Player",
             player="Test Player",side="over",line=20.5)
    db.save_closing_lines([{**row,"bookmaker":"Rushbet","closing_odds":2.1}])
    assert not db.compute_clv(bid)["available"]
    db.save_closing_lines([{**row,"bookmaker":"BetPlay","closing_odds":1.7}])
    d=db.compute_clv(bid)
    assert d["closing_book"]=="BetPlay"
    assert d["clv_pct"]>0
    assert d["market_best_closing_odds"]==2.1
    assert db.get_clv_summary()["n"]==1


def test_closing_builder_preserves_both_venues():
    prop=dict(match_key="M",market="player_points",player="Test Player",line=20.5,
              over_odds=1.9,under_odds=1.9)
    rows=build_closing_line_rows({"props":[dict(prop,bookmaker=b) for b in ["BetPlay","Rushbet"]]})
    assert len(rows)==4


def test_partial_close_retries_and_survives_restart(local, monkeypatch):
    _,db=local
    now=datetime.now(timezone.utc)
    key="BOS_vs_LAL_"+now.date().isoformat()
    db.save_snapshot("colombia_raw",{"events":{key:{"start_time":(now+timedelta(minutes=3)).isoformat()}}})
    calls=[]
    monkeypatch.setattr(server,"fetch_all_colombia",lambda *a: calls.append(1) or {})
    monkeypatch.setattr(server,"capture_closing_lines",lambda *a,**k:[
        dict(match_key=key,market="moneyline",selection="LAL",bookmaker="BetPlay",closing_odds=1.9)])
    captured=set()
    server._capture_due_closing_once(captured,now)
    server._capture_due_closing_once(captured,now)
    restored=db.get_captured_closing_keys()
    server._capture_due_closing_once(restored,now)
    assert len(calls)==3


def test_predictions_immutable_and_idempotent_bets(local):
    c,db=local
    db.start_trial_once(datetime.now(timezone.utc)-timedelta(hours=1))
    a=analysis(forecast())
    db.record_predictions(a);db.save_snapshot("picks",a)
    p=a["tier_a"][0]
    assert len(p["prediction_id"])==64
    with pytest.raises(sqlite3.IntegrityError):
        with db._transaction() as conn:
            conn.execute("UPDATE predictions SET p_model=0.99")
    payload=dict(match_name=p["match_name"],bookmaker=p["bookmaker"],market=p["market"],
        selection="Test Player",odds=1.9,stake_cop=500,tier="A",match_key=p["match_key"],
        market_code=p["market_code"],player=p["player"],side=p["side"],line=p["line"],
        prediction_id=p["prediction_id"],operation_id="operation-411")
    h={"X-API-Token":"test-token"}
    r1=c.post("/api/bets",json=payload,headers=h)
    r2=c.post("/api/bets",json=payload,headers=h)
    assert r1.status_code==r2.status_code==200
    assert r1.json()["bet_id"]==r2.json()["bet_id"]
    assert db.get_bankroll()["current_cop"]==29500
    assert c.post("/api/bets",json={**payload,"stake_cop":400},headers=h).status_code==400
    assert c.post("/api/bets/1/settle",json={"result":"WON"},headers=h).status_code==400


def test_fake_prediction_link_rejected(local):
    c,_=local
    r=c.post("/api/bets",headers={"X-API-Token":"test-token"},
        json=dict(match_name="NBA",bookmaker="BetPlay",market="Puntos",selection="X",
                  odds=1.9,stake_cop=500,prediction_id="invented"))
    assert r.status_code==400


def test_legacy_wagers_cannot_unlock_readiness(tmp_path):
    db=Database(str(tmp_path/"legacy.sqlite"))
    with db._transaction() as c:
        for _ in range(250):
            c.execute("""INSERT INTO bets(created_at,match_name,bookmaker,market,selection,tier,
                odds,stake_cop,potential_return_cop,status,profit_cop,clv,clv_basis)
                VALUES('2026-12-01','X','BetPlay','Puntos','X','A',1.9,500,950,'LOST',-500,.02,'same_book')""")
    assert not db.get_validation_summary()["readiness"]["ready_for_real_money"]
    assert db.get_prediction_validation()["n"]==0


def test_calibration_requires_market_gain_days_and_positive_paper_returns():
    rows=[]
    for i in range(280):
        rows.append(dict(outcome_key=str(i),match_key=f"BOS_vs_LAL_2026-11-{i%14+1:02}",
            issued_at="2026-10-01T00:00:00+00:00",start_time="2026-11-01T00:00:00+00:00",
            p_model=.7,p_market=.5,odds=1.9,result="WON" if i%10<7 else "LOST"))
    assert evaluate_predictions(rows)["passed"]
    bad=[{**r,"result":"LOST"} for r in rows]
    assert not evaluate_predictions(bad)["passed"]
    assert not evaluate_predictions([{**r,"p_market":.7} for r in rows])["passed"]
    assert not evaluate_predictions([{**r,"match_key":"BOS_vs_LAL_2026-11-01"} for r in rows])["passed"]


def test_prediction_results_cannot_be_entered_before_tipoff(local):
    c,db=local
    a=analysis(forecast());db.record_predictions(a)
    ident=a["tier_a"][0]["prediction_id"]
    assert c.post(f"/api/predictions/{ident}/settle",headers={"X-API-Token":"test-token"},
                  json={"actual_value":25}).status_code==400


def test_later_result_evaluates_first_forecast(local, monkeypatch):
    _,db=local
    db.start_trial_once(datetime.now(timezone.utc)-timedelta(hours=1))
    a=analysis(forecast());db.record_predictions(a)
    b=analysis(forecast());db.record_predictions(b)
    import storage.predictions as module
    class Later(datetime):
        @classmethod
        def now(cls,tz=None):
            return datetime.now(timezone.utc)+timedelta(hours=3)
    monkeypatch.setattr(module,"datetime",Later)
    base_game=dict(match_key=a['tier_a'][0]['match_key'],game_id='test',source='NBA',final=True,
                   start_time=a['tier_a'][0]['start_time'],home='BOS',away='LAL',
                   home_score=110,away_score=100,
                   players={'test player':{'played':True,'stats':{'player_points':25}}})
    first=datetime.now(timezone.utc)+timedelta(hours=5)
    nba_game=dict(base_game,source='NBA')
    espn_game=dict(base_game,source='ESPN',game_id='espn-test')
    db.observe_result(nba_game['match_key'],nba_game,first)
    db.observe_result(espn_game['match_key'],espn_game,first+timedelta(seconds=1))
    ident=b["tier_a"][0]["prediction_id"]
    result=db.settle_prediction(ident,25)
    assert result["result"]=="WON"
    assert db.settle_prediction(ident,25)==result
    with pytest.raises(ValueError):
        db.settle_prediction(a["tier_a"][0]["prediction_id"],15)
    metrics=db.get_prediction_validation()
    assert metrics["n"]==1
    assert metrics["brier_model"]==pytest.approx((1-.65)**2)


def test_validation_clv_deduplicates_split_tickets(local):
    _,db=local
    a=analysis(forecast());db.record_predictions(a)
    p=a["tier_a"][0]
    for i in range(2):
        bid=db.add_bet("Game","BetPlay","Puntos","Test Player",1.9,100,"A",
            match_key=p["match_key"],market_code=p["market_code"],player=p["player"],
            side=p["side"],line=p["line"],prediction_id=p["prediction_id"],operation_id=f"split-{i}")
        with db._transaction() as c:
            c.execute("UPDATE bets SET clv=.02,clv_basis='same_book' WHERE id=?",(bid,))
    assert db.get_clv_summary()["n"]==2
    assert db.get_clv_summary(current_model_only=True)["n"]==1


def test_manual_legacy_bet_does_not_count_toward_model_clv(local):
    _,db=local
    bid=db.add_bet("Game","BetPlay","Puntos","X",1.9,100)
    with db._transaction() as c:
        c.execute("UPDATE bets SET clv=.02,clv_basis='same_book' WHERE id=?",(bid,))
    assert db.get_clv_summary()["n"]==1
    assert db.get_validation_summary()["clv"]["n"]==0
